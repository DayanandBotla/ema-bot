"""
A/B reports for the shadow filters and the follow-up entry rules, from real PAPER/LIVE data
or a backtest.

    python3 analyze_journal.py                          # logs/trades.jsonl, decisions.jsonl, bars.jsonl
    python3 analyze_journal.py --trades bt_trades.jsonl  # backtest --trades-jsonl-out file
    python3 analyze_journal.py --since 2026-12-01 --mode PAPER
    python3 analyze_journal.py --set min_adx=18 --set min_quality_score=100   # match the live config
    python3 analyze_journal.py --split 2027-01-15        # in-sample before, out-of-sample from this date

Only records from the SAHI feed are used by default (--feed ALL to include simulator records):
the journals on the VPS also contain simulator-feed trades, which say nothing about the market.

1. Shadow filters on taken trades: for every filter, the taken trades are split into "kept"
   (filter would allow) and "blocked" (filter would have skipped), with trade count, win rate,
   profit factor, expectancy after costs and drawdown for each group. A filter is only worth
   testing further when the blocked group is clearly worse AND it removes less than ~half the
   trades. Also reports measured slippage versus LTP at entry and exit.

2. Follow-up rules from decisions.jsonl: how often each rule (confirm, pullback, breakout)
   would have entered after a crossover, on which window bar, and how often an enabled filter
   would have blocked it. This counts opportunities; it says nothing about their outcome.

3. Replay from bars.jsonl: the recorded SAHI bars are run through the live strategy code with
   each follow-up rule switched on in turn (and with the no-chase cap), and the trades are
   scored in NIFTY spot points (exit spot - entry spot, signed). Spot points ignore option
   theta, IV, spreads and charges, so a rule that wins a few points more but enters later can
   still lose money on the option. Treat them as a ranking of entry timing, not as P&L.

Nothing here is significant with a small sample: under ~100 trades per group, treat the
numbers as anecdotes.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from statistics import mean, median
from typing import Any, Optional

from backtest import run_backtest, summarize
from config import BotConfig
from strategy import FOLLOWUP_RULES, IST, Candle

FOLLOWUP_FLAGS = {
    "confirm": "enable_confirm_window_entry",
    "pullback": "enable_pullback_entry",
    "breakout": "enable_breakout_entry",
}


def _keep(rec: dict, since: Optional[str], mode: Optional[str], feed: Optional[str]) -> bool:
    if since and rec.get("date_ist", "") < since:
        return False
    if mode and rec.get("mode") and rec["mode"] != mode:
        return False
    if feed and rec.get("feed") and rec["feed"] != feed:
        return False
    return True


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_trades(path: Path, since: str | None, mode: str | None, feed: str | None = None) -> list[dict]:
    if not path.exists():
        raise SystemExit(f"No trade journal at {path}")
    out = [r for r in _read_jsonl(path) if _keep(r, since, mode, feed)]
    out.sort(key=lambda r: (r.get("date_ist", ""), r.get("entry_time_ist", "")))
    return out


def shadow_of(rec: dict) -> dict:
    ctx = rec.get("context") or {}
    feats = (ctx.get("decision_features") or rec.get("signal_features") or {})
    return feats.get("shadow_filters") or {}


def fmt(rep: dict) -> str:
    return (f"n={rep['trades']:4d}  WR={rep['win_rate_pct']:6.2f}%  PF={rep['profit_factor']!s:>5}  "
            f"exp=₹{rep['expectancy_rs']:9.2f}  net=₹{rep['net_pnl_rs']:11.2f}  "
            f"DD=₹{rep['closed_trade_max_dd_rs']:10.2f}  streak={rep['max_losing_streak']}")


def fmt_pts(rep: dict) -> str:
    return (f"n={rep['trades']:4d}  WR={rep['win_rate_pct']:6.2f}%  PF={rep['profit_factor']!s:>5}  "
            f"avgW={rep['avg_win_rs']:7.1f}  avgL={rep['avg_loss_rs']:7.1f}  exp={rep['expectancy_rs']:7.2f}  "
            f"net={rep['net_pnl_rs']:8.1f}  DD={rep['closed_trade_max_dd_rs']:7.1f}  streak={rep['max_losing_streak']}  (pts)")


# ---------------------------------------------------------------- 1. shadow filters on trades

def report_shadow_exits(trades: list[dict]) -> None:
    """What each optional exit would have made on the same trades (P&L at the last option price when it fired)."""
    logged = [t for t in trades if "shadow_exits" in (t.get("context") or {})]
    if not logged:
        return
    print(f"\nOptional exits on {len(logged)} trades: actual net {sum(t['pnl_rs'] for t in logged):,.0f}")
    for name in ("sl_touch", "r_trail"):
        fired = [t for t in logged if name in t["context"]["shadow_exits"]]
        net = sum(t["context"]["shadow_exits"][name]["pnl_rs"] if t in fired else t["pnl_rs"] for t in logged)
        print(f"  {name:9s} fired on {len(fired)}, net would be {net:,.0f}")


def report_trades(trades: list[dict]) -> None:
    print(f"Trades: {len(trades)}")
    print("ALL      ", fmt(summarize(trades)))
    if len(trades) < 100:
        print(f"WARNING: {len(trades)} trades is too few to conclude anything about any filter.")

    rules = Counter(((t.get("context") or {}).get("entry_rule") or t.get("entry_rule") or "cross") for t in trades)
    if set(rules) - {"cross"}:
        print("\nBy entry rule")
        for rule in sorted(rules):
            sub = [t for t in trades
                   if ((t.get("context") or {}).get("entry_rule") or t.get("entry_rule") or "cross") == rule]
            print(f"  {rule:9s}", fmt(summarize(sub)))

    names = sorted({n for t in trades for n in shadow_of(t)})
    print("\nFilter (on taken trades)        kept vs would-have-blocked")
    for name in names:
        blocked = [t for t in trades if shadow_of(t).get(name, {}).get("would_block")]
        kept = [t for t in trades if name in shadow_of(t) and not shadow_of(t)[name].get("would_block")]
        share = len(blocked) / len(trades) * 100 if trades else 0.0
        print(f"\n{name}  (would remove {len(blocked)} = {share:.0f}% of trades)")
        print("  kept    ", fmt(summarize(kept)))
        print("  blocked ", fmt(summarize(blocked)))
        if share > 50:
            print("  REJECT: removes more than half the trades.")

    report_shadow_exits(trades)

    ent = [t["context"]["entry_slippage_vs_ltp"] for t in trades
           if (t.get("context") or {}).get("entry_slippage_vs_ltp") is not None]
    ext = [t["context"]["exit_slippage_vs_ltp"] for t in trades
           if (t.get("context") or {}).get("exit_slippage_vs_ltp") is not None]
    if ent or ext:
        print("\nMeasured slippage vs LTP (option points, positive = cost)")
        if ent:
            print(f"  entry: mean {mean(ent):.2f}  median {median(ent):.2f}  n={len(ent)}")
        if ext:
            print(f"  exit:  mean {mean(ext):.2f}  median {median(ext):.2f}  n={len(ext)}")


# ---------------------------------------------------------------- 2. follow-up opportunities

def followup_windows(decisions: list[dict]) -> dict[Any, dict]:
    """Groups window-bar records by their cross: {cross key: {direction, cross_action, bars: [...]}}."""
    windows: dict[Any, dict] = {}
    for rec in decisions:
        fu = (rec.get("features") or {}).get("followup")
        if not fu or not fu.get("window"):
            continue
        w = fu["window"]
        key = (rec.get("date_ist"), w.get("cross_ts_ms"))
        entry = windows.setdefault(key, {"direction": w.get("direction"), "cross_action": w.get("cross_action"),
                                         "cross_bar_close_ist": w.get("cross_bar_close_ist"), "bars": []})
        entry["bars"].append({"bar": fu.get("bar"), "status": fu.get("status"), "rules": fu.get("rules") or {},
                              "in_entry_window": fu.get("in_entry_window", True), "outcome": rec.get("outcome"),
                              "entry_rule": rec.get("entry_rule")})
    return windows


def report_followups(decisions: list[dict]) -> None:
    crosses = [r for r in decisions if r.get("entry_rule", "cross") == "cross" and r.get("direction")]
    print(f"\nCrossovers: {len(crosses)}  "
          + "  ".join(f"{k}={v}" for k, v in sorted(Counter((r.get('outcome') or '?').split(':')[0]
                                                             for r in crosses).items())))
    windows = followup_windows(decisions)
    print(f"Follow-up windows with logged bars: {len(windows)}")
    if not windows:
        return
    print("\nRule       would enter in  first bar (median)  only blocked  outside 09:20-14:45  taken")
    for rule in FOLLOWUP_RULES:
        entered, first_bars, blocked_only, outside, taken = 0, [], 0, 0, 0
        for w in windows.values():
            hit = next((b for b in w["bars"] if (b["rules"].get(rule) or {}).get("would_enter")
                        and b["in_entry_window"]), None)
            if hit is not None:
                entered += 1
                first_bars.append(hit["bar"])
            elif any((b["rules"].get(rule) or {}).get("would_enter") for b in w["bars"]):
                outside += 1
            elif any((b["rules"].get(rule) or {}).get("triggered") for b in w["bars"]):
                blocked_only += 1
            taken += any(str(b["outcome"] or "").startswith("TAKEN") and b["entry_rule"] == rule for b in w["bars"])
        share = entered / len(windows) * 100
        fb = f"{median(first_bars):.0f}" if first_bars else "-"
        print(f"{rule:9s}  {entered:4d} ({share:3.0f}%)    {fb:>10s}          {blocked_only:6d}       {outside:6d}         {taken:4d}")
    print("Counts opportunities only; use the replay below (needs bars.jsonl) for outcomes.")


# ---------------------------------------------------------------- 3. replay of recorded bars

def load_bars(path: Path, feed: Optional[str]) -> list[Candle]:
    """Dedupes by bar time; a live bar replaces a history bar of the same time (it is what the bot used)."""
    by_ts: dict[int, dict] = {}
    for rec in _read_jsonl(path):
        if feed and rec.get("feed") and rec["feed"] != feed:
            continue
        ts = int(rec["ts_ms"])
        if ts in by_ts and by_ts[ts].get("source") == "live" and rec.get("source") != "live":
            continue
        by_ts[ts] = rec
    return [Candle(ts, r["open"], r["high"], r["low"], r["close"], r.get("volume", 0.0)) for ts, r in sorted(by_ts.items())]


def coerce(default: Any, raw: str) -> Any:
    if isinstance(default, bool):
        if raw.lower() not in ("true", "false", "1", "0", "on", "off"):
            raise SystemExit(f"expected true/false, got {raw!r}")
        return raw.lower() in ("true", "1", "on")
    if isinstance(default, int):
        return int(raw)
    if isinstance(default, float):
        return float(raw)
    return raw


def config_from_overrides(overrides: list[str]) -> BotConfig:
    cfg = BotConfig()
    for item in overrides:
        key, _, raw = item.partition("=")
        if not hasattr(cfg, key):
            raise SystemExit(f"unknown config key {key!r}")
        cfg = dataclasses.replace(cfg, **{key: coerce(getattr(cfg, key), raw)})
    errors = cfg.validate()
    if errors:
        raise SystemExit("invalid config: " + " | ".join(errors))
    return cfg


def replay_variants(candles: list[Candle], base: BotConfig) -> list[tuple[str, list[dict]]]:
    off = {flag: False for flag in FOLLOWUP_FLAGS.values()}
    variants: list[tuple[str, dict]] = [("cross only", off)]
    for rule in FOLLOWUP_RULES:
        variants.append((f"+{rule}", {**off, FOLLOWUP_FLAGS[rule]: True}))
    variants.append(("+all three", {flag: True for flag in FOLLOWUP_FLAGS.values()}))
    out = []
    for label, flags in variants:
        for chase in (False, True):
            cfg = dataclasses.replace(base, **flags, enable_no_chase_cap=chase)
            res = run_backtest(candles, cfg)
            pts = [dict(t, pnl_rs=t["spot_pts"]) for t in res["trades_detail"] if t.get("spot_pts") is not None]
            out.append((label + (" +no-chase" if chase else ""), pts))
    return out


def report_replay(candles: list[Candle], base: BotConfig, since: Optional[str], split: Optional[str]) -> None:
    days = sorted({_day(c) for c in candles})
    print(f"\nReplay of {len(candles)} recorded bars over {len(days)} days "
          f"({days[0] if days else '-'} to {days[-1] if days else '-'}), NIFTY spot points")
    for label, trades in replay_variants(candles, base):
        if since:
            trades = [t for t in trades if t["date_ist"] >= since]
        print(f"  {label:24s}", fmt_pts(summarize(trades)))
        if split:
            ins = [t for t in trades if t["date_ist"] < split]
            oos = [t for t in trades if t["date_ist"] >= split]
            print(f"  {'   in-sample':24s}", fmt_pts(summarize(ins)))
            print(f"  {'   out-of-sample':24s}", fmt_pts(summarize(oos)))
        rules = Counter(t.get("entry_rule", "cross") for t in trades)
        if set(rules) - {"cross"}:
            print(f"  {'':24s} entries by rule: " + ", ".join(f"{k}={v}" for k, v in sorted(rules.items())))
    print("Spot points ignore theta, IV, spreads and charges. The daily rupee loss cap in the replay uses modelled\n"
          "option prices, so it can halt a day differently from live. Under ~100 trades per variant this is anecdote.")


def _day(c: Candle) -> str:
    return datetime.fromtimestamp(c.timestamp_ms / 1000, tz=IST).strftime("%Y-%m-%d")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--trades", default="logs/trades.jsonl")
    p.add_argument("--decisions", default="logs/decisions.jsonl")
    p.add_argument("--bars", default="logs/bars.jsonl")
    p.add_argument("--since")
    p.add_argument("--mode", choices=("PAPER", "LIVE"))
    p.add_argument("--feed", default="SAHI", help="SAHI (default), SIMULATOR or ALL")
    p.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE",
                   help="config override for the replay (repeatable); defaults are BotConfig()'s")
    p.add_argument("--split", metavar="YYYY-MM-DD", help="report replay trades before / from this date separately")
    args = p.parse_args()
    feed = None if args.feed.upper() == "ALL" else args.feed.upper()

    trades_path = Path(args.trades)
    if trades_path.exists():
        report_trades(load_trades(trades_path, args.since, args.mode, feed))
    else:
        print(f"No trade journal at {trades_path}")

    dec_path = Path(args.decisions)
    if dec_path.exists():
        report_followups([r for r in _read_jsonl(dec_path) if _keep(r, args.since, args.mode, feed)])

    bars_path = Path(args.bars)
    if bars_path.exists():
        candles = load_bars(bars_path, feed)
        if len(candles) > 60:
            report_replay(candles, config_from_overrides(args.overrides), args.since, args.split)
        else:
            print(f"\n{bars_path}: only {len(candles)} bars, too few to replay.")


if __name__ == "__main__":
    main()
