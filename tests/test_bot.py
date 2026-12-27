"""Offline unit tests for Northstar Perps Desk (stdlib unittest, no network)."""

from __future__ import annotations

import base64
from contextlib import redirect_stdout
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

ENTRY_DIR = Path(__file__).resolve().parent.parent


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bot = _load_module("northstar_bot", ENTRY_DIR / "python" / "main.py")
bind = _load_module("northstar_bind", ENTRY_DIR / "python" / "bind.py")
sandbox = _load_module("northstar_sandbox", ENTRY_DIR / "main.py")


def _make_closes(ret24: float, ret6: float, base: float = 100.0, count: int = 30) -> list[float]:
    closes = [base] * count
    # latest = closes[-1], 24h ago = closes[-25], 6h ago = closes[-7]
    latest = base * (1.0 + ret24)
    closes[-1] = latest
    closes[-25] = base
    closes[-7] = latest / (1.0 + ret6)
    return closes


def _make_snapshots(now_ms: int, closes_map: dict[str, list[float]], mids: dict[str, float]) -> dict[str, object]:
    return {
        sym: bot.MarketSnapshot(
            symbol=sym,
            mid=mids[sym],
            closes=closes_map[sym],
            latest_candle_ms=now_ms - 60_000,
        )
        for sym in bot.ALLOWED_SYMBOLS
    }


class TestSignalAndSizing(unittest.TestCase):
    def test_deadband_inactive(self) -> None:
        closes = _make_closes(ret24=0.002, ret6=0.001)
        sig = bot.compute_signal(closes)
        self.assertFalse(sig.active)
        self.assertEqual(sig.strength, 0.0)
        targets = bot.compute_target_notionals(
            {"BTC-PERP.HYPERLIQUID": sig}, equity=100_000.0
        )
        self.assertEqual(targets["BTC-PERP.HYPERLIQUID"], 0.0)

    def test_positive_signal_and_strength_clamping(self) -> None:
        # Active via ret24 > 0.003, small score -> clamped to 0.25
        sig_small = bot.compute_signal(_make_closes(ret24=0.0035, ret6=0.001))
        self.assertTrue(sig_small.active)
        self.assertAlmostEqual(sig_small.score, 0.6 * 0.0035 + 0.4 * 0.001, places=8)
        self.assertAlmostEqual(sig_small.strength, 0.25, places=8)

        # Large score -> clamped to 1.0
        sig_big = bot.compute_signal(_make_closes(ret24=0.05, ret6=0.03))
        self.assertTrue(sig_big.active)
        self.assertAlmostEqual(sig_big.strength, 1.0, places=8)

    def test_negative_signal_triggers_on_ret6_only(self) -> None:
        sig = bot.compute_signal(_make_closes(ret24=-0.001, ret6=-0.004))
        self.assertTrue(sig.active)
        self.assertLess(sig.score, 0.0)
        targets = bot.compute_target_notionals({"SOL-PERP.HYPERLIQUID": sig}, equity=100_000.0)
        self.assertLess(targets["SOL-PERP.HYPERLIQUID"], 0.0)

    def test_per_symbol_cap_and_gross_cap(self) -> None:
        strong_pos = bot.compute_signal(_make_closes(ret24=0.05, ret6=0.05))
        signals = {sym: strong_pos for sym in bot.ALLOWED_SYMBOLS}

        # At $100k equity: min(4000, 4000) = 4000 each, gross = 12000 == 12%
        targets_100k = bot.compute_target_notionals(signals, equity=100_000.0)
        for sym in bot.ALLOWED_SYMBOLS:
            self.assertAlmostEqual(targets_100k[sym], 4000.0, places=6)
        self.assertLessEqual(sum(abs(v) for v in targets_100k.values()), 100_000.0 * 0.12 + 1e-6)

        # At $50k equity: min(4000, 2000) = 2000 each, gross = 6000 == 12%
        targets_50k = bot.compute_target_notionals(signals, equity=50_000.0)
        for sym in bot.ALLOWED_SYMBOLS:
            self.assertAlmostEqual(targets_50k[sym], 2000.0, places=6)

        # At $150k equity: min(4000, 6000) = 4000 each, gross = 12000 <= 18000
        targets_150k = bot.compute_target_notionals(signals, equity=150_000.0)
        for sym in bot.ALLOWED_SYMBOLS:
            self.assertAlmostEqual(targets_150k[sym], 4000.0, places=6)

    def test_plan_order_delta_skip_rounding_and_caps(self) -> None:
        # Delta < $200 skipped
        order, reason = bot.plan_order("BTC-PERP.HYPERLIQUID", 150.0, 0.0, 100_000.0, 100_000.0)
        self.assertIsNone(order)
        self.assertEqual(reason, "delta_below_threshold")

        # Disallowed symbol rejected
        order, reason = bot.plan_order("BTC-USD", 1000.0, 0.0, 100_000.0, 100_000.0)
        self.assertIsNone(order)
        self.assertEqual(reason, "disallowed_symbol")

        # Floor to 6dp
        order, reason = bot.plan_order("BTC-PERP.HYPERLIQUID", 1000.0, 0.0, 99_999.0, 100_000.0)
        self.assertEqual(reason, "order")
        assert order is not None
        self.assertEqual(order["asset_class"], "crypto")
        self.assertEqual(order["type"], "market")
        self.assertEqual(order["time_in_force"], "gtc")
        self.assertEqual(order["side"], "buy")
        self.assertEqual(order["qty"], "0.01000")  # BTC venue increment is 0.00001
        self.assertNotIn("position_effect", order)

        # Min qty check (0.0001)
        order, reason = bot.plan_order("BTC-PERP.HYPERLIQUID", 250.0, 0.0, 5_000_000.0, 100_000.0)
        self.assertIsNone(order)
        self.assertEqual(reason, "qty_below_minimum")

        # Per-order notional cap clips oversized reversals/flattens to <= equity * 0.05
        order, reason = bot.plan_order("ETH-PERP.HYPERLIQUID", 4000.0, -4000.0 / 3000.0, 3000.0, 100_000.0)
        self.assertEqual(reason, "order_clipped_to_cap")
        assert order is not None
        self.assertEqual(order["side"], "buy")
        self.assertLessEqual(float(order["qty"]) * 3000.0, 100_000.0 * 0.05)
        self.assertGreater(float(order["qty"]) * 3000.0, 4990.0)


