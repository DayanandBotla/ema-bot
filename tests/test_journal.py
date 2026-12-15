import csv
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from app import BotRuntime
from config import BotConfig
from strategy import EMASniperStrategy, IST
from tests.test_strategy import make_candle


class TestJournal(unittest.TestCase):
    def test_trades_and_decisions_append_across_runtimes(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as jdir:
            with patch.dict(os.environ, {"EMA_BOT_JOURNAL_DIR": jdir}):
                for day in (11, 12):
                    rt = BotRuntime(state_path=Path(tmp) / "s.json")
                    rt.config = BotConfig(mode="PAPER", feed_source="SIMULATOR")
                    rt.strategy = EMASniperStrategy(rt.config)
                    now = datetime(2026, 12, day, 10, 30, tzinfo=IST)
                    rt._execute_entry("CE", make_candle(1, 25900, 25930, 25895, 25925), 100, now)
                    rt.strategy.position.current_option_price = 180.0
                    rt._execute_exit("Opposite 22/44 Crossover Reversal", now)

                lines = (Path(jdir) / "trades.jsonl").read_text().strip().splitlines()
                self.assertEqual(len(lines), 2)
                rec = json.loads(lines[0])
                self.assertEqual(rec["date_ist"], "2026-12-11")
                self.assertIn("charges", rec["context"])
                self.assertEqual(rec["context"]["entry_fill_source"], "SIM_LTP+slippage")
                with open(Path(jdir) / "trades.csv", newline="") as f:
                    rows = list(csv.DictReader(f))
                self.assertEqual(len(rows), 2)
                self.assertTrue(rows[1]["charges_rs"])

    def test_skipped_signal_is_journaled_with_reason(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as jdir:
            with patch.dict(os.environ, {"EMA_BOT_JOURNAL_DIR": jdir}):
                rt = BotRuntime(state_path=Path(tmp) / "s.json")
                rt.config = BotConfig(mode="PAPER", feed_source="SIMULATOR")
                rt.strategy = EMASniperStrategy(rt.config)
                from strategy import SignalDecision
                c = make_candle(1, 25900, 25930, 25895, 25925)
                d = SignalDecision(action="BUY_CE", direction="CE", quality_score=100, ema22=1.0, ema44=1.0, candle=c)
                rt.strategy.halted_reason = "Max daily loss"
                rt.strategy.on_candle_close = lambda candle: {"exit_reason": None, "entry_decision": d}
                rt._process_closed_candle(c, datetime(2026, 12, 11, 10, 30, tzinfo=IST))
                rec = json.loads((Path(jdir) / "decisions.jsonl").read_text().strip().splitlines()[-1])
                self.assertTrue(rec["outcome"].startswith("SKIPPED: Max daily loss"))
                self.assertEqual(rec["direction"], "CE")


if __name__ == "__main__":
    unittest.main()


class TestAnalyzer(unittest.TestCase):
    def test_shadow_split_reads_live_and_backtest_records(self):
        import io
        import sys
        import analyze_journal as aj
        live = {"date_ist": "2026-12-11", "pnl_rs": -100.0, "mode": "PAPER",
                "context": {"entry_slippage_vs_ltp": 0.2,
                            "decision_features": {"shadow_filters": {"late_entry": {"would_block": True}}}}}
        bt = {"date_ist": "2026-12-12", "pnl_rs": 300.0,
              "signal_features": {"shadow_filters": {"late_entry": {"would_block": False}}}}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "t.jsonl"
            path.write_text(json.dumps(live) + "\n" + json.dumps(bt) + "\n")
            trades = aj.load_trades(path, None, None)
            self.assertEqual(len(trades), 2)
            self.assertTrue(aj.shadow_of(trades[0])["late_entry"]["would_block"])
            out = io.StringIO()
            with patch.object(sys, "argv", ["x", "--trades", str(path)]), patch("sys.stdout", out):
                aj.main()
            self.assertIn("late_entry  (would remove 1 = 50% of trades)", out.getvalue())
            self.assertIn("too few", out.getvalue())
