"""
Historical Backtester for Sahi EMA 22/44 Intraday Sniper Bot.

Default mode follows "Let Chart Move Run" (Profit-Jump TSL Off, EMA 22 Trail Off):
  - Enters on quality-scored 5-min EMA 22/44 crossovers
  - Exits on 5-min close SL beyond signal candle, opposite 22/44 crossover,
    daily max-loss breach, or 15:15 IST square-off
  - Models realistic NIFTY option slippage, NSE/STT/GST charges, and intraday theta decay

Run on real Sahi historical 5-min candles:
    python3 backtest.py --source sahi --days 30 --lots 1 --max-loss 5000

Or run on any 5-min NIFTY50 CSV (columns: timestamp/datetime, open, high, low, close):
    python3 backtest.py --csv nifty_5m.csv --lots 1 --max-loss 5000
"""
from __future__ import annotations

import argparse
import csv
import math
import os
from collections import Counter
from datetime import datetime
from typing import Optional

from dotenv import load_dotenv

from config import BotConfig
from sahi_client import SahiBrokerAdapter
from strategy import Candle, EMASniperStrategy, IST

load_dotenv()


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
            by_ts[ts_ms] = Candle(
                timestamp_ms=ts_ms,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=vol if math.isfinite(vol) else 0.0,
            )
    return [by_ts[ts] for ts in sorted(by_ts)]


def estimate_atm_option_price(
    entry_spot: float,
    spot: float,
    option_type: str,
    base_premium: float = 160.0,
    held_minutes: float = 0.0,
    theta_pts_per_hr: float = 2.5,
) -> float:
    """
    Approximates ATM NIFTY option premium from spot moves (delta ~0.50 + slight gamma)
    minus intraday theta decay when historical option-tick data is not supplied.
    """
    delta = 0.50 if option_type == "CE" else -0.50
    move = (spot - entry_spot) * delta
    gamma = 0.0005 * ((spot - entry_spot) ** 2)
    theta_decay = max(0.0, held_minutes / 60.0) * max(0.0, theta_pts_per_hr)
    return max(1.0, round(base_premium + move + gamma - theta_decay, 2))


def compute_round_trip_charges(
    entry_px: float,
    exit_px: float,
    qty: int,
    brokerage_rs: float = 40.0,
    statutory_tax_rate: float = 0.0012,
) -> float:
    """
    Realistic NSE NFO round-trip transaction costs:
    ₹20/order brokerage (₹40 round-trip) + ~0.12% on buy+sell premium turnover
    (covers sell-side STT, NSE transaction charges, SEBI fee, stamp duty, and GST).
    """
    turnover = (entry_px + exit_px) * qty
    return round(brokerage_rs + turnover * statutory_tax_rate, 2)


