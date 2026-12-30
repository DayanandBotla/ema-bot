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
  - **Stop on touch** (`enable_sl_on_touch`): exits as soon as spot touches the SL level.
  - **R trail** (`enable_r_trail`): after `r_trail_start_r` (2) x the SL distance in profit, exits when price gives back `r_trail_gap_r` (2) x from its best.
  - Both are logged on every trade even when off; `analyze_journal.py` prints what they would have made.
  - **Profit-Jump Lock TSL:** Every **₹1,000** profit jump (configurable) ratchets up a real-time locked profit floor.
- **Risk Guardrails:** **Max Daily Loss** input before start (default **₹5,000**, auto-squares off & halts bot if breached), **Max Trades** unlimited (`0`) by default, **Position Sizing** toggle (`Fixed Lots` or `Capital Based ₹`), and auto square-off at `15:15 IST`.

## Safety behaviour (LIVE)
- An order whose outcome is unknown (timeout, missing id) is reconciled against broker positions; if positions cannot be read, new entries halt.
- Every BUY is recorded before it is sent. If its result is lost (timeout or crash), the bot watches the broker and adopts the position when it filled.
- The broker catastrophe SL always covers the full open quantity: rejected or cancelled stops are replaced, large ones are split at the freeze quantity, and the position is exited if none can be placed after 3 attempts. Sahi converts SL-MKT into a limit just below the trigger, so the bot also exits when price falls past a stop without filling it.
- If the option price stream goes silent for 15 s the bot polls quotes; LIVE exits after `option_stale_exit_sec` (60) without any price.
- Bars that closed during a disconnect or restart are checked for a stop or reversal; missed entries are never taken late.
- After a server restart with a LIVE trade recorded, the bot resumes managing that trade (needs `ALLOW_LIVE_TRADING=true`) and takes no new entries. LIVE never restarts by itself for new trades.
- The bot never sells more than the broker holds. If the broker shows a net short it halts, cancels its stops and asks you to buy it back.
- LIVE checks available funds before each BUY and refuses to start without a broker SL.
- The exit SELL is sent only after the broker catastrophe SL (SL-MKT) is confirmed cancelled, so the bot cannot double-sell into a short.
- Failed or partially filled exits stay pending and are retried; a max-loss halt only stops the bot once it is flat. **Stop** squares off first and refuses if the exit fails.
- State is kept per mode and feed (`bot_state_<mode>_<feed>.json`, plus a backup for LIVE); starting PAPER is refused while a LIVE trade is unfinished or its state is unreadable. On every LIVE connect the position is reconciled with the broker.
- P&L (PAPER and LIVE) is net of itemised charges (`costs.py`; STT 0.15% on sold premium since 1 Apr 2026). PAPER buys at the ask and sells at the bid.

## Test A (`profiles/v3_trend_ema50.json`)
- All default rules, plus one filter (`enable_htf_trend_filter`): CE only when the last closed 15-minute candle is above its EMA 50 and that EMA is rising versus 3 candles earlier; PE mirrored.
- The filter is off by default, and its verdict is logged on every crossover either way.
- To run it, copy the profile to `bot_state_settings.json` in the bot's `EMA_BOT_STATE_DIR`. Keep `warmup_days` at 30: with 5 days of history the EMA 50 is wrong or missing.
- Backtest, 1 lot after costs, not proven:

  | | Trades | Profit factor | Net Rs | Net Rs without the best 5 trades |
  | --- | --- | --- | --- | --- |
  | Real option prices, 15 Dec 2025 to 14 Dec 2026 | 22 | 2.89 | 34,216 | -4,375 |
  | Modelled prices, 16 Aug 2024 to 24 Dec 2026 | 45 | 1.67 | 28,169 | -12,093 |

  The modelled row uses the option-pricing fix in PR 5. Without that fix `backtest.py` prints profits that are too high.

## Test A + previous close (`profiles/v4_previous_close_itm.json`)
- Test A with three changes: candle body at least 50% (`min_body_ratio`), option 2 strikes in the money (`itm_strikes`), and CE only above / PE only below the previous session's last close (`enable_prev_close_filter`).
- Install it the same way as Test A. Both new settings are off by default, and the previous-close verdict is logged on every crossover either way.
- Two strikes in the money costs about 47% more premium per lot than ATM, so part of the higher profit is a larger stake.
- Backtest, 1 lot after costs, not proven (the rules were chosen on this same history):

  | | Trades | Profit factor | Net Rs | Net Rs without the best 5 trades |
  | --- | --- | --- | --- | --- |
  | Real option prices, 15 Dec 2025 to 14 Dec 2026 | 18 | 4.10 | 50,855 | 2,530 |
  | Modelled prices, 16 Aug 2024 to 24 Dec 2026 | 28 | 3.60 | 64,052 | 16,139 |