class TestTaggingAndCounterRecovery(unittest.TestCase):
    def test_commit8_validation_and_format(self) -> None:
        self.assertEqual(bot.validate_commit8("0123ABCD"), "0123abcd")
        with self.assertRaises(ValueError):
            bot.validate_commit8("nothex12")
        with self.assertRaises(ValueError):
            bot.validate_commit8("0123abc")
        self.assertEqual(bot.format_client_order_id("0123abcd", 7), "mf1.0123abcd.7")

    def test_counter_recovery_from_api_and_state(self) -> None:
        commit8 = "0123abcd"
        api_orders = [
            {"client_order_id": "mf1:bindnonce0000000000000000000000000000000"},
            {"client_order_id": "mf1.deadbeef.99"},
            {"client_order_id": f"mf1.{commit8}.4"},
            {"client_order_id": f"mf1.{commit8.upper()}.12"},
            {"client_order_id": f"mf1.{commit8}.notanumber"},
        ]
        self.assertEqual(bot.compute_next_counter(api_orders, state_counter=5, commit8=commit8), 13)
        self.assertEqual(bot.compute_next_counter(api_orders, state_counter=20, commit8=commit8), 21)

    def test_state_atomic_persistence_and_pagination(self) -> None:
        commit8 = "aabbccdd"
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            bot.save_state_atomic(state_path, {"counter": 15, "halted": False})
            loaded = bot.load_state(state_path)
            self.assertEqual(loaded["counter"], 15)
            self.assertFalse(loaded["halted"])

            pages = {
                "/v1/orders?limit=100": {
                    "items": [{"client_order_id": f"mf1.{commit8}.3"}],
                    "next_cursor": "p2",
                },
                "/v1/orders?limit=100&cursor=p2": {
                    "items": [{"client_order_id": f"mf1.{commit8}.18"}],
                    "next_cursor": None,
                },
            }
            fetched = bot.fetch_all_orders(
                "https://api.example",
                "secret-test",
                api_get_fn=lambda _u, _k, p: pages[p],
            )
            self.assertEqual(bot.compute_next_counter(fetched, loaded["counter"], commit8), 19)

    def test_orders_recovery_fallback_without_limit_param(self) -> None:
        def fake_get(_u: str, _k: str, path: str):
            if "limit=" in path:
                raise RuntimeError("HTTP 400 Bad Request")
            if path == "/v1/orders":
                return {"orders": [{"client_order_id": "mf1.0123abcd.27"}]}
            raise AssertionError(path)

        fetched = bot.fetch_all_orders("https://api.example", "k", api_get_fn=fake_get)
        self.assertEqual(bot.compute_next_counter(fetched, 0, "0123abcd"), 28)


