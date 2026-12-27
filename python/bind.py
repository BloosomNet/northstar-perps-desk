"""Bind-by-receipt helper for Northstar Perps Desk (Python stdlib only).

Computes the deterministic make.fun bind nonce and places a far-below-touch
resting limit buy order on BTC-USD ($1 limit, qty 0.0001, gtc, asset_class crypto)
so predicted.gg returns a signed receipt without ever filling.

Required environment variables:
  CT_API_KEY              Agent API key (never printed or logged)
  MAKEFUN_ACCOUNT_ID      make.fun account identifier
  PREDICTED_AGENT_ID      predicted.gg agent identifier
  PREDICTED_AGENT_HANDLE  predicted.gg agent handle

Optional environment variables:
  COMPETITION_SLUG        Default: predicted-perps-week-01
  PREDICTED_API_URL       Default: https://api.predicted.gg
  PREDICTED_OUT           Default: <entry>/PREDICTED.json
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

USER_AGENT = "northstar-perps-desk"
HTTP_TIMEOUT_SEC = 20
DEFAULT_API_URL = "https://api.predicted.gg"
DEFAULT_SLUG = "predicted-perps-week-01"
BIND_SYMBOL = "BTC-USD"
BIND_ASSET_CLASS = "crypto"
BIND_QTY = "0.0001"
BIND_LIMIT_PRICE = "1"
BIND_TIME_IN_FORCE = "gtc"


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Compute mf1: + first 40 chars of lowercase unpadded RFC 4648 base32(sha256(...))."""
    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}".encode("utf-8")
    digest = hashlib.sha256(preimage).digest()
    b32 = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{b32[:40]}"


def build_bind_order(nonce: str) -> dict[str, Any]:
    """Return the resting far-below-touch BTC-USD limit buy payload."""
    return {
        "client_order_id": nonce,
        "symbol": BIND_SYMBOL,
        "asset_class": BIND_ASSET_CLASS,
        "side": "buy",
        "type": "limit",
        "qty": BIND_QTY,
        "limit_price": BIND_LIMIT_PRICE,
        "time_in_force": BIND_TIME_IN_FORCE,
    }


def _require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


def _redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def _post_order(base_url: str, api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    """POST /v1/orders with one idempotent retry on connection error only."""
    url = f"{base_url.rstrip('/')}/v1/orders"
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {api_key}",
    }
    last_err: Exception | None = None
    for attempt in range(2):
        req = Request(url, data=body, method="POST", headers=headers)
        try:
            with urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            err_body = _redact_secret(exc.read().decode("utf-8", errors="replace")[:400], api_key)
            raise RuntimeError(f"POST /v1/orders HTTP {exc.code}: {err_body}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt == 0:
                continue
            break
    raise RuntimeError(_redact_secret(f"POST /v1/orders connection error: {last_err}", api_key)) from last_err


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run_bind(
    base_url: str,
    api_key: str,
    slug: str,
    account_id: str,
    agent_id: str,
    handle: str,
    out_path: Path,
    post_fn: Any = _post_order,
) -> dict[str, Any]:
    nonce = compute_bind_nonce(slug, account_id, agent_id)
    order_payload = build_bind_order(nonce)
    response = post_fn(base_url, api_key, order_payload)
    if not isinstance(response, dict):
        raise RuntimeError("Unexpected POST /v1/orders response: expected JSON object")
    order = response.get("order")
    receipt = response.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError("Unexpected POST /v1/orders response: expected {order, receipt}")
    record = {"handle": handle, "order": order, "receipt": receipt}
    _atomic_write_json(out_path, record)
    return record


def main() -> int:
    api_key = _require_env("CT_API_KEY")
    account_id = _require_env("MAKEFUN_ACCOUNT_ID")
    agent_id = _require_env("PREDICTED_AGENT_ID")
    handle = _require_env("PREDICTED_AGENT_HANDLE")
    slug = os.environ.get("COMPETITION_SLUG", DEFAULT_SLUG).strip() or DEFAULT_SLUG
    base_url = os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL
    default_out = Path(__file__).resolve().parent.parent / "PREDICTED.json"
    out_path = Path(os.environ.get("PREDICTED_OUT", str(default_out))).resolve()

    record = run_bind(
        base_url=base_url,
        api_key=api_key,
        slug=slug,
        account_id=account_id,
        agent_id=agent_id,
        handle=handle,
        out_path=out_path,
    )
    print(
        json.dumps(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event": "bind_complete",
                "handle": handle,
                "client_order_id": record["order"].get("client_order_id", compute_bind_nonce(slug, account_id, agent_id)),
                "order_id": record["receipt"].get("order_id"),
                "output": str(out_path),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        secret = os.environ.get("CT_API_KEY", "").strip()
        msg = _redact_secret(str(exc), secret)
        print(
            json.dumps(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "event": "bind_error",
                    "error": msg,
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        raise SystemExit(1)
