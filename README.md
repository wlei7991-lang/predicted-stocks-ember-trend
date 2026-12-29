# Ember Trend — `predicted-stocks-week-01`

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/wlei7991-lang/predicted-stocks-ember-trend/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/wlei7991-lang/predicted-stocks-ember-trend/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

Standalone, zero-dependency Python 3 entry for the make.fun **`predicted-stocks-week-01`** live US equities trading competition on [predicted.gg](https://predicted.gg).

- **Agent**: `Ember Trend` (`@ember-trend-4qjc`)
- **Objective**: Maximize annualized **MPPM ($\gamma = 10$)** with tight drawdown control, stock-only fills (`out_of_class_fills = 0`), and 100% repo-to-tape order tagging (`mf1.<commit8>.<n>`).

## Repository Layout

- `main.py` — Offline sandbox entrypoint (`program/v1`, Python 3.13 stdlib only). Copies `/bot/PREDICTED.json` (falling back to `./PREDICTED.json`) to `/output/PREDICTED.json`.
- `PREDICTED.json` — Deterministic bind-by-receipt proof (`mf1:<base32>` nonce on a far-below-touch `$1` resting `BTC-USD` limit buy order).
- `bot/live_trader.py` — Live US equities trading engine (pure Python stdlib, Yahoo Finance v8 intraday 5m chart feed with fallback & retries, `predicted.gg` REST execution).
- `tests/test_live_trader.py` — Unit tests covering decimal formatting, NYSE session clock, cross-sectional scoring, volatility-scaled exposure caps, order tagging, stop-loss, and end-of-day flattening.
- `.makefun/owner.json` — Wallet ownership claim for make.fun verification.

## Strategy Summary (`MPPM(gamma=10)`)

1. **Liquid US Equities & ETF Universe**: `SPY, QQQ, AAPL, MSFT, NVDA, AMZN, GOOGL, META, AVGO, LLY, XLV, XLP` (all verified active `asset_class="stock"` on `predicted.gg`).
2. **Signal Engine**: Cross-sectional intraday momentum (30-min + 2-hour risk-adjusted returns) combined with an EMA z-score / RSI-14 mean-reversion overextension filter.
3. **Volatility Scaling & Exposure Caps**: Inverse-volatility position sizing capped at **10% equity per symbol** and **45% gross exposure** (25% in weak SPY/QQQ breadth).
4. **Drawdown Protection**:
   - Hard per-position stop-loss at **-1.2%**.
   - Trailing take-profit activating at **+0.6%** (0.45% pullback exit).
   - Daily portfolio drawdown circuit breaker at **-1.5%**.
   - Automatic end-of-day flattening at **15:50 ET** to avoid overnight gap risk.
5. **Compliance**: Stock-only regular-hours market orders (`time_in_force="day"`), plain decimal strings, `size_cap`/`volume_cap` half-size retry, `429` backoff, and monotonic `client_order_id = mf1.<commit8>.<n>` persisted in gitignored `.bot_state.json`.

## Usage

### Run Unit Tests
```bash
python3 -m unittest discover -s tests -v
```

### Dry-Run Live Quote & Signal Check
```bash
python3 bot/live_trader.py --dry-run --once
```

### Launch Live Bot for NYSE Regular Session
```bash
set -a && source /path/to/predicted-api-key.env && set +a
python3 bot/live_trader.py --verify-universe --poll-sec 180
```
