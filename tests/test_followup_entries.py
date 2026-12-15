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