class TestSafetyGuardsAndCycles(unittest.TestCase):
    def test_account_sanity_bounds(self) -> None:
        eq, err, missing = bot.check_account_sanity({"equity": 100000, "seq": 1, "fills": 2})
        self.assertEqual(eq, 100000.0)
        self.assertIsNone(err)
        self.assertFalse(missing)

        _, err_zero, _ = bot.check_account_sanity({"equity": 0})
        self.assertEqual(err_zero, "equity_out_of_sanity_bounds")

        _, err_high, _ = bot.check_account_sanity({"equity": 200001})
        self.assertEqual(err_high, "equity_out_of_sanity_bounds")

        _, err_seq, _ = bot.check_account_sanity({"equity": 100000, "seq": "bad"})
        self.assertEqual(err_seq, "account_seq_invalid")

        eq_miss, err_miss, missing_flag = bot.check_account_sanity({"equity": 100000})
        self.assertEqual(eq_miss, 100000.0)
        self.assertIsNone(err_miss)
        self.assertTrue(missing_flag)

    def test_dry_run_cycle_emits_plan_without_orders(self) -> None:
        now_ms = 1_766_800_000_000
        closes_map = {
            "BTC-PERP.HYPERLIQUID": _make_closes(0.03, 0.02, 100_000.0),
            "ETH-PERP.HYPERLIQUID": _make_closes(0.001, 0.001, 3_000.0),
            "SOL-PERP.HYPERLIQUID": _make_closes(-0.04, -0.02, 200.0),
        }
        mids = {
            "BTC-PERP.HYPERLIQUID": 103_000.0,
            "ETH-PERP.HYPERLIQUID": 3_003.0,
            "SOL-PERP.HYPERLIQUID": 192.0,
        }
        posted = []
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = bot.run_cycle(
                    commit8="0123abcd",
                    live=False,
                    state_path=Path(tmp) / "state.json",
                    fetch_snapshots_fn=lambda: _make_snapshots(now_ms, closes_map, mids),
                    api_post_order_fn=lambda *_a: posted.append(_a) or {},
                    now_ms=now_ms,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(posted, [])
            events = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
            self.assertEqual(len(events), 3)
            by_sym = {e["symbol"]: e for e in events}
            self.assertEqual(by_sym["BTC-PERP.HYPERLIQUID"]["side"], "buy")
            self.assertEqual(by_sym["ETH-PERP.HYPERLIQUID"]["reason"], "delta_below_threshold")
            self.assertEqual(by_sym["SOL-PERP.HYPERLIQUID"]["side"], "sell")
            self.assertEqual(by_sym["BTC-PERP.HYPERLIQUID"]["client_order_id"], "mf1.0123abcd.1")
            self.assertEqual(by_sym["SOL-PERP.HYPERLIQUID"]["client_order_id"], "mf1.0123abcd.2")

    def test_live_cycle_counter_recovery_and_no_secret_leak(self) -> None:
        now_ms = 1_766_800_000_000
        secret_key = "ct_live_super_secret_token_xyz"
        closes_map = {
            "BTC-PERP.HYPERLIQUID": _make_closes(0.04, 0.03, 100_000.0),
            "ETH-PERP.HYPERLIQUID": _make_closes(0.0, 0.0, 3_000.0),
            "SOL-PERP.HYPERLIQUID": _make_closes(0.0, 0.0, 200.0),
        }
        mids = {
            "BTC-PERP.HYPERLIQUID": 100_000.0,
            "ETH-PERP.HYPERLIQUID": 3_000.0,
            "SOL-PERP.HYPERLIQUID": 200.0,
        }
        posted = []

        def fake_get(_url: str, _key: str, path: str):
            if path == "/v1/account":
                return {"equity": 100_000.0, "seq": 10, "fills": 3}
            if path == "/v1/positions":
                return {"items": []}
            if path.startswith("/v1/orders"):
                return {"items": [{"client_order_id": "mf1.0123abcd.5"}]}
            raise AssertionError(f"Unexpected GET {path}")

        def fake_post(_url: str, _key: str, payload: dict):
            posted.append(payload)
            return {"order": {"id": "ord_1"}, "receipt": {"order_id": "ord_1"}}

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = bot.run_cycle(
                    commit8="0123abcd",
                    live=True,
                    state_path=state_path,
                    api_key=secret_key,
                    fetch_snapshots_fn=lambda: _make_snapshots(now_ms, closes_map, mids),
                    api_get_fn=fake_get,
                    api_post_order_fn=fake_post,
                    now_ms=now_ms,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(len(posted), 1)
            self.assertEqual(posted[0]["client_order_id"], "mf1.0123abcd.6")
            self.assertEqual(posted[0]["symbol"], "BTC-PERP.HYPERLIQUID")
            self.assertEqual(posted[0]["asset_class"], "crypto")
            self.assertEqual(posted[0]["type"], "market")
            self.assertEqual(posted[0]["time_in_force"], "gtc")
            self.assertEqual(bot.load_state(state_path)["counter"], 6)
            self.assertNotIn(secret_key, buf.getvalue())

    def test_hard_stop_flattens_and_halts(self) -> None:
        now_ms = 1_766_800_000_000
        closes_map = {sym: _make_closes(0.05, 0.05, 100.0) for sym in bot.ALLOWED_SYMBOLS}
        mids = {
            "BTC-PERP.HYPERLIQUID": 100_000.0,
            "ETH-PERP.HYPERLIQUID": 3_000.0,
            "SOL-PERP.HYPERLIQUID": 200.0,
        }
        posted = []

        def fake_get(_url: str, _key: str, path: str):
            if path == "/v1/account":
                return {"equity": 96_500.0, "seq": 2, "fills": 1}
            if path == "/v1/positions":
                return {
                    "items": [
                        {"symbol": "BTC-PERP.HYPERLIQUID", "qty": "0.02"},
                        {"symbol": "ETH-PERP.HYPERLIQUID", "qty": "-0.5"},
                        {"symbol": "SOL-PERP.HYPERLIQUID", "qty": "5"},
                    ]
                }
            if path.startswith("/v1/orders"):
                return {"items": []}
            raise AssertionError(path)

        def fake_post(_url: str, _key: str, payload: dict):
            posted.append(payload)
            return {"order": {"id": f"o{len(posted)}"}, "receipt": {"order_id": f"o{len(posted)}"}}

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            with redirect_stdout(io.StringIO()):
                rc = bot.run_cycle(
                    commit8="0123abcd",
                    live=True,
                    state_path=state_path,
                    api_key="k",
                    fetch_snapshots_fn=lambda: _make_snapshots(now_ms, closes_map, mids),
                    api_get_fn=fake_get,
                    api_post_order_fn=fake_post,
                    now_ms=now_ms,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(len(posted), 3)
            sides = {p["symbol"]: p["side"] for p in posted}
            self.assertEqual(sides["BTC-PERP.HYPERLIQUID"], "sell")
            self.assertEqual(sides["ETH-PERP.HYPERLIQUID"], "buy")
            self.assertEqual(sides["SOL-PERP.HYPERLIQUID"], "sell")
            self.assertTrue(bot.load_state(state_path)["halted"])

            # Subsequent cycle does nothing
            posted.clear()
            with redirect_stdout(io.StringIO()):
                rc2 = bot.run_cycle(
                    commit8="0123abcd",
                    live=True,
                    state_path=state_path,
                    api_key="k",
                    fetch_snapshots_fn=lambda: (_ for _ in ()).throw(AssertionError("should not fetch when halted")),
                    now_ms=now_ms,
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(posted, [])

    def test_stale_price_aborts_cycle(self) -> None:
        now_ms = 1_766_800_000_000
        closes_map = {sym: _make_closes(0.03, 0.03, 100.0) for sym in bot.ALLOWED_SYMBOLS}
        mids = {sym: 100.0 for sym in bot.ALLOWED_SYMBOLS}
        stale = _make_snapshots(now_ms - 5 * 3600 * 1000, closes_map, mids)
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = bot.run_cycle(
                    commit8="0123abcd",
                    live=False,
                    state_path=Path(tmp) / "state.json",
                    fetch_snapshots_fn=lambda: stale,
                    now_ms=now_ms,
                )
            self.assertEqual(rc, 0)
            ev = json.loads(buf.getvalue().strip())
            self.assertEqual(ev["event"], "cycle_aborted")
            self.assertTrue(ev["reason"].startswith("stale_candles_"))

    def test_future_candle_timestamp_aborts_cycle(self) -> None:
        now_ms = 1_766_800_000_000
        closes_map = {sym: _make_closes(0.03, 0.03, 100.0) for sym in bot.ALLOWED_SYMBOLS}
        mids = {sym: 100.0 for sym in bot.ALLOWED_SYMBOLS}
        future = _make_snapshots(now_ms + 10 * 3600 * 1000, closes_map, mids)
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = bot.run_cycle(
                    commit8="0123abcd",
                    live=False,
                    state_path=Path(tmp) / "state.json",
                    fetch_snapshots_fn=lambda: future,
                    now_ms=now_ms,
                )
            self.assertEqual(rc, 0)
            ev = json.loads(buf.getvalue().strip())
            self.assertEqual(ev["event"], "cycle_aborted")
            self.assertTrue(ev["reason"].startswith("stale_candles_"))

    def test_hard_stop_incomplete_flatten_does_not_halt(self) -> None:
        now_ms = 1_766_800_000_000
        closes_map = {sym: _make_closes(0.05, 0.05, 100.0) for sym in bot.ALLOWED_SYMBOLS}
        mids = {
            "BTC-PERP.HYPERLIQUID": 100_000.0,
            "ETH-PERP.HYPERLIQUID": 3_000.0,
            "SOL-PERP.HYPERLIQUID": 200.0,
        }
        posted = []

        def fake_get(_url: str, _key: str, path: str):
            if path == "/v1/account":
                return {"equity": 96_000.0, "seq": 2, "fills": 1}
            if path == "/v1/positions":
                # BTC notional = $10,000 (> 5% cap of $4,800) so flatten must be clipped
                return {"items": [{"symbol": "BTC-PERP.HYPERLIQUID", "qty": "0.10"}]}
            if path.startswith("/v1/orders"):
                return {"items": []}
            raise AssertionError(path)

        def fake_post(_url: str, _key: str, payload: dict):
            posted.append(payload)
            return {"order": {"id": "o1"}, "receipt": {"order_id": "o1"}}

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = bot.run_cycle(
                    commit8="0123abcd",
                    live=True,
                    state_path=state_path,
                    api_key="k",
                    fetch_snapshots_fn=lambda: _make_snapshots(now_ms, closes_map, mids),
                    api_get_fn=fake_get,
                    api_post_order_fn=fake_post,
                    now_ms=now_ms,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(len(posted), 1)
            self.assertLessEqual(float(posted[0]["qty"]) * 100_000.0, 96_000.0 * 0.05)
            self.assertFalse(bot.load_state(state_path)["halted"])
            events = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
            self.assertEqual(events[-1]["event"], "hard_stop_flatten_incomplete")

    def test_ambiguous_connection_error_advances_and_persists_counter(self) -> None:
        now_ms = 1_766_800_000_000
        secret_key = "ct_secret_should_never_appear"
        closes_map = {
            "BTC-PERP.HYPERLIQUID": _make_closes(0.04, 0.03, 100_000.0),
            "ETH-PERP.HYPERLIQUID": _make_closes(0.04, 0.03, 3_000.0),
            "SOL-PERP.HYPERLIQUID": _make_closes(0.0, 0.0, 200.0),
        }
        mids = {
            "BTC-PERP.HYPERLIQUID": 100_000.0,
            "ETH-PERP.HYPERLIQUID": 3_000.0,
            "SOL-PERP.HYPERLIQUID": 200.0,
        }
        seen_cids = []

        def fake_get(_u: str, _k: str, path: str):
            if path == "/v1/account":
                return {"equity": 100_000.0, "seq": 1, "fills": 0}
            if path == "/v1/positions":
                return {"items": []}
            return {"items": []}

        def fake_post(_u: str, _k: str, payload: dict):
            seen_cids.append(payload["client_order_id"])
            if payload["symbol"] == "BTC-PERP.HYPERLIQUID":
                raise RuntimeError(f"Connection error POST /v1/orders: echoed {secret_key}")
            return {"order": {"id": "o2"}, "receipt": {"order_id": "o2"}}

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = bot.run_cycle(
                    commit8="0123abcd",
                    live=True,
                    state_path=state_path,
                    api_key=secret_key,
                    fetch_snapshots_fn=lambda: _make_snapshots(now_ms, closes_map, mids),
                    api_get_fn=fake_get,
                    api_post_order_fn=fake_post,
                    now_ms=now_ms,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(seen_cids, ["mf1.0123abcd.1", "mf1.0123abcd.2"])
            self.assertEqual(bot.load_state(state_path)["counter"], 2)
            self.assertNotIn(secret_key, buf.getvalue())

    def test_malformed_positions_and_corrupt_state_and_rejected_order(self) -> None:
        now_ms = 1_766_800_000_000
        closes_map = {sym: _make_closes(0.04, 0.03, 100.0) for sym in bot.ALLOWED_SYMBOLS}
        mids = {"BTC-PERP.HYPERLIQUID": 100_000.0, "ETH-PERP.HYPERLIQUID": 3_000.0, "SOL-PERP.HYPERLIQUID": 200.0}

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state_path.write_text("{not valid json", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = bot.run_cycle(
                    commit8="0123abcd",
                    live=True,
                    state_path=state_path,
                    api_key="k",
                    fetch_snapshots_fn=lambda: _make_snapshots(now_ms, closes_map, mids),
                    api_get_fn=lambda _u, _k, p: {"equity": 100_000.0} if p == "/v1/account" else {"unexpected": True},
                    now_ms=now_ms,
                )
            self.assertEqual(rc, 0)
            events = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
            self.assertEqual(events[0]["event"], "state_load_warning")
            self.assertEqual(events[-1]["event"], "cycle_aborted")
            self.assertTrue(events[-1]["reason"].startswith("positions_invalid:"))

            # Rejected order payload without receipt must not count as accepted
            state_path.unlink()
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                bot.run_cycle(
                    commit8="0123abcd",
                    live=True,
                    state_path=state_path,
                    api_key="k",
                    fetch_snapshots_fn=lambda: _make_snapshots(now_ms, closes_map, mids),
                    api_get_fn=lambda _u, _k, p: {"equity": 100_000.0} if p == "/v1/account" else ({"items": []} if p == "/v1/positions" else {"items": []}),
                    api_post_order_fn=lambda _u, _k, _p: {"order": {"status": "rejected"}},
                    now_ms=now_ms,
                )
            res_events = [json.loads(line) for line in buf2.getvalue().strip().splitlines() if '"order_result"' in line]
            self.assertEqual(len(res_events), 3)
            self.assertTrue(all(not e["accepted"] for e in res_events))
            self.assertEqual([e["client_order_id"] for e in res_events], ["mf1.0123abcd.1", "mf1.0123abcd.2", "mf1.0123abcd.3"])
            self.assertEqual(bot.load_state(state_path)["counter"], 0)


class TestBindAndSandbox(unittest.TestCase):
    def test_bind_nonce_and_receipt_write(self) -> None:
        slug = "predicted-perps-week-01"
        acc = "acc_123"
        agt = "agt_456"
        expected_digest = hashlib.sha256(f"makefun predicted bind v1\n{slug}\n{acc}\n{agt}".encode("utf-8")).digest()
        expected = "mf1:" + base64.b32encode(expected_digest).decode("ascii").rstrip("=").lower()[:40]
        nonce = bind.compute_bind_nonce(slug, acc, agt)
        self.assertEqual(nonce, expected)
        self.assertRegex(nonce, re.compile(r"^mf1:[a-z2-7]{40}$"))

        captured = []
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "PREDICTED.json"
            bind.run_bind(
                base_url="https://api.example",
                api_key="k",
                slug=slug,
                account_id=acc,
                agent_id=agt,
                handle="northstar-perps-desk-mbbg",
                out_path=out_path,
                post_fn=lambda _u, _k, p: (captured.append(p), {"order": p, "receipt": {"order_id": "r1"}})[1],
            )
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0]["symbol"], "BTC-USD")
            self.assertEqual(captured[0]["asset_class"], "crypto")
            self.assertEqual(captured[0]["side"], "buy")
            self.assertEqual(captured[0]["type"], "limit")
            self.assertEqual(captured[0]["qty"], "0.0001")
            self.assertEqual(captured[0]["limit_price"], "1")
            self.assertEqual(captured[0]["time_in_force"], "gtc")
            self.assertEqual(captured[0]["client_order_id"], nonce)
            saved = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["handle"], "northstar-perps-desk-mbbg")
            self.assertEqual(saved["receipt"]["order_id"], "r1")

    def test_sandbox_copy_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot_dir = Path(tmp) / "bot"
            out_dir = Path(tmp) / "out"
            bot_dir.mkdir()
            src = bot_dir / "PREDICTED.json"
            src.write_text('{"handle": "northstar-perps-desk-mbbg", "order": {}, "receipt": {}}\n', encoding="utf-8")
            dst = sandbox.copy_predicted_receipt(bot_dir, out_dir)
            self.assertEqual(dst.read_bytes(), src.read_bytes())


if __name__ == "__main__":
    unittest.main()
