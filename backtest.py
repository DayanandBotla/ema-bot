"""
Historical backtester for the EMA 22/44 NIFTY options bot.

Read before trusting any number it prints:
  - Without real option prices the premium is MODELLED. The default model is Black-Scholes on the
    ATM strike with the real weekly-expiry calendar (Thursday, Tuesday from 1 Sep 2025) and a
    constant IV (--iv) or an India VIX series (--vix-csv). It captures theta/gamma by days to
    expiry, but not intraday IV moves or the real bid-ask. Treat rupee results as estimates;
    compare filters on the same model, and check sensitivity to --iv and --slippage.
  - Time to expiry is measured in market movement, not clock hours: most of a day's movement happens
    in market hours, so an expiry-day option keeps far more value at 09:30 than 6 hours out of 24.
    Against real NIFTY prices (Dec 2025 to Dec 2026) this model was still optimistic for most versions.
  - --pricing legacy reproduces the old fixed-premium model (Rs 160, delta 0.5, 2.5 pts/hr theta)
    for comparison only.
  - Timing matches live: a bar is acted on at its CLOSE time (bar start + 5 min); square-off
    happens at the close of the bar that ends at 15:15.
  - Costs are itemised (costs.py) and slippage is applied per side in option points.
  - Use --split-date for an in-sample / out-of-sample report and --folds for chronological
    walk-forward periods. Never tune on the full dataset.

Run on Sahi history:   python3 backtest.py --source sahi --days 365 --split-date 2026-07-01
Run on a 5-min CSV:     python3 backtest.py --csv nifty_5m.csv --folds 4
CSV columns: timestamp/datetime (bar START, IST), open, high, low, close[, volume]
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Callable, Collection, Optional

from dotenv import load_dotenv

from config import BotConfig
from costs import rates_from_config, round_trip_charges
from expiry import nifty_weekly_expiry
from strategy import Candle, EMASniperStrategy, IST

load_dotenv()

RISK_FREE = 0.065
TRADING_DAYS_PER_YEAR = 252.0
SESSION_SECONDS = 375 * 60  # 09:15 to 15:30
# Share of NIFTY's daily variance between one close and the next open, measured on 16 Aug 2024 to 24 Dec 2026
OVERNIGHT_VARIANCE_SHARE = 0.433


def parse_timestamp_ms(val: str) -> int:
    val = val.strip()
    if val.isdigit():
        num = int(val)
        return num if num > 10_000_000_000 else num * 1000
    for fmt in (
        "%Y-%m-%d %H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M",
    ):
        try:
            dt = datetime.strptime(val, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    raise ValueError(f"Unrecognized timestamp format: {val}")


def load_candles_from_csv(path: str) -> list[Candle]:
    by_ts: dict[int, Candle] = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError("CSV file has no header row.")
        fields = {name.strip().lower(): name for name in reader.fieldnames}
        ts_col = next((fields[k] for k in ("timestamp", "datetime", "date", "time") if k in fields), None)
        if not ts_col:
            raise ValueError("CSV must contain a timestamp/datetime/date/time column.")
        for col in ("open", "high", "low", "close"):
            if col not in fields:
                raise ValueError(f"CSV missing required '{col}' column.")
        for row in reader:
            ts_ms = parse_timestamp_ms(row[ts_col])
            o = float(row[fields["open"]])
            h = float(row[fields["high"]])
            l = float(row[fields["low"]])
            c = float(row[fields["close"]])
            vol = float(row[fields["volume"]]) if "volume" in fields and row[fields["volume"]] else 0.0
            if not all(math.isfinite(v) and v > 0 for v in (o, h, l, c)):
                continue
            if h < max(o, c) or l > min(o, c):
                continue
            by_ts[ts_ms] = Candle(ts_ms, o, h, l, c, vol if math.isfinite(vol) else 0.0)
    return [by_ts[ts] for ts in sorted(by_ts)]


def load_vix_series(path: str) -> list[tuple[int, float]]:
    """CSV with a timestamp column and close (India VIX level, e.g. 13.5). Returns sorted (ts_ms, iv)."""
    out: list[tuple[int, float]] = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fields = {name.strip().lower(): name for name in (reader.fieldnames or [])}
        ts_col = next((fields[k] for k in ("timestamp", "datetime", "date", "time") if k in fields), None)
        if not ts_col or "close" not in fields:
            raise ValueError("VIX CSV needs a timestamp column and a close column.")
        for row in reader:
            v = float(row[fields["close"]])
            if math.isfinite(v) and v > 0:
                out.append((parse_timestamp_ms(row[ts_col]), v / 100.0))
    out.sort()
    return out


# ---------------------------------------------------------------- option pricing

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(spot: float, strike: float, years: float, iv: float, option_type: str, r: float = RISK_FREE) -> float:
    """Black-Scholes price of a European option (NSE index options are European)."""
    intrinsic = max(0.0, spot - strike) if option_type == "CE" else max(0.0, strike - spot)
    if years <= 0 or iv <= 0:
        return intrinsic
    sq = iv * math.sqrt(years)
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * years) / sq
    d2 = d1 - sq
    if option_type == "CE":
        return spot * _norm_cdf(d1) - strike * math.exp(-r * years) * _norm_cdf(d2)
    return strike * math.exp(-r * years) * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def select_expiry(dt_ist: datetime, cfg: BotConfig) -> date:
    """Mirrors the live contract choice: nearest weekly expiry, the next one after 13:00 on expiry day."""
    exp = nifty_weekly_expiry(dt_ist.date(), cfg.holiday_set())
    if exp == dt_ist.date() and cfg.use_next_expiry_after_1300 and dt_ist.strftime("%H:%M") >= "13:00":
        exp = nifty_weekly_expiry(dt_ist.date() + timedelta(days=1), cfg.holiday_set())
    return exp


def years_to_expiry(dt_ist: datetime, expiry: date, holidays: Collection[str] = ()) -> float:
    """
    Trading days of movement left until expiry (15:30), in years of 252 days. A trading day is the
    overnight move into it (OVERNIGHT_VARIANCE_SHARE) plus its session, spread evenly over the session.
    """
    days = 0.0
    day = dt_ist.date()
    if day <= expiry and _is_trading_day(day, holidays):
        close = datetime.combine(day, dtime(15, 30), tzinfo=IST)
        left = (close - dt_ist).total_seconds() / SESSION_SECONDS
        days += (1.0 - OVERNIGHT_VARIANCE_SHARE) * min(1.0, max(0.0, left))
    while day < expiry:
        day += timedelta(days=1)
        days += _is_trading_day(day, holidays)
    return days / TRADING_DAYS_PER_YEAR


def _is_trading_day(day: date, holidays: Collection[str]) -> bool:
    return day.weekday() < 5 and day.isoformat() not in holidays


def estimate_atm_option_price(
    entry_spot: float,
    spot: float,
    option_type: str,
    base_premium: float = 160.0,
    held_minutes: float = 0.0,
    theta_pts_per_hr: float = 2.5,
) -> float:
    """LEGACY model (fixed premium, delta 0.5, constant theta). Kept only for comparison."""
    delta = 0.50 if option_type == "CE" else -0.50
    move = (spot - entry_spot) * delta
    gamma = 0.0005 * ((spot - entry_spot) ** 2)
    theta_decay = max(0.0, held_minutes / 60.0) * max(0.0, theta_pts_per_hr)
    return max(1.0, round(base_premium + move + gamma - theta_decay, 2))


class OptionPricer:
    """Prices the traded option at any spot/time during a trade."""

    def __init__(self, cfg: BotConfig, mode: str = "bs", iv: float = 0.13,
                 vix: Optional[list[tuple[int, float]]] = None,
                 base_premium: float = 160.0, theta_pts_per_hr: float = 2.5):
        self.cfg, self.mode, self.iv, self.vix = cfg, mode, iv, vix or []
        self.base_premium, self.theta = base_premium, theta_pts_per_hr
        self._vix_idx = 0
        self._holidays = frozenset(cfg.holiday_set())

    def iv_at(self, ts_ms: int) -> float:
        if not self.vix:
            return self.iv
        while self._vix_idx + 1 < len(self.vix) and self.vix[self._vix_idx + 1][0] <= ts_ms:
            self._vix_idx += 1
        return self.vix[self._vix_idx][1]

    def price(self, *, option_type: str, strike: float, expiry: date, entry_spot: float,
              entry_ts_ms: int, spot: float, ts_ms: int) -> float:
        if self.mode == "legacy":
            held = max(0.0, (ts_ms - entry_ts_ms) / 60_000.0)
            return estimate_atm_option_price(entry_spot, spot, option_type, self.base_premium, held, self.theta)
        dt = datetime.fromtimestamp(ts_ms / 1000, tz=IST)
        px = bs_price(spot, strike, years_to_expiry(dt, expiry, self._holidays), self.iv_at(ts_ms), option_type)
        return max(0.05, round(px, 2))


# ---------------------------------------------------------------- metrics

def summarize(trades: list[dict], label: str = "") -> dict:
    n = len(trades)
    pnls = [t["pnl_rs"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gp, gl = sum(wins), abs(sum(losses))
    cum = peak = dd = 0.0
    for pnl in pnls:
        cum += pnl
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    streak = worst = 0
    for pnl in pnls:
        streak = streak + 1 if pnl <= 0 else 0
        worst = max(worst, streak)
    out: dict[str, Any] = {
        "label": label,
        "trades": n,
        "win_rate_pct": round(len(wins) / n * 100, 2) if n else 0.0,
        "profit_factor": round(gp / gl, 2) if gl > 0 else ("INF" if gp > 0 else 0.0),
        "avg_win_rs": round(gp / len(wins), 2) if wins else 0.0,
        "avg_loss_rs": round(-gl / len(losses), 2) if losses else 0.0,
        "expectancy_rs": round(sum(pnls) / n, 2) if n else 0.0,
        "net_pnl_rs": round(sum(pnls), 2),
        "closed_trade_max_dd_rs": round(dd, 2),
        "max_losing_streak": worst,
    }
    if n < 100:
        out["warning"] = f"only {n} trades: too few to conclude anything"
    return out


# ---------------------------------------------------------------- backtest

def run_backtest(
    candles: list[Candle],
    config: BotConfig,
    slippage_pts: float = 1.0,
    pricer: Optional[OptionPricer] = None,
    theta_pts_per_hr: float = 2.5,
    base_premium: float = 160.0,
    on_decision: Optional[Callable[[dict], None]] = None,
) -> dict:
    """
    Replays 5-min candles through the live strategy code. `on_decision` receives one record per
    evaluated crossover (same shape as logs/decisions.jsonl) for offline filter analysis.
    """
    pricer = pricer or OptionPricer(config, mode="bs")
    if pricer.mode == "legacy":
        pricer.theta, pricer.base_premium = theta_pts_per_hr, base_premium
    strat = EMASniperStrategy(config)
    rates = rates_from_config(config)
    lot_size = config.default_lot_size
    bar_ms = config.timeframe_min * 60_000

    trades: list[dict] = []
    rejected_signals = 0
    skipped: Counter = Counter()
    total_charges = total_slippage = 0.0
    realized = 0.0
    mtm_peak = mtm_dd = 0.0
    current_day: Optional[str] = None
    trading_days: set[str] = set()
    trade_meta: dict = {}

    def opt_px(spot: float, ts_ms: int) -> float:
        pos = strat.position
        if pos is None:
            raise RuntimeError("no open position to price")
        return pricer.price(option_type=pos.option_type, strike=pos.strike, expiry=trade_meta["expiry"],
                            entry_spot=pos.entry_spot, entry_ts_ms=trade_meta["entry_ts"], spot=spot, ts_ms=ts_ms)

    def finalize(raw_px: float, reason: str, ts_ms: int, locked_tsl: bool = False,
                 exit_spot: Optional[float] = None) -> None:
        nonlocal total_charges, total_slippage, realized
        pos = strat.position
        if pos is None:
            return
        if locked_tsl and pos.locked_profit_rs is not None:
            raw_px = pos.entry_option_price + pos.locked_profit_rs / max(1, pos.qty)
        fill = max(0.05, raw_px - slippage_pts)
        charges = round_trip_charges(pos.entry_option_price, fill, pos.qty, rates)["total_rs"]
        dt = datetime.fromtimestamp(ts_ms / 1000, tz=IST)
        held = (ts_ms - trade_meta["entry_ts"]) / 60_000.0
        meta = dict(trade_meta)
        mfe, mae, touched = pos.mfe_spot_pts, pos.mae_spot_pts, pos.target_touched
        sign = 1.0 if pos.option_type == "CE" else -1.0
        entry_spot, sl_spot = pos.entry_spot, pos.sl_spot_level
        t = strat.close_position(fill, reason, dt, extra_cost_rs=charges)
        if t is None:
            return
        total_charges += charges
        total_slippage += 2 * slippage_pts * t.qty
        realized += t.pnl_rs
        trades.append({
            "date_ist": t.date_ist, "entry_time_ist": t.entry_time_ist, "exit_time_ist": t.exit_time_ist,
            "option_type": t.option_type, "qty": t.qty, "entry_price": t.entry_price, "exit_price": t.exit_price,
            "charges_rs": charges, "pnl_rs": round(t.pnl_rs, 2), "exit_reason": t.exit_reason,
            "held_min": round(held, 1), "dte": meta["dte"], "mfe_spot_pts": round(mfe, 2),
            "mae_spot_pts": round(mae, 2), "target_touched": touched, "signal_features": meta.get("features", {}),
            "entry_rule": meta.get("entry_rule", "cross"), "entry_spot": round(entry_spot, 2),
            "sl_spot": round(sl_spot, 2), "exit_spot": round(exit_spot, 2) if exit_spot is not None else None,
            "spot_pts": round(sign * (exit_spot - entry_spot), 2) if exit_spot is not None else None,
        })

    for candle in candles:
        close_ts = candle.timestamp_ms + bar_ms
        close_dt = datetime.fromtimestamp(close_ts / 1000, tz=IST)
        day = close_dt.strftime("%Y-%m-%d")
        trading_days.add(day)

        if current_day != day:
            if strat.position is not None:  # data gap: close at the last known bar
                last = strat.candles[-1]
                finalize(opt_px(last.close, last.timestamp_ms + bar_ms), "Session End Close (data gap)",
                         last.timestamp_ms + bar_ms, exit_spot=last.close)
            current_day = day
            strat.reset_daily_state()

        # Intrabar checks, pessimistic order: adverse extreme first, then favourable
        if strat.position is not None:
            pos = strat.position
            adverse = candle.low if pos.option_type == "CE" else candle.high
            favourable = candle.high if pos.option_type == "CE" else candle.low
            done = False
            # Touch stop / R-trail: filled at the level, or at the open when the bar gapped past it. The
            # trail level uses only earlier bars' best spot. Real fills will be worse than the level.
            sign = 1.0 if pos.option_type == "CE" else -1.0
            stop = strat.enforced_spot_stop()
            if stop is not None and sign * (adverse - stop[0]) <= 0:
                stop_spot = stop[0] if sign * (candle.open - stop[0]) > 0 else candle.open
                strat.on_spot_price(stop_spot)
                finalize(opt_px(stop_spot, close_ts), stop[1], close_ts, exit_spot=stop_spot)
                done = True
            for spot in () if done else (adverse, favourable):
                target_reason = strat.on_spot_price(spot)
                if target_reason and spot == favourable and pos.target_spot_level is not None:
                    finalize(opt_px(pos.target_spot_level, close_ts), target_reason, close_ts, exit_spot=pos.target_spot_level)
                    done = True
                    break
                tick_exit = strat.on_option_tick(opt_px(spot, close_ts))
                if tick_exit:
                    finalize(opt_px(spot, close_ts), tick_exit, close_ts,
                             locked_tsl="Profit-Jump TSL Triggered" in tick_exit, exit_spot=spot)
                    done = True
                    break
            if not done and strat.position is not None:
                strat.on_option_tick(opt_px(candle.close, close_ts))

        outcome = strat.on_candle_close(candle)
        exit_reason, decision = outcome["exit_reason"], outcome["entry_decision"]
        if exit_reason and strat.position is not None:
            finalize(opt_px(candle.close, close_ts), exit_reason, close_ts, exit_spot=candle.close)

        # Square-off at the close of the bar ending at/after 15:15 (live squares off at the 15:15 tick)
        if strat.position is not None and close_dt.strftime("%H:%M") >= config.square_off_ist:
            finalize(opt_px(candle.close, close_ts), f"Auto Square-Off ({config.square_off_ist} IST)", close_ts, exit_spot=candle.close)

        if decision.direction is not None or decision.entry_rule == "window":
            outcome_label: Optional[str] = "WINDOW" if decision.entry_rule == "window" else None
            if decision.action == "REJECTED":
                rejected_signals += 1
                outcome_label = "REJECTED"
            elif decision.action in ("BUY_CE", "BUY_PE"):
                if strat.position is not None:
                    outcome_label = "SKIPPED: position already open"
                else:
                    allowed, why = strat.can_enter_new_trade(close_dt)
                    if not allowed:
                        skipped[why.split("(")[0].strip()] += 1
                        outcome_label = f"SKIPPED: {why}"
                    else:
                        strike = strat.compute_strike(candle.close, decision.direction)
                        expiry = select_expiry(close_dt, config)
                        trade_meta = {"entry_ts": close_ts, "expiry": expiry, "entry_rule": decision.entry_rule,
                                      "dte": (expiry - close_dt.date()).days, "features": decision.features}
                        model_px = pricer.price(option_type=decision.direction, strike=strike, expiry=expiry,
                                                entry_spot=candle.close, entry_ts_ms=close_ts,
                                                spot=candle.close, ts_ms=close_ts)
                        entry_px = model_px + slippage_pts
                        lots = strat.compute_lots(entry_px, lot_size, strat.planned_sl_pts(decision.direction, candle, decision.sl_level))
                        if lots < 1:
                            skipped["Sizing gives 0 lots"] += 1
                            outcome_label = "SKIPPED: sizing gives 0 lots"
                        else:
                            strat.open_position(
                                option_type=decision.direction, symbol=f"NIFTY_{strike}{decision.direction}",
                                instrument_id=strike, strike=strike, qty=lots * lot_size, lots=lots,
                                entry_option_price=entry_px, signal_candle=candle,
                                quality_score=decision.quality_score, now_ist=close_dt,
                                sl_level=decision.sl_level,
                            )
                            outcome_label = f"TAKEN: trade {strat.trade_counter}"
            if on_decision is not None:
                rec = decision.to_dict()
                rec.update({"date_ist": day, "decided_at_ist": close_dt.strftime("%H:%M"),
                            "outcome": outcome_label, "features": decision.features, "bar": candle.to_dict()})
                on_decision(rec)

        unreal = strat.position.unrealized_pnl_rs if strat.position is not None else 0.0
        equity = realized + unreal
        mtm_peak = max(mtm_peak, equity)
        mtm_dd = max(mtm_dd, mtm_peak - equity)

    if strat.position is not None and candles:
        last = candles[-1]
        finalize(opt_px(last.close, last.timestamp_ms + bar_ms), "End of Dataset Close", last.timestamp_ms + bar_ms, exit_spot=last.close)

    summary = summarize(trades, "all")
    net = summary["net_pnl_rs"]
    summary.update({
        "pricing_model": pricer.mode,
        "candles_processed": len(candles),
        "trading_days": len(trading_days),
        "total_trades": len(trades),
        "rejected_low_quality": rejected_signals,
        "wins": sum(1 for t in trades if t["pnl_rs"] > 0),
        "losses": sum(1 for t in trades if t["pnl_rs"] <= 0),
        "gross_before_costs_rs": round(net + total_charges + total_slippage, 2),
        "total_slippage_rs": round(total_slippage, 2),
        "total_charges_rs": round(total_charges, 2),
        "expectancy_per_trade_rs": summary["expectancy_rs"],
        "max_drawdown_rs": round(mtm_dd, 2),
        "avg_hold_minutes": round(sum(t["held_min"] for t in trades) / len(trades), 1) if trades else 0.0,
        "skip_breakdown": dict(skipped),
        "exit_breakdown": dict(Counter(t["exit_reason"].split("(")[0].strip() for t in trades)),
        "trades_detail": trades,
    })
    return summary


def split_report(trades: list[dict], split_date: Optional[str], folds: int) -> list[dict]:
    reports = []
    if split_date:
        reports.append(summarize([t for t in trades if t["date_ist"] < split_date], f"in-sample (< {split_date})"))
        reports.append(summarize([t for t in trades if t["date_ist"] >= split_date], f"out-of-sample (>= {split_date})"))
    if folds and folds > 1 and trades:
        days = sorted({t["date_ist"] for t in trades})
        size = math.ceil(len(days) / folds)
        for i in range(folds):
            chunk = days[i * size:(i + 1) * size]
            if chunk:
                sel = [t for t in trades if chunk[0] <= t["date_ist"] <= chunk[-1]]
                reports.append(summarize(sel, f"fold {i + 1}: {chunk[0]}..{chunk[-1]}"))
    return reports


def main() -> None:
    p = argparse.ArgumentParser(description="Backtest the EMA 22/44 bot on historical 5-min NIFTY 50 data.")
    p.add_argument("--source", choices=("csv", "sahi"), default="csv")
    p.add_argument("--csv", help="5-min NIFTY 50 OHLC CSV (bar start timestamps, IST).")
    p.add_argument("--days", type=int, default=30, help="Days of history to fetch from Sahi.")
    p.add_argument("--pricing", choices=("bs", "legacy"), default="bs")
    p.add_argument("--iv", type=float, default=0.13, help="Constant implied vol for --pricing bs (0.13 = 13%%).")
    p.add_argument("--vix-csv", help="India VIX CSV (timestamp, close) used as IV instead of --iv.")
    p.add_argument("--slippage", type=float, default=1.0, help="Slippage in option points per side.")
    p.add_argument("--theta-pts-hr", type=float, default=2.5, help="Legacy model only.")
    p.add_argument("--split-date", help="YYYY-MM-DD: in-sample before, out-of-sample from this date.")
    p.add_argument("--folds", type=int, default=0, help="Chronological walk-forward periods to report.")
    p.add_argument("--trades-out", help="Write per-trade CSV here.")
    p.add_argument("--trades-jsonl-out", help="Write per-trade JSONL with signal features (for analyze_journal.py).")
    p.add_argument("--decisions-out", help="Write per-crossover JSONL here (shadow filter analysis).")
    p.add_argument("--bars-out", help="Write the loaded 5-min bars as JSONL (bars.jsonl format) for "
                                      "analyze_journal.py --bars, e.g. to compare follow-up rules on a year of data.")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="Override any BotConfig field, e.g. --set enable_extension_filter=true")
    args = p.parse_args()

    cfg = BotConfig(
        mode="PAPER",
        feed_source="SAHI" if args.source == "sahi" else "SIMULATOR",
        sahi_key_id=os.getenv("SAHI_KEY_ID", ""),
        sahi_secret=os.getenv("SAHI_SECRET", ""),
        sahi_totp_secret=os.getenv("SAHI_TOTP_SECRET", ""),
    )
    from app import _coerce_like  # same type coercion as the dashboard

    for item in args.set:
        key, _, value = item.partition("=")
        if not hasattr(cfg, key):
            raise SystemExit(f"Unknown config field: {key}")
        cfg = replace(cfg, **{key: _coerce_like(getattr(cfg, key), value)})
    errors = cfg.validate()
    if errors:
        raise SystemExit(" | ".join(errors))

    if args.source == "sahi":
        from sahi_client import SahiBrokerAdapter

        broker = SahiBrokerAdapter(cfg)
        broker.connect()
        if broker.nifty_instrument_id is None:
            raise SystemExit("NIFTY 50 instrument not found")
        candles = broker.fetch_historical_candles(broker.nifty_instrument_id, days=args.days)
    else:
        if not args.csv:
            raise SystemExit("Provide --csv path/to/nifty_5m.csv or use --source sahi")
        candles = load_candles_from_csv(args.csv)
    if args.bars_out:
        feed = "SAHI" if args.source == "sahi" else "CSV"
        with open(args.bars_out, "w", encoding="utf-8") as f:
            for c in candles:
                f.write(json.dumps({"ts_ms": c.timestamp_ms, "source": "history", "feed": feed, "open": c.open,
                                    "high": c.high, "low": c.low, "close": c.close, "volume": c.volume}) + "\n")

    pricer = OptionPricer(cfg, mode=args.pricing, iv=args.iv,
                          vix=load_vix_series(args.vix_csv) if args.vix_csv else None,
                          theta_pts_per_hr=args.theta_pts_hr)
    decisions: list[dict] = []
    summary = run_backtest(candles, cfg, slippage_pts=args.slippage, pricer=pricer,
                           on_decision=decisions.append if args.decisions_out else None)
    trades = summary.pop("trades_detail")

    print(f"\n=== EMA 22/44 backtest | pricing={args.pricing} iv={args.iv} slip={args.slippage} pt/side ===")
    print("NOTE: option premiums are modelled, not market prices.")
    for k, v in summary.items():
        print(f"  {k:26s}: {v}")
    for rep in split_report(trades, args.split_date, args.folds):
        print(f"\n--- {rep.pop('label')} ---")
        for k, v in rep.items():
            print(f"  {k:26s}: {v}")

    if args.trades_out:
        cols = [k for k in (trades[0].keys() if trades else []) if k != "signal_features"]
        with open(args.trades_out, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(trades)
    if args.trades_jsonl_out:
        with open(args.trades_jsonl_out, "w", encoding="utf-8") as f:
            for t in trades:
                f.write(json.dumps(t, default=str) + "\n")
    if args.decisions_out:
        with open(args.decisions_out, "w", encoding="utf-8") as f:
            for rec in decisions:
                f.write(json.dumps(rec, default=str) + "\n")


if __name__ == "__main__":
    main()
