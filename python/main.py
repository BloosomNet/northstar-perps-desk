"""Northstar Perps Desk — conservative crypto perpetuals paper-trading bot.

Runs exactly one cycle per invocation (intended for a 4-hour cron schedule).
Python stdlib only. Never logs API keys or secrets.

Environment variables:
  CT_API_KEY         Required only when LIVE=1 (predicted.gg Bearer API key)
  RACE_COMMIT8       Required, exactly 8 hex characters from submitted commit SHA
  LIVE               "1" enables live order placement; otherwise dry-run plan only
  STATE_PATH         Path to persisted JSON state (default: ~/.northstar-perps-state.json)
  PREDICTED_API_URL  Base URL for predicted.gg API (default: https://api.predicted.gg)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException
from decimal import Decimal, ROUND_DOWN
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ALLOWED_SYMBOLS: tuple[str, ...] = (
    "BTC-PERP.HYPERLIQUID",
    "ETH-PERP.HYPERLIQUID",
    "SOL-PERP.HYPERLIQUID",
)
SYMBOL_TO_COIN: dict[str, str] = {
    "BTC-PERP.HYPERLIQUID": "BTC",
    "ETH-PERP.HYPERLIQUID": "ETH",
    "SOL-PERP.HYPERLIQUID": "SOL",
}

ASSET_CLASS = "crypto"
ORDER_TYPE = "market"
TIME_IN_FORCE = "gtc"
USER_AGENT = "northstar-perps-desk"
HTTP_TIMEOUT_SEC = 20
DEFAULT_API_URL = "https://api.predicted.gg"
DEFAULT_STATE_PATH = "~/.northstar-perps-state.json"
HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"

# Strategy and risk parameters
CANDLE_INTERVAL = "1h"
CANDLE_LOOKBACK_HOURS = 30
MIN_CANDLES_FOR_24H = 25
MAX_CANDLE_STALENESS_SEC = 3 * 3600
RET24_WEIGHT = 0.6
RET6_WEIGHT = 0.4
RET24_DEADBAND = 0.003
RET6_DEADBAND = 0.002
SCORE_FULL_SCALE = 0.02
MIN_STRENGTH = 0.25
MAX_STRENGTH = 1.0
MAX_SYMBOL_NOTIONAL_USD = 4000.0
MAX_SYMBOL_EQUITY_FRAC = 0.04
GROSS_EQUITY_CAP_FRAC = 0.12
PER_ORDER_EQUITY_CAP_FRAC = 0.05
MIN_DELTA_USD = 200.0
QTY_DECIMALS = 6
# Venue qty increments, verified live from order refusals: BTC 0.00001,
# ETH 0.0001, SOL 0.01. Orders off-increment are refused (422).
QTY_DECIMALS_BY_SYMBOL = {
    "BTC-PERP.HYPERLIQUID": 5,
    "ETH-PERP.HYPERLIQUID": 4,
    "SOL-PERP.HYPERLIQUID": 2,
}
MIN_ORDER_QTY = 0.0001
ASSUMED_DRY_RUN_EQUITY = 100000.0
MIN_SANITY_EQUITY = 0.0
MAX_SANITY_EQUITY = 200000.0
HARD_STOP_EQUITY = 97000.0

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


@dataclass(frozen=True)
class SignalResult:
    ret24: float
    ret6: float
    score: float
    strength: float
    active: bool


@dataclass(frozen=True)
class MarketSnapshot:
    symbol: str
    mid: float
    closes: list[float]
    latest_candle_ms: int


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def log_event(payload: dict[str, Any]) -> None:
    record = {"timestamp": utc_now_iso(), **payload}
    print(json.dumps(record, sort_keys=True))


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def floor_qty(qty: float, decimals: int = QTY_DECIMALS) -> float:
    if not math.isfinite(qty) or qty <= 0.0:
        return 0.0
    quant = Decimal(1).scaleb(-decimals)
    floored = Decimal(str(qty)).quantize(quant, rounding=ROUND_DOWN)
    return float(floored)


def format_qty(qty: float, decimals: int = QTY_DECIMALS) -> str:
    return f"{qty:.{decimals}f}"


def validate_commit8(raw: str) -> str:
    commit8 = raw.strip().lower()
    if not COMMIT8_RE.match(commit8):
        raise ValueError("RACE_COMMIT8 must be exactly 8 hexadecimal characters")
    return commit8


def tag_regex(commit8: str) -> re.Pattern[str]:
    return re.compile(rf"^mf1\.{re.escape(commit8)}\.(\d+)$", re.IGNORECASE)


def format_client_order_id(commit8: str, seq: int) -> str:
    if seq < 1:
        raise ValueError("Order counter must be a positive integer")
    return f"mf1.{commit8}.{seq}"


def compute_signal(closes: list[float]) -> SignalResult:
    """Compute 24h and 6h returns and blended momentum signal from hourly closes."""
    if len(closes) < MIN_CANDLES_FOR_24H:
        raise ValueError(f"Need at least {MIN_CANDLES_FOR_24H} hourly closes, got {len(closes)}")
    latest = float(closes[-1])
    close_24 = float(closes[-25])
    close_6 = float(closes[-7])
    for price in (latest, close_24, close_6):
        if not math.isfinite(price) or price <= 0.0:
            raise ValueError("Hourly close prices must be finite positive numbers")

    ret24 = (latest - close_24) / close_24
    ret6 = (latest - close_6) / close_6
    score = RET24_WEIGHT * ret24 + RET6_WEIGHT * ret6
    active = abs(ret24) > RET24_DEADBAND or abs(ret6) > RET6_DEADBAND
    strength = clamp(abs(score) / SCORE_FULL_SCALE, MIN_STRENGTH, MAX_STRENGTH) if active else 0.0
    return SignalResult(
        ret24=ret24,
        ret6=ret6,
        score=score,
        strength=strength,
        active=active,
    )


def compute_target_notionals(
    signals: dict[str, SignalResult],
    equity: float,
    flatten: bool = False,
) -> dict[str, float]:
    """Compute per-symbol target notionals with per-symbol and gross equity caps."""
    if flatten or not math.isfinite(equity) or equity <= 0.0:
        return {sym: 0.0 for sym in ALLOWED_SYMBOLS}

    per_symbol_cap = min(MAX_SYMBOL_NOTIONAL_USD, equity * MAX_SYMBOL_EQUITY_FRAC)
    targets: dict[str, float] = {}
    for sym in ALLOWED_SYMBOLS:
        sig = signals.get(sym)
        if sig is None or not sig.active or sig.score == 0.0:
            targets[sym] = 0.0
            continue
        direction = 1.0 if sig.score > 0.0 else -1.0
        targets[sym] = direction * per_symbol_cap * sig.strength

    gross = sum(abs(v) for v in targets.values())
    gross_cap = equity * GROSS_EQUITY_CAP_FRAC
    if gross > gross_cap and gross > 0.0:
        scale = gross_cap / gross
        targets = {sym: val * scale for sym, val in targets.items()}
    return targets


def plan_order(
    symbol: str,
    target_notional: float,
    current_qty: float,
    mid: float,
    equity: float,
) -> tuple[dict[str, Any] | None, str]:
    """Compute an order decision dict (without client_order_id) or a skip reason.

    If |delta| exceeds equity * 0.05 (e.g. full signal reversal or large flatten),
    the order notional is clipped down to the 5% cap so risk can be reduced safely.
    """
    if symbol not in ALLOWED_SYMBOLS:
        return None, "disallowed_symbol"
    if not math.isfinite(mid) or mid <= 0.0:
        return None, "invalid_price"
    if not math.isfinite(equity) or equity <= 0.0:
        return None, "invalid_equity"
    current_notional = current_qty * mid
    delta = target_notional - current_notional
    if abs(delta) < MIN_DELTA_USD:
        return None, "delta_below_threshold"

    max_order_notional = equity * PER_ORDER_EQUITY_CAP_FRAC
    clipped = abs(delta) > max_order_notional
    effective_notional = max_order_notional if clipped else abs(delta)

    decimals = QTY_DECIMALS_BY_SYMBOL.get(symbol, QTY_DECIMALS)
    raw_qty = effective_notional / mid
    qty = floor_qty(raw_qty, decimals)
    if qty < MIN_ORDER_QTY:
        return None, "qty_below_minimum"

    # Guard against any residual rounding overshoot above the 5% cap.
    while qty >= MIN_ORDER_QTY and qty * mid > max_order_notional:
        qty = floor_qty(qty - 10 ** (-decimals), decimals)
    if qty < MIN_ORDER_QTY:
        return None, "qty_below_minimum"

    side = "buy" if delta > 0.0 else "sell"
    reason = "order_clipped_to_cap" if clipped else "order"
    return (
        {
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": ORDER_TYPE,
            "qty": format_qty(qty, decimals),
            "time_in_force": TIME_IN_FORCE,
        },
        reason,
    )


def _is_valid_nonneg_int(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 0
    if isinstance(value, float):
        return math.isfinite(value) and value >= 0 and value.is_integer()
    if isinstance(value, str):
        return value.strip().isdigit()
    return False


def check_account_sanity(account: dict[str, Any]) -> tuple[float | None, str | None, bool]:
    """Validate /v1/account payload.

    Returns (equity, abort_reason, seq_or_fills_missing).
    If 'seq' or 'fills' are present, they must be valid non-negative integers.
    If absent (not provided by API), trading proceeds with a warning flag.
    """
    if not isinstance(account, dict):
        return None, "account_not_object", True
    raw_equity = account.get("equity")
    try:
        equity = float(raw_equity)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None, "equity_missing_or_invalid", True
    if not math.isfinite(equity) or equity <= MIN_SANITY_EQUITY or equity > MAX_SANITY_EQUITY:
        return None, "equity_out_of_sanity_bounds", True

    seq_present = "seq" in account
    fills_present = "fills" in account
    if seq_present and not _is_valid_nonneg_int(account.get("seq")):
        return None, "account_seq_invalid", False
    if fills_present and not _is_valid_nonneg_int(account.get("fills")):
        return None, "account_fills_invalid", False

    return equity, None, not (seq_present and fills_present)


def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {"counter": 0, "halted": False}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"counter": 0, "halted": False, "_corrupt": True}
        counter = int(data.get("counter", 0))
        halted = bool(data.get("halted", False))
        return {**data, "counter": max(0, counter), "halted": halted}
    except Exception:
        return {"counter": 0, "halted": False, "_corrupt": True}


def save_state_atomic(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_name(f".{state_path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp_path, state_path)


def extract_max_counter(orders: list[dict[str, Any]], commit8: str) -> int:
    """Return the highest integer n found in client_order_id mf1.<commit8>.<n>."""
    pattern = tag_regex(commit8)
    best = 0
    for item in orders:
        if not isinstance(item, dict):
            continue
        cid = item.get("client_order_id")
        if not isinstance(cid, str):
            continue
        match = pattern.match(cid.strip())
        if match:
            n = int(match.group(1))
            if n > best:
                best = n
    return best


def compute_next_counter(api_orders: list[dict[str, Any]], state_counter: int, commit8: str) -> int:
    api_max = extract_max_counter(api_orders, commit8)
    return max(api_max, max(0, int(state_counter))) + 1


def _http_json(
    url: str,
    method: str = "GET",
    payload: Any = None,
    headers: dict[str, str] | None = None,
    max_retries: int = 2,
    timeout: int = HTTP_TIMEOUT_SEC,
) -> Any:
    """Perform an HTTP JSON request with retry support for idempotent calls."""
    req_headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if headers:
        req_headers.update(headers)
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    last_err: Exception | None = None
    for attempt in range(max_retries + 1):
        req = Request(url, data=body, method=method, headers=req_headers)
        try:
            with urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            err_text = exc.read().decode("utf-8", errors="replace")[:400]
            if method == "GET" and exc.code >= 500 and attempt < max_retries:
                last_err = RuntimeError(f"HTTP {exc.code}: {err_text}")
                continue
            raise RuntimeError(f"HTTP {exc.code} {method} {url}: {err_text}") from exc
        except (URLError, TimeoutError, OSError, HTTPException) as exc:
            last_err = exc
            if attempt < max_retries:
                continue
            break
    raise RuntimeError(f"Network error {method} {url}: {last_err}") from last_err


def _predicted_headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def api_get(base_url: str, api_key: str, path: str) -> Any:
    url = f"{base_url.rstrip('/')}{path}"
    try:
        return _http_json(url, method="GET", headers=_predicted_headers(api_key), max_retries=2)
    except Exception as exc:
        raise RuntimeError(_redact_secret(str(exc), api_key)) from exc


def api_post_order(base_url: str, api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    """POST /v1/orders; retry once on connection error only with identical payload."""
    url = f"{base_url.rstrip('/')}/v1/orders"
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        **_predicted_headers(api_key),
    }
    last_err: Exception | None = None
    for attempt in range(2):
        req = Request(url, data=body, method="POST", headers=headers)
        try:
            with urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data if isinstance(data, dict) else {"raw": data}
        except HTTPError as exc:
            err_text = _redact_secret(exc.read().decode("utf-8", errors="replace")[:400], api_key)
            raise RuntimeError(f"HTTP {exc.code} POST /v1/orders: {err_text}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt == 0:
                continue
            break
    raise RuntimeError(_redact_secret(f"Connection error POST /v1/orders: {last_err}", api_key)) from last_err


def _extract_order_items(resp: Any) -> tuple[list[dict[str, Any]], str | None]:
    if isinstance(resp, list):
        return [x for x in resp if isinstance(x, dict)], None
    if isinstance(resp, dict):
        items = resp.get("items")
        if not isinstance(items, list):
            items = resp.get("orders")
        cursor = resp.get("next_cursor") or resp.get("nextCursor") or resp.get("cursor")
        next_cur = str(cursor).strip() if isinstance(cursor, str) and cursor.strip() else None
        if isinstance(items, list):
            return [x for x in items if isinstance(x, dict)], next_cur
    return [], None


def fetch_all_orders(
    base_url: str,
    api_key: str,
    max_pages: int = 10,
    api_get_fn: Callable[[str, str, str], Any] = api_get,
) -> list[dict[str, Any]]:
    """Fetch existing orders for counter recovery, tolerating pagination variations."""
    all_orders: list[dict[str, Any]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for page_idx in range(max_pages):
        params: dict[str, str] = {"limit": "100"}
        if cursor:
            params["cursor"] = cursor
        path = f"/v1/orders?{urlencode(params)}"
        try:
            resp = api_get_fn(base_url, api_key, path)
        except Exception:
            if page_idx == 0:
                resp = api_get_fn(base_url, api_key, "/v1/orders")
                page_items, _ = _extract_order_items(resp)
                all_orders.extend(page_items)
                break
            raise
        page_items, next_cursor = _extract_order_items(resp)
        all_orders.extend(page_items)
        if not next_cursor or next_cursor in seen_cursors or not page_items:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return all_orders


def parse_positions(resp: Any) -> dict[str, float]:
    if isinstance(resp, dict) and isinstance(resp.get("items"), list):
        items = resp["items"]
    elif isinstance(resp, list):
        items = resp
    else:
        raise RuntimeError("Unexpected /v1/positions response shape")

    positions: dict[str, float] = {sym: 0.0 for sym in ALLOWED_SYMBOLS}
    for item in items:
        if not isinstance(item, dict):
            continue
        sym = str(item.get("symbol", "")).strip()
        if sym in positions:
            raw_qty = item.get("qty")
            if raw_qty is None:
                continue
            qty = float(raw_qty)
            if not math.isfinite(qty):
                raise RuntimeError(f"Non-finite position qty for {sym}")
            positions[sym] = qty
    return positions


def fetch_hyperliquid_snapshots(now_ms: int | None = None) -> dict[str, MarketSnapshot]:
    """Fetch mids and 30h of 1h candles for the three allowed perpetuals from Hyperliquid."""
    end_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    start_ms = end_ms - CANDLE_LOOKBACK_HOURS * 3600 * 1000

    # No allMids call: that response is large and some egress proxies truncate
    # it mid-body. The latest hourly candle close is a fine mid proxy at our
    # rebalance cadence, and each candle response stays small.
    snapshots: dict[str, MarketSnapshot] = {}
    for sym in ALLOWED_SYMBOLS:
        coin = SYMBOL_TO_COIN[sym]
        candles_resp = _http_json(
            HYPERLIQUID_INFO_URL,
            method="POST",
            payload={
                "type": "candleSnapshot",
                "req": {
                    "coin": coin,
                    "interval": CANDLE_INTERVAL,
                    "startTime": start_ms,
                    "endTime": end_ms,
                },
            },
            max_retries=2,
        )
        if not isinstance(candles_resp, list) or len(candles_resp) < MIN_CANDLES_FOR_24H:
            raise RuntimeError(f"Insufficient hourly candles for {coin}")

        by_open_ts: dict[int, dict[str, Any]] = {}
        for c in candles_resp:
            if isinstance(c, dict) and "c" in c:
                key = int(c.get("t") or c.get("T") or 0)
                if key > 0:
                    by_open_ts[key] = c
        sorted_candles = [by_open_ts[k] for k in sorted(by_open_ts)]
        if len(sorted_candles) < MIN_CANDLES_FOR_24H:
            raise RuntimeError(f"Insufficient valid hourly candles for {coin}")

        latest_ms = int(sorted_candles[-1].get("T") or sorted_candles[-1].get("t") or 0)
        closes = [float(c["c"]) for c in sorted_candles]
        mid = closes[-1]
        if not math.isfinite(mid) or mid <= 0.0:
            raise RuntimeError(f"Invalid last close for {coin}: {mid}")
        snapshots[sym] = MarketSnapshot(
            symbol=sym,
            mid=mid,
            closes=closes,
            latest_candle_ms=latest_ms,
        )
    return snapshots


def validate_snapshots(snapshots: dict[str, MarketSnapshot], now_ms: int | None = None) -> str | None:
    current_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    max_age_ms = MAX_CANDLE_STALENESS_SEC * 1000
    for sym in ALLOWED_SYMBOLS:
        snap = snapshots.get(sym)
        if snap is None:
            return f"missing_snapshot_{sym}"
        if not math.isfinite(snap.mid) or snap.mid <= 0.0:
            return f"invalid_mid_{sym}"
        if len(snap.closes) < MIN_CANDLES_FOR_24H:
            return f"insufficient_candles_{sym}"
        if snap.latest_candle_ms <= 0:
            return f"stale_candles_{sym}"
        age_ms = current_ms - snap.latest_candle_ms
        if age_ms > max_age_ms or age_ms < -2 * 3600 * 1000:
            return f"stale_candles_{sym}"
    return None


def run_cycle(
    *,
    commit8: str,
    live: bool,
    state_path: Path,
    base_url: str = DEFAULT_API_URL,
    api_key: str = "",
    fetch_snapshots_fn: Callable[[], dict[str, MarketSnapshot]] = fetch_hyperliquid_snapshots,
    api_get_fn: Callable[[str, str, str], Any] = api_get,
    api_post_order_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]] = api_post_order,
    now_ms: int | None = None,
) -> int:
    """Execute one trading or dry-run cycle. Always returns 0 on clean skip/abort."""
    state = load_state(state_path)
    if state.pop("_corrupt", False):
        log_event(
            {
                "event": "state_load_warning",
                "reason": "corrupt_state_file_reset",
                "live": live,
            }
        )
    if state.get("halted"):
        log_event(
            {
                "event": "cycle_skipped",
                "reason": "halted",
                "live": live,
                "symbol": None,
                "signal": None,
                "target": None,
                "delta": None,
                "client_order_id": None,
                "accepted": False,
            }
        )
        return 0

    try:
        snapshots = fetch_snapshots_fn()
    except Exception as exc:
        log_event(
            {
                "event": "cycle_aborted",
                "reason": f"price_fetch_failed: {exc}",
                "live": live,
                "symbol": None,
                "signal": None,
                "target": None,
                "delta": None,
                "client_order_id": None,
                "accepted": False,
            }
        )
        return 0

    snap_err = validate_snapshots(snapshots, now_ms=now_ms)
    if snap_err is not None:
        log_event(
            {
                "event": "cycle_aborted",
                "reason": snap_err,
                "live": live,
                "symbol": None,
                "signal": None,
                "target": None,
                "delta": None,
                "client_order_id": None,
                "accepted": False,
            }
        )
        return 0

    if live:
        if not api_key:
            raise RuntimeError("CT_API_KEY is required when LIVE=1")
        try:
            account = api_get_fn(base_url, api_key, "/v1/account")
            positions_resp = api_get_fn(base_url, api_key, "/v1/positions")
        except Exception as exc:
            log_event(
                {
                    "event": "cycle_aborted",
                    "reason": f"account_fetch_failed: {exc}",
                    "live": live,
                    "symbol": None,
                    "signal": None,
                    "target": None,
                    "delta": None,
                    "client_order_id": None,
                    "accepted": False,
                }
            )
            return 0
        equity, account_err, seq_fills_missing = check_account_sanity(account)
        if account_err is not None or equity is None:
            log_event(
                {
                    "event": "cycle_aborted",
                    "reason": account_err or "account_invalid",
                    "live": live,
                    "symbol": None,
                    "signal": None,
                    "target": None,
                    "delta": None,
                    "client_order_id": None,
                    "accepted": False,
                }
            )
            return 0
        if seq_fills_missing:
            log_event(
                {
                    "event": "account_warning",
                    "reason": "account_seq_or_fills_absent",
                    "live": live,
                    "equity": round(equity, 2),
                }
            )
        try:
            positions = parse_positions(positions_resp)
        except Exception as exc:
            log_event(
                {
                    "event": "cycle_aborted",
                    "reason": f"positions_invalid: {exc}",
                    "live": live,
                    "symbol": None,
                    "signal": None,
                    "target": None,
                    "delta": None,
                    "client_order_id": None,
                    "accepted": False,
                }
            )
            return 0
    else:
        equity = ASSUMED_DRY_RUN_EQUITY
        positions = {sym: 0.0 for sym in ALLOWED_SYMBOLS}

    signals: dict[str, SignalResult] = {}
    for sym in ALLOWED_SYMBOLS:
        try:
            signals[sym] = compute_signal(snapshots[sym].closes)
        except Exception as exc:
            log_event(
                {
                    "event": "cycle_aborted",
                    "reason": f"signal_failed_{sym}: {exc}",
                    "live": live,
                    "symbol": sym,
                    "signal": None,
                    "target": None,
                    "delta": None,
                    "client_order_id": None,
                    "accepted": False,
                }
            )
            return 0

    hard_stop = equity < HARD_STOP_EQUITY
    targets = compute_target_notionals(signals, equity, flatten=hard_stop)

    api_orders: list[dict[str, Any]] = []
    if live:
        try:
            api_orders = fetch_all_orders(base_url, api_key, api_get_fn=api_get_fn)
        except Exception as exc:
            log_event(
                {
                    "event": "orders_recovery_warning",
                    "reason": _redact_secret(str(exc), api_key),
                    "live": live,
                }
            )
            api_orders = []

    next_seq = compute_next_counter(api_orders, int(state.get("counter", 0)), commit8)
    flatten_incomplete = False

    for sym in ALLOWED_SYMBOLS:
        snap = snapshots[sym]
        sig = signals[sym]
        current_qty = positions.get(sym, 0.0)
        current_notional = current_qty * snap.mid
        target_notional = targets[sym]
        delta = target_notional - current_notional

        sig_dict = {
            "ret24": round(sig.ret24, 6),
            "ret6": round(sig.ret6, 6),
            "score": round(sig.score, 6),
            "strength": round(sig.strength, 6),
            "active": sig.active,
            "mid": snap.mid,
        }

        order_body, status_reason = plan_order(sym, target_notional, current_qty, snap.mid, equity)
        if order_body is None:
            log_event(
                {
                    "event": "decision",
                    "mode": "live" if live else "dry_run",
                    "hard_stop": hard_stop,
                    "symbol": sym,
                    "signal": sig_dict,
                    "current": round(current_notional, 2),
                    "target": round(target_notional, 2),
                    "delta": round(delta, 2),
                    "reason": status_reason,
                    "client_order_id": None,
                    "accepted": False,
                }
            )
            continue

        if hard_stop and status_reason == "order_clipped_to_cap":
            flatten_incomplete = True

        cid = format_client_order_id(commit8, next_seq)
        payload = {"client_order_id": cid, **order_body}

        if not live:
            log_event(
                {
                    "event": "planned_order",
                    "mode": "dry_run",
                    "hard_stop": hard_stop,
                    "reason": status_reason,
                    "symbol": sym,
                    "signal": sig_dict,
                    "current": round(current_notional, 2),
                    "target": round(target_notional, 2),
                    "delta": round(delta, 2),
                    "side": payload["side"],
                    "qty": payload["qty"],
                    "client_order_id": cid,
                    "accepted": False,
                }
            )
            next_seq += 1
            continue

        accepted = False
        order_id = None
        err_msg = None
        try:
            resp = api_post_order_fn(base_url, api_key, payload)
            receipt = resp.get("receipt") if isinstance(resp, dict) and isinstance(resp.get("receipt"), dict) else {}
            order_obj = resp.get("order") if isinstance(resp, dict) and isinstance(resp.get("order"), dict) else {}
            order_status = str(order_obj.get("status", "")).strip().lower()
            order_id = receipt.get("order_id") or order_obj.get("id")
            if isinstance(resp, dict) and (order_obj or receipt) and order_status not in ("rejected", "refused"):
                accepted = True
                state["counter"] = next_seq
                state["last_client_order_id"] = cid
                state["updated_at"] = utc_now_iso()
                save_state_atomic(state_path, state)
                next_seq += 1
            else:
                err_msg = f"order_not_accepted_status={order_status or 'missing_receipt'}"
                next_seq += 1
        except Exception as exc:
            err_msg = _redact_secret(str(exc), api_key)
            # Never reuse a client_order_id on subsequent symbols after an ambiguous failure.
            if "Connection error" in err_msg:
                state["counter"] = next_seq
                state["last_client_order_id"] = cid
                state["updated_at"] = utc_now_iso()
                save_state_atomic(state_path, state)
            next_seq += 1

        if hard_stop and not accepted:
            flatten_incomplete = True

        log_event(
            {
                "event": "order_result",
                "mode": "live",
                "hard_stop": hard_stop,
                "reason": status_reason,
                "symbol": sym,
                "signal": sig_dict,
                "current": round(current_notional, 2),
                "target": round(target_notional, 2),
                "delta": round(delta, 2),
                "side": payload["side"],
                "qty": payload["qty"],
                "client_order_id": cid,
                "order_id": order_id,
                "accepted": accepted,
                **({"error": err_msg} if err_msg else {}),
            }
        )

    if live and hard_stop:
        if flatten_incomplete:
            log_event(
                {
                    "event": "hard_stop_flatten_incomplete",
                    "mode": "live",
                    "equity": round(equity, 2),
                    "symbol": None,
                    "signal": None,
                    "target": 0.0,
                    "delta": None,
                    "client_order_id": None,
                    "accepted": False,
                }
            )
        else:
            state["halted"] = True
            state["halted_at"] = utc_now_iso()
            state["halted_equity"] = round(equity, 2)
            save_state_atomic(state_path, state)
            log_event(
                {
                    "event": "hard_stop_triggered",
                    "mode": "live",
                    "equity": round(equity, 2),
                    "symbol": None,
                    "signal": None,
                    "target": 0.0,
                    "delta": None,
                    "client_order_id": None,
                    "accepted": False,
                }
            )

    return 0


def main() -> int:
    commit8_raw = os.environ.get("RACE_COMMIT8", "")
    commit8 = validate_commit8(commit8_raw)
    live = os.environ.get("LIVE", "").strip() == "1"
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if live and not api_key:
        raise RuntimeError("CT_API_KEY is required when LIVE=1")
    base_url = os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL
    state_path = Path(os.environ.get("STATE_PATH", DEFAULT_STATE_PATH)).expanduser()
    return run_cycle(
        commit8=commit8,
        live=live,
        state_path=state_path,
        base_url=base_url,
        api_key=api_key,
    )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        secret = os.environ.get("CT_API_KEY", "").strip()
        log_event(
            {
                "event": "fatal_error",
                "error": _redact_secret(str(exc), secret),
                "symbol": None,
                "signal": None,
                "target": None,
                "delta": None,
                "client_order_id": None,
                "accepted": False,
            }
        )
        raise SystemExit(1)
