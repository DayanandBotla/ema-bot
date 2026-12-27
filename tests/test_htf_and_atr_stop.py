import unittest
from dataclasses import replace
from datetime import datetime

from config import BotConfig
from strategy import Candle, EMASniperStrategy, IST, compute_atr_series
from tests.test_phase2_filters import BASE, first_ce_signal

OPEN = int(datetime(2026, 12, 11, 9, 15, tzinfo=IST).timestamp() * 1000)


def ramp(n, step, **cfg):
    s = EMASniperStrategy(BotConfig(htf_ema=3, **cfg))
    for i in range(n):
        c = 25000.0 + step * i
        s.candles.append(Candle(OPEN + i * 300_000, c - step, c + 5, c - 5, c, 0.0))
    return s


class TestHigherTimeframeTrend(unittest.TestCase):
    def test_uses_only_closed_15m_candles(self):
        # 18 bars = six closed 15m candles; bars 19 and 20 are part of a forming one and must not count
        closed = ramp(18, 10)._htf_trend()
        self.assertEqual(closed[0], 25170.0)
        self.assertEqual(ramp(19, 10)._htf_trend(), closed)
        self.assertEqual(ramp(20, 10)._htf_trend(), closed)
        self.assertEqual(ramp(21, 10)._htf_trend()[0], 25200.0)

    def test_direction_and_missing_history(self):
        for step, direction, blocked in ((10, "CE", False), (10, "PE", True), (-10, "PE", False), (-10, "CE", True)):
            s = ramp(18, step)
            f = s._shadow_filters(s.candles[-1], direction, 1.0, 1.0, 10.0, 1.0, 20.0, True)["htf_trend"]
            self.assertEqual(f["would_block"], blocked)
            self.assertFalse(f["enforced"])
        s = ramp(6, 10)
        self.assertTrue(s._shadow_filters(s.candles[-1], "CE", 1.0, 1.0, 10.0, 1.0, 20.0, True)["htf_trend"]["would_block"])

    def test_enforced_only_when_enabled(self):
        self.assertEqual(first_ce_signal(BASE)[1].action, "BUY_CE")
        _, d = first_ce_signal(replace(BASE, enable_htf_trend_filter=True, htf_ema=60))  # not enough history
        self.assertEqual(d.action, "REJECTED")
        self.assertIn("15m Trend", d.reason)


class TestAtrStop(unittest.TestCase):
    def test_off_by_default(self):
        self.assertIsNone(first_ce_signal(BASE)[1].sl_level)

    def test_stop_is_atr_multiple_from_entry(self):
        strat, d = first_ce_signal(replace(BASE, enable_atr_stop=True, atr_stop_mult=1.5))
        atr = compute_atr_series(strat.candles[-120:], 14)[-1]
        self.assertAlmostEqual(d.sl_level, d.candle.close - 1.5 * atr)
        self.assertAlmostEqual(strat._atr_sl("PE", d.candle), d.candle.close + 1.5 * atr)

    def test_bad_values_are_refused(self):
        for bad in ({"atr_stop_mult": 0}, {"htf_minutes": 5}, {"htf_minutes": 17}, {"htf_ema": 1}, {"warmup_days": 0}):
            self.assertTrue(BotConfig(**bad).validate(), bad)
        self.assertEqual(BotConfig().validate(), [])


if __name__ == "__main__":
    unittest.main()