def run_backtest(
    candles: list[Candle],
    config: BotConfig,
    slippage_pts: float = 1.0,
    brokerage_per_trade_rs: float = 40.0,
    statutory_tax_rate: float = 0.0012,
    theta_pts_per_hr: float = 2.5,
    base_premium: float = 160.0,
) -> dict:
    strat = EMASniperStrategy(config)
    lot_size = config.default_lot_size

    current_day: Optional[str] = None
    trading_days: set[str] = set()
    all_trades = []
    hold_minutes_list: list[float] = []
    entry_ts_ms: Optional[int] = None
    rejected_signals = 0
    skipped_signals: Counter = Counter()
    total_charges_rs = 0.0
    total_slippage_rs = 0.0
    peak_equity = 0.0
    max_drawdown = 0.0
    cum_pnl = 0.0

    def finalize_exit(raw_opt_px: float, reason: str, dt_ist: datetime, bar_ts_ms: int) -> None:
        nonlocal entry_ts_ms, total_charges_rs, total_slippage_rs, cum_pnl
        pos = strat.position
        if pos is None:
            return
        if "Profit-Jump TSL Triggered" in reason and pos.locked_profit_rs is not None:
            fill_px = max(1.0, pos.entry_option_price + (pos.locked_profit_rs / pos.qty) - slippage_pts)
        else:
            fill_px = max(1.0, raw_opt_px - slippage_pts)

        held_min = max(0.0, (bar_ts_ms - entry_ts_ms) / 60_000.0) if entry_ts_ms is not None else 0.0
        charges = compute_round_trip_charges(
            pos.entry_option_price, fill_px, pos.qty, brokerage_per_trade_rs, statutory_tax_rate
        )
        t = strat.close_position(fill_px, reason, dt_ist, extra_cost_rs=charges)
        if t:
            all_trades.append(t)
            hold_minutes_list.append(held_min)
            total_charges_rs += charges
            total_slippage_rs += 2.0 * slippage_pts * pos.qty
            cum_pnl += t.pnl_rs
        entry_ts_ms = None

    for candle in candles:
        dt_ist = datetime.fromtimestamp(candle.timestamp_ms / 1000.0, tz=IST)
        day_str = dt_ist.strftime("%Y-%m-%d")
        trading_days.add(day_str)

        # Reset daily P&L and halt flag at start of each trading session
        if current_day != day_str:
            if strat.position is not None:
                prev_candle = strat.candles[-1] if strat.candles else candle
                prev_dt = datetime.fromtimestamp(prev_candle.timestamp_ms / 1000.0, tz=IST)
                held_min = max(0.0, (prev_candle.timestamp_ms - (entry_ts_ms or prev_candle.timestamp_ms)) / 60_000.0)
                exit_px = estimate_atm_option_price(
                    strat.position.entry_spot,
                    prev_candle.close,
                    strat.position.option_type,
                    base_premium=base_premium,
                    held_minutes=held_min,
                    theta_pts_per_hr=theta_pts_per_hr,
                )
                finalize_exit(exit_px, "Session End Close", prev_dt, prev_candle.timestamp_ms)
            current_day = day_str
            strat.reset_daily_state()

        # Simulate intra-bar adverse/favorable option price for Max Loss & optional Profit-Jump TSL
        if strat.position is not None:
            pos = strat.position
            held_min = max(0.0, (candle.timestamp_ms - (entry_ts_ms or candle.timestamp_ms)) / 60_000.0)
            favorable_spot = candle.high if pos.option_type == "CE" else candle.low
            adverse_spot = candle.low if pos.option_type == "CE" else candle.high
            check_spots = (
                (adverse_spot, favorable_spot, candle.close)
                if config.enable_profit_jump_tsl
                else (adverse_spot, candle.close)
            )
            for test_spot in check_spots:
                opt_px = estimate_atm_option_price(
                    pos.entry_spot,
                    test_spot,
                    pos.option_type,
                    base_premium=base_premium,
                    held_minutes=held_min,
                    theta_pts_per_hr=theta_pts_per_hr,
                )
                tick_exit = strat.on_option_tick(opt_px)
                if tick_exit:
                    finalize_exit(opt_px, tick_exit, dt_ist, candle.timestamp_ms)
                    break

        # Mandatory 15:15 IST square-off
        if strat.position is not None and dt_ist.strftime("%H:%M") >= config.square_off_ist:
            held_min = max(0.0, (candle.timestamp_ms - (entry_ts_ms or candle.timestamp_ms)) / 60_000.0)
            opt_px = estimate_atm_option_price(
                strat.position.entry_spot,
                candle.close,
                strat.position.option_type,
                base_premium=base_premium,
                held_minutes=held_min,
                theta_pts_per_hr=theta_pts_per_hr,
            )
            finalize_exit(opt_px, f"Auto Square-Off ({config.square_off_ist} IST)", dt_ist, candle.timestamp_ms)
            strat.on_candle_close(candle)
            peak_equity = max(peak_equity, cum_pnl)
            max_drawdown = max(max_drawdown, peak_equity - cum_pnl)
            continue

        # Standard 5-min candle close evaluation
        outcome = strat.on_candle_close(candle)
        exit_reason = outcome["exit_reason"]
        decision = outcome["entry_decision"]

        if exit_reason and strat.position is not None:
            held_min = max(0.0, (candle.timestamp_ms - (entry_ts_ms or candle.timestamp_ms)) / 60_000.0)
            opt_px = estimate_atm_option_price(
                strat.position.entry_spot,
                candle.close,
                strat.position.option_type,
                base_premium=base_premium,
                held_minutes=held_min,
                theta_pts_per_hr=theta_pts_per_hr,
            )
            finalize_exit(opt_px, exit_reason, dt_ist, candle.timestamp_ms)

        if decision.action == "REJECTED":
            rejected_signals += 1
        elif decision.action in ("BUY_CE", "BUY_PE") and strat.position is None:
            allowed, skip_why = strat.can_enter_new_trade(dt_ist)
            if not allowed:
                skipped_signals[skip_why.split("(")[0].strip()] += 1
            elif decision.direction:
                atm = strat.compute_atm_strike(candle.close)
                entry_px = base_premium + slippage_pts
                lots = strat.compute_lots(entry_px, lot_size, strat.planned_sl_pts(decision.direction, candle))
                if lots < 1:
                    skipped_signals["Sizing gives 0 lots"] += 1
                qty = lots * lot_size
                if lots >= 1:
                    strat.open_position(
                        option_type=decision.direction,
                        symbol=f"NIFTY_{atm}{decision.direction}",
                        instrument_id=atm,
                        strike=atm,
                        qty=qty,
                        lots=lots,
                        entry_option_price=entry_px,
                        signal_candle=candle,
                        quality_score=decision.quality_score,
                        now_ist=dt_ist,
                    )
                    entry_ts_ms = candle.timestamp_ms

        peak_equity = max(peak_equity, cum_pnl)
        max_drawdown = max(max_drawdown, peak_equity - cum_pnl)

    # Close any open trade at the end of the dataset so no position is silently dropped
    if strat.position is not None and candles:
        last_candle = candles[-1]
        last_dt = datetime.fromtimestamp(last_candle.timestamp_ms / 1000.0, tz=IST)
        held_min = max(0.0, (last_candle.timestamp_ms - (entry_ts_ms or last_candle.timestamp_ms)) / 60_000.0)
        opt_px = estimate_atm_option_price(
            strat.position.entry_spot,
            last_candle.close,
            strat.position.option_type,
            base_premium=base_premium,
            held_minutes=held_min,
            theta_pts_per_hr=theta_pts_per_hr,
        )
        finalize_exit(opt_px, "End of Dataset Close", last_dt, last_candle.timestamp_ms)
        peak_equity = max(peak_equity, cum_pnl)
        max_drawdown = max(max_drawdown, peak_equity - cum_pnl)

    total_trades = len(all_trades)
    wins = [t for t in all_trades if t.pnl_rs > 0]
    losses = [t for t in all_trades if t.pnl_rs <= 0]
    net_pnl = sum(t.pnl_rs for t in all_trades)
    gross_before_costs = net_pnl + total_charges_rs + total_slippage_rs
    gross_profit = sum(t.pnl_rs for t in wins)
    gross_loss = abs(sum(t.pnl_rs for t in losses))
    win_rate = (len(wins) / total_trades * 100.0) if total_trades else 0.0
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else float("inf") if gross_profit > 0 else 0.0
    exit_counts = Counter(t.exit_reason.split("(")[0].strip() for t in all_trades)

    streak = max_losing_streak = 0
    for t in all_trades:
        if t.pnl_rs <= 0:
            streak += 1
            max_losing_streak = max(max_losing_streak, streak)
        else:
            streak = 0

    return {
        "candles_processed": len(candles),
        "trading_days": len(trading_days),
        "total_trades": total_trades,
        "rejected_low_quality": rejected_signals,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(win_rate, 2),
        "gross_before_costs_rs": round(gross_before_costs, 2),
        "total_slippage_rs": round(total_slippage_rs, 2),
        "total_charges_rs": round(total_charges_rs, 2),
        "net_pnl_rs": round(net_pnl, 2),
        "expectancy_per_trade_rs": round(net_pnl / total_trades, 2) if total_trades else 0.0,
        "avg_win_rs": round(gross_profit / len(wins), 2) if wins else 0.0,
        "avg_loss_rs": round(-gross_loss / len(losses), 2) if losses else 0.0,
        "profit_factor": round(profit_factor, 2) if profit_factor != float("inf") else "INF",
        "max_drawdown_rs": round(max_drawdown, 2),
        "max_losing_streak": max_losing_streak,
        "avg_hold_minutes": round(sum(hold_minutes_list) / len(hold_minutes_list), 1) if hold_minutes_list else 0.0,
        "skip_breakdown": dict(skipped_signals),
        "exit_breakdown": dict(exit_counts),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Backtest Sahi EMA 22/44 Sniper Bot on historical 5m NIFTY50 data.")
    parser.add_argument("--source", choices=("csv", "sahi"), default="csv")
    parser.add_argument("--csv", help="Path to 5-min NIFTY50 OHLC CSV file.")
    parser.add_argument("--days", type=int, default=30, help="Days of history to fetch from Sahi API.")
    parser.add_argument("--lots", type=int, default=1)
    parser.add_argument("--max-loss", type=float, default=5000.0)
    parser.add_argument("--min-quality", type=int, default=100)
    parser.add_argument("--no-ema44-slope", action="store_true", help="Disable EMA 44 trend slope filter.")
    parser.add_argument("--no-atr-filter", action="store_true", help="Disable Anti-FOMO candle/ATR cap filter.")
    parser.add_argument("--max-atr-mult", type=float, default=1.60, help="Max candle range / ATR(14) multiple.")
    parser.add_argument("--no-adx-filter", action="store_true", help="Disable ADX(14) trend regime filter.")
    parser.add_argument("--min-adx", type=float, default=18.0, help="Minimum ADX(14) required to trade.")
    parser.add_argument("--skip-midday", action="store_true", help="Enable midday 13:00-13:59 chop skip.")
    parser.add_argument("--cooldown", type=int, default=6, help="Bars cooldown after a losing trade (0=off).")
    parser.add_argument("--max-losses-day", type=int, default=2, help="Max losing trades per day (0=unlimited).")
    parser.add_argument("--ema22-trail", action="store_true", help="Enable optional 5m EMA 22 close trail exit.")
    parser.add_argument("--profit-jump-tsl", action="store_true", help="Enable optional Profit-Jump TSL.")
    parser.add_argument("--jump-step", type=float, default=1000.0)
    parser.add_argument("--lock-gap", type=float, default=500.0)
    parser.add_argument("--theta-pts-hr", type=float, default=2.5, help="Estimated ATM option theta decay (pts/hour).")
    parser.add_argument("--slippage", type=float, default=1.0, help="Slippage in option pts per side.")
    args = parser.parse_args()

    cfg = BotConfig(
        mode="PAPER",
        feed_source="SAHI" if args.source == "sahi" else "SIMULATOR",
        sahi_key_id=os.getenv("SAHI_KEY_ID", ""),
        sahi_secret=os.getenv("SAHI_SECRET", ""),
        sahi_totp_secret=os.getenv("SAHI_TOTP_SECRET", ""),
        lots=args.lots,
        max_daily_loss_rs=args.max_loss,
        enable_ema22_trail=args.ema22_trail,
        enable_profit_jump_tsl=args.profit_jump_tsl,
        profit_jump_step_rs=args.jump_step,
        profit_lock_gap_rs=args.lock_gap,
        min_quality_score=args.min_quality,
        require_ema44_slope=not args.no_ema44_slope,
        enable_max_candle_atr_filter=not args.no_atr_filter,
        max_candle_atr_mult=args.max_atr_mult,
        enable_adx_filter=not args.no_adx_filter,
        min_adx=args.min_adx,
        enable_midday_skip=args.skip_midday,
        cooldown_bars_after_loss=args.cooldown,
        max_losses_per_day=args.max_losses_day,
    )

    if args.source == "sahi":
        broker = SahiBrokerAdapter(cfg)
        broker.connect()
        assert broker.nifty_instrument_id is not None
        candles = broker.fetch_historical_candles(broker.nifty_instrument_id, days=args.days)
    else:
        if not args.csv:
            raise SystemExit("Provide --csv path/to/nifty_5m.csv or use --source sahi")
        candles = load_candles_from_csv(args.csv)

    summary = run_backtest(
        candles,
        cfg,
        slippage_pts=args.slippage,
        theta_pts_per_hr=args.theta_pts_hr,
    )
    mode_label = (
        f"EMA22Trail={'ON' if cfg.enable_ema22_trail else 'OFF'} | "
        f"TSL={'ON' if cfg.enable_profit_jump_tsl else 'OFF'} | "
        f"Theta={args.theta_pts_hr} pts/hr | Slip={args.slippage} pt/side"
    )
    print(f"\n=== Sahi EMA 22/44 Sniper Backtest ({mode_label}) ===")
    for k, v in summary.items():
        print(f"  {k:24s}: {v}")


if __name__ == "__main__":
    main()
