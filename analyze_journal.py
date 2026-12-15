"""
A/B report for the shadow filters, from real PAPER/LIVE trades or a backtest.

    python3 analyze_journal.py                          # logs/trades.jsonl
    python3 analyze_journal.py --trades bt_trades.jsonl  # backtest --trades-jsonl-out file
    python3 analyze_journal.py --since 2026-12-01 --mode PAPER

For every filter it splits the trades that were actually taken into "kept" (filter would
allow) and "blocked" (filter would have skipped), and prints trade count, win rate, profit
factor, expectancy after costs and drawdown for each group. A filter is only worth testing
further when the blocked group is clearly worse AND it removes less than ~half the trades.
Also reports measured slippage versus LTP at entry and exit.

Nothing here is significant with a small sample: under ~100 trades per group, treat the
numbers as anecdotes.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import mean, median

from backtest import summarize


def load_trades(path: Path, since: str | None, mode: str | None) -> list[dict]:
    out = []
    if not path.exists():
        raise SystemExit(f"No trade journal at {path}")
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if since and rec.get("date_ist", "") < since:
            continue
        if mode and rec.get("mode") and rec["mode"] != mode:
            continue
        out.append(rec)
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


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--trades", default="logs/trades.jsonl")
    p.add_argument("--since")
    p.add_argument("--mode", choices=("PAPER", "LIVE"))
    args = p.parse_args()

    trades = load_trades(Path(args.trades), args.since, args.mode)
    print(f"Trades: {len(trades)}")
    print("ALL      ", fmt(summarize(trades)))
    if len(trades) < 100:
        print(f"WARNING: {len(trades)} trades is too few to conclude anything about any filter.")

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


if __name__ == "__main__":
    main()
