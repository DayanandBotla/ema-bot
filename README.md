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
