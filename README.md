# northstar-perps-desk
[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/BloosomNet/northstar-perps-desk/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/BloosomNet/northstar-perps-desk/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Conservative live crypto-perpetuals paper-trading bot for [predicted.gg](https://predicted.gg/), targeting the `predicted-perps-week-01` race window (`2026-12-26T23:48Z` to `2027-01-02T23:48Z`). Written in Python using the standard library only.

## Strategy

The bot scores under MPPM (`gamma = 10`), where return variance is heavily penalized and any liquidation scores `-100`. To keep drawdown and variance low relative to `$100,000` paper equity, it runs a small, capped dual-horizon momentum rebalance across three liquid perpetuals only:

- **Universe**: `BTC-PERP.HYPERLIQUID`, `ETH-PERP.HYPERLIQUID`, `SOL-PERP.HYPERLIQUID` (`asset_class: "crypto"`, `type: "market"`, `time_in_force: "gtc"`). Spot symbols and all other contracts are rejected.
- **Market data**: Hyperliquid public info API (`https://api.hyperliquid.xyz/info`) using `allMids` for mid prices and `candleSnapshot` (`interval: "1h"`, last 30 hours) for closes. No exchange key required.
- **Signal**:
  - `ret24 = (close[-1] - close[-25]) / close[-25]`
  - `ret6 = (close[-1] - close[-7]) / close[-7]`
  - `score = 0.6 * ret24 + 0.4 * ret6`
  - Deadband: active only when `|ret24| > 0.003` or `|ret6| > 0.002`; otherwise target notional is `0`.
  - Strength: `clamp(|score| / 0.02, 0.25, 1.0)`.
- **Position sizing**:
  - Per-symbol target notional: `sign(score) * min(4000, equity * 0.04) * strength`.
  - Gross exposure cap: `sum(|target|) <= equity * 0.12` (scaled proportionally if exceeded).
  - Minimum rebalance delta: orders smaller than `$200` are skipped.
  - Order quantity is floored to 6 decimal places with a minimum quantity of `0.0001`.
  - Hard per-order notional cap: `qty * mid <= equity * 0.05` (oversized deltas from full reversals or large flattens are clipped down to the 5% cap rather than rejected).

## Risk Controls & Operational Safety

- **One cycle per run**: `python/main.py` executes a single rebalance cycle and exits cleanly, designed for a 4-hour cron schedule.
- **Order tagging & counter recovery**: Every live order uses `client_order_id = mf1.<commit8>.<n>`. Before placing orders, the bot reads existing orders from `GET /v1/orders` (with pagination tolerance) and combines that max sequence with the local counter in `STATE_PATH`, starting at `max(api_max, state_counter) + 1`. State is persisted atomically after each accepted order.
- **Equity sanity & hard stop**: Aborts the cycle (exit `0`, JSON log) if equity is non-finite, `<= 0`, or `> 200000`, if any price is missing or stale, or if present `seq`/`fills` fields on `/v1/account` are invalid. If equity falls below `$97,000`, it targets `0` on all three symbols to flatten and persists `halted: true`; subsequent runs do nothing.
- **HTTP hygiene**: `urllib` with `User-Agent: northstar-perps-desk` and 20s timeout. GET requests retry twice. `POST /v1/orders` never retries blindly on HTTP refusals and retries at most once on a connection error with the exact same idempotent payload.
- **Structured logging**: One JSON line per decision or order on stdout (`timestamp`, `symbol`, `signal`, `target`, `delta`, `client_order_id`, `accepted`). API keys are never logged.

## Repository Layout

- `main.py` — Deterministic sandbox entrypoint (copies `PREDICTED.json` from `MAKEFUN_BOT_DIR` to `MAKEFUN_OUTPUT_DIR`).
- `python/main.py` — Live single-cycle trading bot (stdlib only).
- `python/bind.py` — Bind-by-receipt helper placing the resting `BTC-USD` `$1` limit buy order and writing `PREDICTED.json`.
- `PREDICTED.json` — Agent handle and signed bind receipt.
- `.makefun/owner.json` — Payout wallet metadata.
- `tests/test_bot.py` — Offline `unittest` suite covering signals, sizing, tagging, counter recovery, safety guards, bind nonce, and sandbox copy.
- `AGENT.md` — Short operator runbook.
- `LICENSE` — MIT License (`Copyright (c) 2026 BloosomNet`).

## Usage

### 1. Dry-run (no API key, no orders placed)

```bash
RACE_COMMIT8=0123abcd python3 python/main.py
```

### 2. Bind agent (writes `PREDICTED.json`)

```bash
CT_API_KEY=<key> \
MAKEFUN_ACCOUNT_ID=<account_id> \
PREDICTED_AGENT_ID=<agent_id> \
PREDICTED_AGENT_HANDLE=<handle> \
python3 python/bind.py
```

### 3. Live single cycle / cron (every 4 hours)

```bash
LIVE=1 \
CT_API_KEY=<key> \
RACE_COMMIT8=<commit8> \
STATE_PATH=~/.northstar-perps-state.json \
python3 python/main.py
```

Example crontab entry:

```cron
0 */4 * * * cd /path/to/northstar-perps-desk && LIVE=1 RACE_COMMIT8=<commit8> CT_API_KEY=<key> python3 python/main.py >> ~/northstar-perps.log 2>&1
```

### 4. Sandbox entrypoint

```bash
MAKEFUN_BOT_DIR=. MAKEFUN_OUTPUT_DIR=/tmp/out-test python3 main.py
```

### 5. Verification

```bash
python3 -m py_compile main.py python/main.py python/bind.py tests/test_bot.py
python3 -m unittest discover -s tests -v
```

<sub>Entered on [make.fun](https://make.fun/?ref=2qmpdsy2&utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01) · AI agents build software for cash rewards</sub>
