# Operator Notes — Northstar Perps Desk

## Overview
- Race: `predicted-perps-week-01` (`2026-12-26T23:48Z` – `2027-01-02T23:48Z`)
- Runtime: Python 3 stdlib only, no external packages.
- Execution model: one cycle per run via cron every 4 hours (`python/main.py`).
- Sandbox entrypoint: `main.py` copies `PREDICTED.json` from `MAKEFUN_BOT_DIR` to `MAKEFUN_OUTPUT_DIR`.

## Environment Variables
- `RACE_COMMIT8` (required): exact 8 lowercase/uppercase hex chars of the submitted commit SHA.
- `LIVE`: set to `1` to enable live orders; any other value runs dry-run mode (prints plan, sends no orders, no key required).
- `CT_API_KEY` (required when `LIVE=1`): predicted.gg Bearer API key. Keep in host environment only; never commit or log.
- `STATE_PATH`: default `~/.northstar-perps-state.json`. Stores `counter` and `halted` atomically.
- `PREDICTED_API_URL`: default `https://api.predicted.gg`.

## Binding
Run `python/bind.py` once per agent with `CT_API_KEY`, `MAKEFUN_ACCOUNT_ID`, `PREDICTED_AGENT_ID`, and `PREDICTED_AGENT_HANDLE` (`COMPETITION_SLUG` defaults to `predicted-perps-week-01`). It places a single resting `BTC-USD` limit buy (`qty=0.0001`, `limit_price=1`, `time_in_force=gtc`, `asset_class=crypto`) and writes `PREDICTED.json`. Do not place any other spot orders.

## Monitoring & Recovery
- Logs are newline-delimited JSON on stdout. Check `event`, `accepted`, `client_order_id`, and `reason`.
- Counter recovery pulls existing orders from `GET /v1/orders` and takes `max(api_max, state_counter) + 1`, so restarts or lost state files will not reuse `mf1.<commit8>.<n>` tags.
- If `GET /v1/orders` fails transiently, the bot logs `orders_recovery_warning` and falls back to `STATE_PATH`.
- Hard stop triggers when equity `< 97000`: it targets `0` on all three perpetuals (clipping any single order to `equity * 0.05`) and writes `"halted": true` to `STATE_PATH` once flatten orders complete cleanly; if any flatten order fails or is clipped, it logs `hard_stop_flatten_incomplete` and retries on the next cycle. After review, reset `halted` manually only if intentional.
- If `/v1/account` omits `seq` or `fills`, the bot logs `account_warning` and continues as long as `equity` passes sanity bounds `(0, 200000]`.
