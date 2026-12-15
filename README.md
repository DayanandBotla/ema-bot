# Sahi EMA 22/44 Intraday Sniper Bot (with Live UI Dashboard)

Intraday NIFTY50 ATM options auto-trading bot built for **Sahi Broker APIs** (`sahiapi`), starting in **Paper Mode** with a real-time web dashboard.

## Strategy Rules Implemented
- **Signal Chart:** NIFTY50 Spot, **5-minute** candles using **EMA 22** and **EMA 44** (EMA 200 ignored).
- **Entry:** On a closed 5-minute candle where EMA 22 crosses EMA 44 upward (**ATM CE**) or downward (**ATM PE**), gated by a **0–100 Signal Quality Scorer** (default `100/100`: direction & close vs EMA 22, body-to-range ratio, candle range sanity, anti-chop recent-cross guard, EMA 22 slope momentum) plus **EMA 44 Trend Slope** confirmation.
- **Stop-Loss:** Triggered on **5-minute candle close** beyond the signal candle (`Signal Low - buffer` for CE, `Signal High + buffer` for PE), plus an optional broker-side catastrophe `SL-LMT` in LIVE mode.
- **Exits — "Let Chart Move Run" (Default):**
  - Holds winners through normal intraday noise and exits only on **5m Close SL Hit**, **Opposite 22/44 Crossover Reversal**, **Max Daily Loss**, or **15:15 IST Auto Square-Off**.
- **Optional Trailing Exits (Off by default, Toggleable on Dashboard):**
  - **EMA 22 Chasing Trail:** Exits on a 5-min close below EMA 22 (CE) or above EMA 22 (PE).
  - **Profit-Jump Lock TSL:** Every **₹1,000** profit jump (configurable) ratchets up a real-time locked profit floor.
- **Risk Guardrails:** **Max Daily Loss** input before start (default **₹5,000**, auto-squares off & halts bot if breached), **Max Trades** unlimited (`0`) by default, **Position Sizing** toggle (`Fixed Lots` or `Capital Based ₹`), and auto square-off at `15:15 IST`.

## Safety behaviour (LIVE)
- An order whose outcome is unknown (timeout, missing id) is reconciled against broker positions; if positions cannot be read, new entries halt.
- The exit SELL is sent only after the broker catastrophe SL (SL-MKT) is confirmed cancelled, so the bot cannot double-sell into a short.
- Failed or partially filled exits stay pending and are retried; a max-loss halt only stops the bot once it is flat. **Stop** squares off first and refuses if the exit fails.
- State is kept per mode and feed (`bot_state_<mode>_<feed>.json`); starting PAPER is refused while today's LIVE state has an open position. On every LIVE connect the position is reconciled with the broker.
- P&L (PAPER and LIVE) is net of itemised charges (`costs.py`; STT 0.15% on sold premium since 1 Apr 2026). PAPER buys at the ask and sells at the bid.

## Dashboard security (required before exposing it)
- Every page, API endpoint and the websocket require HTTP Basic auth from `DASHBOARD_USER` / `DASHBOARD_PASSWORD` (12+ characters by default; `DASHBOARD_MIN_PASSWORD_LENGTH` can lower it, never below 8). Without them, only direct `127.0.0.1` requests are served; requests arriving through a reverse proxy are refused.
- `python app.py` refuses to bind a non-loopback `HOST` without credentials.
- POSTs (Start, Stop, Square-off, settings) need the `X-Requested-With: ema-dashboard` header (the dashboard sends it), which blocks cross-site request forgery.
- 10 *distinct* wrong passwords from one client within 5 minutes lock it out until that window expires (a stale tab retrying an old password counts once). While locked, the correct password is refused too, so the lock cannot confirm a guess. After a password change the dashboard stops reconnecting and asks you to reload and sign in again.
- LIVE mode is refused unless the server has `ALLOW_LIVE_TRADING=true`.
- Serve it publicly only behind HTTPS (e.g. nginx or Caddy with a certificate); Basic auth over plain HTTP exposes the password.

## Journals and filter analysis
Every closed trade is appended to `logs/trades.jsonl` and `logs/trades.csv` (date, LTP/bid/ask vs actual fill at entry and exit, charges, MFE/MAE, whether the R-target was touched, signal features). Every evaluated crossover is appended to `logs/decisions.jsonl` with all checks and the outcome (TAKEN / REJECTED / SKIPPED and why). The files are never rotated or deleted by the bot.

All optional filters run in **shadow mode**: each one is evaluated and logged on every crossover whether its flag is on or off, so one PAPER run on the Sahi feed compares them all on the same signals:

```bash
python3 analyze_journal.py --mode PAPER          # kept vs would-have-blocked, per filter, after costs
```

Optional filters (all **off** by default and **not validated on data**): `enable_extension_filter`, `enable_prior_run_filter`, `enable_gap_filter`, `enable_late_entry_cutoff`, `enable_expiry_day_cutoff`, `enable_same_dir_block_after_loss`, `session_aware_atr`, plus `enable_r_target` (fixed target at `target_r_mult` x the signal-candle SL distance) and `sizing_mode="RISK_BASED"`. Under ~100 trades per group, treat any difference as noise.

## Backtest
```bash
python3 backtest.py --source sahi --days 365 --split-date 2026-07-01 --folds 4 \
    --set enable_extension_filter=true --trades-jsonl-out bt.jsonl
python3 analyze_journal.py --trades bt.jsonl
```
Option premiums are **modelled** (Black-Scholes by real days-to-expiry with `--iv` or `--vix-csv`); they are not market prices. Decisions use bar close times like live; costs are itemised; drawdown is mark-to-market.

## Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env        # Add your Sahi API keys when ready for SAHI feed
uvicorn app:app --host 127.0.0.1 --port 8000
# or: python app.py
```

When `.env` contains `SAHI_KEY_ID` and `SAHI_SECRET` (plus `SAHI_TOTP_SECRET` if required), launching the server **automatically starts trading in `PAPER MODE` using the `SAHI` live feed** (or falls back to the built-in simulator if credentials are absent). Set `AUTO_START_PAPER=false` in `.env` to boot idle instead.

Open **http://127.0.0.1:8000** in your browser:
1. Monitor live NIFTY50 5-min candles, EMA 22/44 signals, quality checks, and simulated ATM fills automatically in **PAPER MODE**.
2. Click **Stop** if you want to adjust any settings before restarting.
3. Only switch to **LIVE MODE** after validating Paper Mode and registering your machine's static IPv4 in the Sahi API Dashboard.

## Run Unit Tests

```bash
python3 -m unittest discover -s tests -v
```
