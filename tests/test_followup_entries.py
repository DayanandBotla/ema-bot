"""No-chase cap and follow-up entries after a crossover (confirmation window, pullback, breakout)."""
import unittest
from dataclasses import replace

from config import BotConfig
from strategy import EMASniperStrategy
import tests.test_strategy as base_tests
from tests.test_phase2_filters import BASE, first_ce_signal
from tests.test_strategy import make_candle


class TestNoChaseCap(unittest.TestCase):
    def test_logged_off_by_default_and_blocks_when_enabled(self):
        _, d = first_ce_signal(BASE)
        self.assertEqual(d.action, "BUY_CE")
        nc = d.features["shadow_filters"]["no_chase"]
        self.assertFalse(nc["enforced"])
        # 17 bars of +14 pts leave the close far above EMA22
        self.assertTrue(nc["would_block"])

        _, d2 = first_ce_signal(replace(BASE, enable_no_chase_cap=True))
        self.assertEqual(d2.action, "REJECTED")
        self.assertIn("No-chase cap", d2.reason)
        _, d3 = first_ce_signal(replace(BASE, enable_no_chase_cap=True, max_chase_atr=50.0))
        self.assertEqual(d3.action, "BUY_CE")

    def test_close_on_wrong_side_of_ema22_is_not_a_chase(self):
        strat = EMASniperStrategy(BASE)
        strat.load_history(base_tests.TestEMASniperStrategy()._build_bearish_base())
        c = strat.candles[-1]
        out = strat._shadow_filters(c, "CE", c.close + 30, c.close + 40, 10.0, 1.0, 20.0, True)
        self.assertFalse(out["no_chase"]["would_block"])

    def test_validation(self):
        self.assertTrue(any("chase" in e for e in replace(BotConfig(), max_chase_atr=0).validate()))


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- follow-up window helpers

STRICT = replace(BASE, min_quality_score=100)


class Driver:
    """Feeds bars after the bearish base used across the strategy tests (bar 55 onward)."""

    def __init__(self, cfg: BotConfig):
        self.s = EMASniperStrategy(cfg)
        self.s.load_history(base_tests.TestEMASniperStrategy()._build_bearish_base())
        self.last = self.s.candles[-1].close
        self.i = 55

    def bar(self, o, h, l, c):
        d = self.s.on_candle_close(make_candle(self.i, o, h, l, c))["entry_decision"]
        self.i += 1
        self.last = c
        return d

    def up(self, body, wick):
        o = self.last
        return self.bar(o, o + body + wick, o - wick, o + body)

    def weak_ce_cross(self):
        """Doji-like up bars (body 6 of range 26 = 23%) until EMA22 crosses above EMA44: rejected on body."""
        for _ in range(40):
            d = self.up(6, 10)
            if d.direction is not None:
                assert d.direction == "CE" and d.action == "REJECTED", d.reason
                return d
        raise AssertionError("no cross")


def rules(d):
    return d.features["followup"]["rules"]


class TestEntryWindow(unittest.TestCase):
    def test_rejected_cross_arms_window_and_logs_every_bar(self):
        dr = Driver(STRICT)
        dr.weak_ce_cross()
        self.assertIsNotNone(dr.s.entry_window)
        d = dr.up(20, 2)  # strong bar: passes every gate, spread widening
        self.assertEqual(d.action, "WAIT")  # rule is off: shadow only
        self.assertEqual(d.entry_rule, "window")
        r = rules(d)["confirm"]
        self.assertTrue(r["would_enter"] and r["first"] and not r["enabled"])
        self.assertEqual(d.features["followup"]["bar"], 1)
        d2 = dr.up(20, 2)
        self.assertFalse(rules(d2)["confirm"]["first"])  # first trigger is recorded once per window
        self.assertEqual(d2.features["followup"]["window"]["first_trigger_bar"], {"confirm": 1})

    def test_window_expires_after_n_bars(self):
        dr = Driver(replace(STRICT, followup_window_bars=3))
        dr.weak_ce_cross()
        for k in (1, 2, 3):
            d = dr.up(6, 10)
            self.assertEqual(d.features["followup"]["bar"], k)
        self.assertEqual(d.features["followup"]["status"], "expired")
        self.assertIsNone(dr.s.entry_window)
        self.assertNotIn("followup", dr.up(6, 10).features)

    def test_enabled_confirm_enters_with_trigger_bar_stop(self):
        dr = Driver(replace(STRICT, enable_confirm_window_entry=True))
        dr.weak_ce_cross()
        d = dr.up(6, 10)  # still weak: no entry
        self.assertEqual(d.action, "WAIT")
        o = dr.last
        d = dr.bar(o, o + 22, o - 2, o + 20)
        self.assertEqual(d.action, "BUY_CE")
        self.assertEqual(d.entry_rule, "confirm")
        self.assertAlmostEqual(d.sl_level, o - 2 - STRICT.sl_buffer_pts)
        self.assertEqual(dr.s.planned_sl_pts("CE", d.candle, d.sl_level), 20 + 2 + STRICT.sl_buffer_pts)

    def test_confirm_needs_widening_spread(self):
        dr = Driver(replace(STRICT, enable_confirm_window_entry=True))
        dr.weak_ce_cross()
        dr.s.entry_window.last_spread = 1e9  # force "not widening"
        d = dr.up(20, 2)
        self.assertEqual(d.action, "WAIT")
        self.assertFalse(rules(d)["confirm"]["triggered"])

    def test_opposite_cross_replaces_window(self):
        dr = Driver(STRICT)
        dr.weak_ce_cross()
        for _ in range(30):
            o = dr.last
            d = dr.bar(o, o + 10, o - 16, o - 6)
            if d.direction == "PE":
                break
        self.assertEqual(d.direction, "PE")
        self.assertEqual(dr.s.entry_window.direction, "PE")

    def test_new_session_cancels_window(self):
        dr = Driver(STRICT)
        dr.weak_ce_cross()
        dr.i += 288  # next calendar day
        d = dr.up(20, 2)
        self.assertEqual(d.features["followup"]["status"], "cancelled: new session")
        self.assertIsNone(dr.s.entry_window)

    def test_opening_a_position_clears_window_and_window_skips_while_in_position(self):
        dr = Driver(STRICT)
        d = dr.weak_ce_cross()
        dr.s.open_position(option_type="CE", symbol="X", instrument_id=1, strike=26000, qty=65, lots=1,
                           entry_option_price=100.0, signal_candle=d.candle, quality_score=80,
                           now_ist=base_tests.datetime.now(base_tests.IST))
        self.assertIsNone(dr.s.entry_window)
        self.assertNotIn("followup", dr.up(20, 2).features)

    def test_follow_up_entry_does_not_clear_same_direction_loss_block(self):
        dr = Driver(replace(STRICT, enable_confirm_window_entry=True))
        dr.weak_ce_cross()
        dr.s.last_loss_direction = "PE"  # only a real opposite cross may clear it
        out = dr.s.on_candle_close(make_candle(dr.i, dr.last, dr.last + 22, dr.last - 2, dr.last + 20))
        self.assertEqual(out["entry_decision"].action, "BUY_CE")
        self.assertIsNone(out["exit_reason"])
        self.assertEqual(dr.s.last_loss_direction, "PE")