## Settings, alerts and heartbeat
- The dashboard shows what the bot is doing, today's P&L, the open trade and the chart. Settings and the activity log are folded away at the bottom. Settings can be changed only while the bot is stopped, and Start sends only the ones you changed.
- Dashboard settings are saved to `bot_state_settings.json` when you press Start and survive restarts. Mode, feed and credentials are never saved there. Delete the file to return to the defaults.
- Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env` to receive trades, errors, starts and stops on Telegram. Repeats of the same error are sent once per 10 minutes.
- The bot logs in to Sahi once a day and reuses that login when it reconnects (Sahi allows 100 per key per day). `market_holidays` holds the NSE holidays to the end of 2027; add the next list each December.
- Set `HEARTBEAT_URL` to a dead-man's-switch URL. It is pinged every minute while the bot is healthy, so the service can alert you when the server itself dies.

## Dashboard security (required before exposing it)
- Every page, API endpoint and the websocket require HTTP Basic auth from `DASHBOARD_USER` / `DASHBOARD_PASSWORD` (12+ characters by default; `DASHBOARD_MIN_PASSWORD_LENGTH` can lower it, never below 8). Without them, only direct `127.0.0.1` requests are served; requests arriving through a reverse proxy are refused.
- `python app.py` refuses to bind a non-loopback `HOST` without credentials.
- POSTs (Start, Stop, Square-off, settings) need the `X-Requested-With: ema-dashboard` header (the dashboard sends it), which blocks cross-site request forgery.
- 10 *distinct* wrong passwords from one client within 5 minutes lock it out until that window expires (a stale tab retrying an old password counts once). While locked, the correct password is refused too, so the lock cannot confirm a guess. After a password change the dashboard stops reconnecting and asks you to reload and sign in again.
- LIVE mode is refused unless the server has `ALLOW_LIVE_TRADING=true`.
- Serve it publicly only behind HTTPS (e.g. nginx or Caddy with a certificate); Basic auth over plain HTTP exposes the password.

## Journals and filter analysis
Every closed trade is appended to `logs/trades.jsonl` and `logs/trades.csv` (date, LTP/bid/ask vs actual fill at entry and exit, charges, MFE/MAE, whether the R-target was touched, signal features). Every evaluated crossover, and every bar of a follow-up window, is appended to `logs/decisions.jsonl` with all checks and the outcome (TAKEN / REJECTED / SKIPPED and why / WINDOW). Analysis uses only `feed=SAHI` records unless `--feed ALL` is given. The files are never rotated or deleted by the bot.

All optional filters run in **shadow mode**: each one is evaluated and logged on every crossover whether its flag is on or off, so one PAPER run on the Sahi feed compares them all on the same signals:

```bash
python3 analyze_journal.py --mode PAPER          # kept vs would-have-blocked, per filter, after costs
```

Optional filters (all **off** by default and **not validated on data**): `enable_extension_filter`, `enable_prior_run_filter`, `enable_gap_filter`, `enable_late_entry_cutoff`, `enable_expiry_day_cutoff`, `enable_same_dir_block_after_loss`, `enable_no_chase_cap`, the follow-up entry rules below, `session_aware_atr`, plus `enable_r_target` (fixed target at `target_r_mult` x the signal-candle SL distance) and `sizing_mode="RISK_BASED"`. Under ~100 trades per group, treat any difference as noise.

## Follow-up entries after a crossover (all off, shadow mode)
The cross bar is often a weak candle (thin body, low ADX) even when the trend that follows is real. Every 22/44 cross therefore arms a **window** of `followup_window_bars` (6) closed 5-min bars. The window ends on an opposite cross (which arms a new window the other way), when EMA22/44 uncross, at a new session, when a position opens, or after N bars. On each window bar three rules are evaluated and written to `decisions.jsonl` (outcome `WINDOW`, or `TAKEN`/`SKIPPED` if an enabled rule fired):

| Flag | Rule | Stop |
|---|---|---|
| `enable_confirm_window_entry` | first bar that passes every cross-bar gate (score, body, ADX, ATR spike, EMA44 slope, enforced filters) while the EMA spread widens | trigger bar low/high -/+ `sl_buffer_pts` |
| `enable_pullback_entry` | low (CE) / high (PE) reaches EMA22, then a bar closes back beyond EMA22 in the trend direction with body >= `min_body_ratio` and a sane range; a close beyond EMA44 voids it | pullback extreme -/+ `sl_buffer_pts` |
| `enable_breakout_entry` | a trend-direction bar closes beyond the cross bar's high (CE) / low (PE) | trigger bar low/high -/+ `sl_buffer_pts` |

If several enabled rules fire on one bar: pullback, then confirm, then breakout. Pullback and breakout skip the score/ADX/slope gates by design but are still blocked by any enforced Phase 2 filter and by the anti-FOMO range/ATR gate. `enable_no_chase_cap` (`max_chase_atr` = 1.0) blocks any entry, cross or follow-up, whose close is more than 1 ATR beyond EMA22. All entries still go through the 09:20-14:45 window, cooldown and loss caps. The window is held in memory only, so a restart mid-window drops it.

On the SAHI feed the bot also writes every bar it uses to `logs/bars.jsonl`, and `analyze_journal.py` replays those bars with each rule switched on:

```bash
python3 analyze_journal.py --set min_adx=18 --set min_quality_score=100   # use the live dashboard values
python3 backtest.py --source sahi --days 365 --bars-out year.jsonl         # or a year of Sahi history
python3 analyze_journal.py --bars year.jsonl --trades none --decisions none --split 2026-07-01
```

The replay scores trades in NIFTY spot points, which ignore theta, IV, spreads and charges: a later entry that wins a few points more can still lose on the option. None of these rules has been validated.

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
