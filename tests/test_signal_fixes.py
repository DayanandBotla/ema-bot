import unittest

from config import BotConfig
from strategy import Candle, EMASniperStrategy


def _strat(require_true_cross: bool) -> EMASniperStrategy:
    s = EMASniperStrategy(BotConfig(require_true_cross=require_true_cross))
    s.candles = [Candle(i * 300000, 100, 101, 99, 100) for i in range(60)]
    s.ema22_series = [100.0] * 58 + [100.3]
    s.ema44_series = [100.0] * 57 + [100.2, 100.0]
    return s


class TestTrueCross(unittest.TestCase):
    def test_bar_after_cross_does_not_refire_by_default(self):
        c = Candle(0, 100, 120, 99, 119)
        for flag, expect_second in ((True, None), (False, "CE")):
            s = _strat(flag)
            self.assertEqual(s.evaluate_signal(c).direction, "CE")  # diff -0.2 -> +0.3: real cross
            s.ema22_series.append(100.9)
            s.ema44_series.append(100.0)
            s.candles.append(c)
            self.assertEqual(s.evaluate_signal(c).direction, expect_second)  # +0.3 -> +0.9


if __name__ == "__main__":
    unittest.main()


class TestPartialBars(unittest.TestCase):
    def test_late_first_tick_marks_bar_partial_and_reconnect_marks_gap(self):
        from strategy import CandleAggregator
        agg = CandleAggregator(5)
        t0 = 1765425000000
        agg.on_tick(25800.0, t0 + 120_000)  # bot started 2 minutes into the bar
        closed = agg.on_tick(25810.0, t0 + 300_500)
        self.assertTrue(closed.partial)
        self.assertFalse(agg.current.partial)  # next bar started on time
        agg.mark_gap()
        self.assertTrue(agg.current.partial)

    def test_partial_bar_signal_is_skipped_and_repaired_bar_used(self):
        import tempfile
        from datetime import datetime
        from pathlib import Path
        from unittest.mock import MagicMock

        from app import BotRuntime
        from strategy import IST, SignalDecision

        with tempfile.TemporaryDirectory() as tmp:
            rt = BotRuntime(state_path=Path(tmp) / "s.json")
            broker = MagicMock()
            broker.nifty_instrument_id = 13
            broker.fetch_bar.return_value = None  # history could not repair it
            rt.broker = broker
            bar = Candle(1765425000000, 100, 120, 99, 119, partial=True)
            d = SignalDecision(action="BUY_CE", direction="CE", quality_score=100, ema22=1.0, ema44=1.0, candle=bar)
            rt.strategy.on_candle_close = lambda c: {"exit_reason": None, "entry_decision": d}
            rt._execute_entry = MagicMock()
            rt._process_closed_candle(bar, datetime(2026, 12, 11, 10, 30, tzinfo=IST))
            rt._execute_entry.assert_not_called()

            repaired = Candle(1765425000000, 101, 121, 98, 119)
            broker.fetch_bar.return_value = repaired
            seen = []
            rt.strategy.on_candle_close = lambda c: (seen.append(c), {"exit_reason": None, "entry_decision": d})[1]
            rt._process_closed_candle(bar, datetime(2026, 12, 11, 10, 35, tzinfo=IST))
            self.assertIs(seen[0], repaired)
            rt._execute_entry.assert_called_once()


class TestSessionAwareAtr(unittest.TestCase):
    def test_overnight_gap_excluded_only_when_enabled(self):
        from strategy import compute_atr_series
        day1 = 1765425000000 - 19_800_000 + 86_400_000  # some bar; exact time irrelevant
        bars = [Candle(day1 + i * 300000, 100, 102, 98, 100) for i in range(20)]
        gap = Candle(day1 + 86_400_000, 200, 202, 198, 200)  # next day, +100 pt gap
        plain = compute_atr_series(bars + [gap], 14)[-1]
        aware = compute_atr_series(bars + [gap], 14, session_aware=True)[-1]
        self.assertGreater(plain, 9.0)
        self.assertAlmostEqual(aware, 4.0)