class TestPullbackEntry(unittest.TestCase):
    def dip_bar(self, dr, low_below=5.0, close_above=10.0, open_above=2.0):
        e22 = dr.s.latest_ema22
        return dr.bar(e22 + open_above, e22 + close_above + 1, e22 - low_below, e22 + close_above)

    def test_dip_to_ema22_and_close_back_enters_with_stop_beyond_pullback_low(self):
        cfg = replace(STRICT, enable_pullback_entry=True)
        dr = Driver(cfg)
        dr.weak_ce_cross()
        d = dr.up(6, 10)
        self.assertFalse(rules(d)["pullback"]["triggered"])  # no touch of EMA22 yet
        e22 = dr.s.latest_ema22
        # touch bar: dips to EMA22 - 8 but closes bearish -> touch recorded, no trigger
        d = dr.bar(e22 + 4, e22 + 5, e22 - 8, e22 + 1)
        self.assertEqual(d.action, "WAIT")
        self.assertTrue(d.features["followup"]["window"]["pullback_touched"])
        self.assertFalse(rules(d)["pullback"]["triggered"])
        touch_low = e22 - 8
        d = self.dip_bar(dr, low_below=3.0)
        self.assertEqual(d.action, "BUY_CE")
        self.assertEqual(d.entry_rule, "pullback")
        self.assertAlmostEqual(d.sl_level, round(touch_low - cfg.sl_buffer_pts, 2))
        # the stop sits beyond the pullback extreme, below the trigger candle's own low
        self.assertLess(d.sl_level, d.candle.low - cfg.sl_buffer_pts)

    def test_close_beyond_ema44_voids_the_pullback(self):
        dr = Driver(replace(STRICT, enable_pullback_entry=True))
        dr.weak_ce_cross()
        e44 = dr.s.latest_ema44
        d = dr.bar(e44 + 3, e44 + 4, e44 - 9, e44 - 1)  # closes under EMA44 while EMA22 stays above
        if d.features["followup"]["status"].startswith("cancelled"):
            self.skipTest("bar uncrossed the EMAs in this fixture")
        self.assertTrue(d.features["followup"]["window"]["pullback_void"])
        d = self.dip_bar(dr)
        self.assertNotEqual(d.action, "BUY_CE")
        self.assertFalse(rules(d)["pullback"]["triggered"])

    def test_enforced_no_chase_blocks_pullback_trigger(self):
        dr = Driver(replace(STRICT, enable_pullback_entry=True, enable_no_chase_cap=True, max_chase_atr=0.01))
        dr.weak_ce_cross()
        d = self.dip_bar(dr)
        r = rules(d)["pullback"]
        self.assertTrue(r["triggered"])
        self.assertFalse(r["would_enter"])
        self.assertIn("No-chase cap (close vs EMA22, ATR)", r["blocked_by"])
        self.assertEqual(d.action, "WAIT")

    def test_pullback_has_priority_over_confirm_on_the_same_bar(self):
        dr = Driver(replace(STRICT, enable_pullback_entry=True, enable_confirm_window_entry=True))
        dr.weak_ce_cross()
        e22 = dr.s.latest_ema22
        d = dr.bar(e22 - 1, e22 + 21, e22 - 3, e22 + 20)  # dips under EMA22, strong close: both rules
        self.assertTrue(rules(d)["confirm"]["would_enter"])
        self.assertEqual(d.action, "BUY_CE")
        self.assertEqual(d.entry_rule, "pullback")
