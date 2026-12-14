import unittest
from dataclasses import replace

from config import BotConfig
from strategy import EMASniperStrategy
import tests.test_strategy as base_tests
from tests.test_strategy import make_candle

BASE = BotConfig(
    min_quality_score=70, min_body_ratio=0.40, min_candle_range_pts=10, max_candle_range_pts=80,
    enable_max_candle_atr_filter=False, enable_adx_filter=False,
)


def first_ce_signal(cfg: BotConfig):
    """Replays the strong bullish reversal used in test_strategy and returns the first CE crossover."""
    strat = EMASniperStrategy(cfg)
    strat.load_history(base_tests.TestEMASniperStrategy()._build_bearish_base())
    last = strat.candles[-1].close
    for step in range(55, 72):
        c = last + 14.0
        d = strat.on_candle_close(make_candle(step, last, c + 2, last - 2, c))["entry_decision"]
        last = c
        if d.direction == "CE":
            return strat, d
    raise AssertionError("no CE crossover")


class TestShadowFilters(unittest.TestCase):
    def test_all_filters_logged_but_none_enforced_by_default(self):
        _, d = first_ce_signal(BASE)
        self.assertEqual(d.action, "BUY_CE")
        shadow = d.features["shadow_filters"]
        for name in ("extension", "prior_run", "gap_open", "late_entry", "expiry_day",
                     "same_dir_after_loss", "atr_spike", "adx", "ema44_slope", "midday_skip"):
            self.assertIn(name, shadow)
            self.assertFalse(shadow[name]["enforced"])
        # 17 bars of +14 pts: price has run far from EMA44 -> extension and prior-run filters would block
        self.assertTrue(shadow["extension"]["would_block"])
        self.assertTrue(shadow["prior_run"]["would_block"])

    def test_enforced_filter_rejects_with_reason(self):
        _, d = first_ce_signal(replace(BASE, enable_extension_filter=True))
        self.assertEqual(d.action, "REJECTED")
        self.assertIn("Extension from EMA44", d.reason)
        _, d2 = first_ce_signal(replace(BASE, enable_extension_filter=True, max_extension_atr=50.0))
        self.assertEqual(d2.action, "BUY_CE")

    def test_late_entry_and_same_direction_block(self):
        # make_candle base is 2025-12-11 09:20 IST; the first CE fires a few bars later, before 14:00
        _, d = first_ce_signal(replace(BASE, enable_late_entry_cutoff=True, late_entry_cutoff_ist="09:30"))
        self.assertEqual(d.action, "REJECTED")
        self.assertIn("Late entry", d.reason)

        cfg = replace(BASE, enable_same_dir_block_after_loss=True)
        strat = EMASniperStrategy(cfg)
        strat.last_loss_direction = "CE"
        strat.load_history(base_tests.TestEMASniperStrategy()._build_bearish_base())
        last = strat.candles[-1].close
        seen = None
        for step in range(55, 72):
            c = last + 14.0
            d = strat.on_candle_close(make_candle(step, last, c + 2, last - 2, c))["entry_decision"]
            last = c
            if d.direction == "CE":
                seen = d
                break
        self.assertEqual(seen.action, "REJECTED")
        self.assertIn("Same-direction", seen.reason)
        # an opposite (PE) cross clears the block
        strat.last_loss_direction = "CE"
        from strategy import SignalDecision
        strat.evaluate_signal = lambda candle: SignalDecision("REJECTED", "PE", 0, 1.0, 1.0, candle)
        strat.on_candle_close(make_candle(200, 1, 2, 0.5, 1.5))
        self.assertIsNone(strat.last_loss_direction)

    def test_expiry_calendar(self):
        from datetime import date
        from expiry import is_expiry_day, nifty_weekly_expiry
        self.assertTrue(is_expiry_day(date(2026, 12, 15)))           # Tuesday
        self.assertFalse(is_expiry_day(date(2026, 12, 17)))
        self.assertTrue(is_expiry_day(date(2025, 8, 28)))            # Thursday before the Sep-2025 switch
        self.assertEqual(nifty_weekly_expiry(date(2026, 12, 14), ["2026-12-15"]), date(2026, 12, 14))


if __name__ == "__main__":
    unittest.main()


class TestRTarget(unittest.TestCase):
    def _pos(self, cfg):
        from datetime import datetime
        from strategy import IST
        s = EMASniperStrategy(cfg)
        sig = make_candle(1, 25900, 25925, 25895, 25920)  # CE SL = 25892 -> R = 28 pts
        s.open_position(option_type="CE", symbol="X", instrument_id=1, strike=25900, qty=65, lots=1,
                        entry_option_price=150, signal_candle=sig, quality_score=100,
                        now_ist=datetime(2026, 12, 11, 10, 0, tzinfo=IST))
        return s

    def test_target_is_tracked_in_shadow_and_exits_only_when_enabled(self):
        s = self._pos(BotConfig(target_r_mult=2.0))
        self.assertAlmostEqual(s.position.target_spot_level, 25920 + 56)
        self.assertIsNone(s.on_spot_price(25910))
        self.assertAlmostEqual(s.position.mae_spot_pts, -10)
        self.assertIsNone(s.on_spot_price(25980))
        self.assertTrue(s.position.target_touched)
        self.assertAlmostEqual(s.position.mfe_spot_pts, 60)

        s2 = self._pos(BotConfig(enable_r_target=True, target_r_mult=2.0))
        self.assertIsNone(s2.on_spot_price(25970))
        self.assertIn("R-Target Hit", s2.on_spot_price(25976))
