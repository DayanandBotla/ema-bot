import unittest

from config import BotConfig
from strategy import EMASniperStrategy
from tests.test_strategy import make_candle


class TestRiskSizing(unittest.TestCase):
    def test_risk_based_lots_scale_inversely_with_stop_distance(self):
        s = EMASniperStrategy(BotConfig(sizing_mode="RISK_BASED", risk_per_trade_rs=3000, sl_buffer_pts=3))
        tight = make_candle(1, 25900, 25925, 25895, 25920)   # SL = 25920 - 25892 = 28 pts
        wide = make_candle(2, 25860, 25925, 25855, 25920)    # SL = 68 pts
        self.assertAlmostEqual(s.planned_sl_pts("CE", tight), 28.0)
        self.assertEqual(s.compute_lots(150, 65, s.planned_sl_pts("CE", tight)), 3)  # 3000 / (28*0.5*65)=3.3
        self.assertEqual(s.compute_lots(150, 65, s.planned_sl_pts("CE", wide)), 1)   # 3000 / 2210 = 1.36
        self.assertAlmostEqual(s.planned_sl_pts("PE", tight), 25925 + 3 - 25920)

    def test_unaffordable_sizes_return_zero_not_one(self):
        s = EMASniperStrategy(BotConfig(sizing_mode="RISK_BASED", risk_per_trade_rs=500))
        self.assertEqual(s.compute_lots(150, 65, 60.0), 0)
        c = EMASniperStrategy(BotConfig(sizing_mode="CAPITAL_BASED", capital_rs=5000))
        self.assertEqual(c.compute_lots(160, 65), 0)  # one lot costs ₹10,400
        f = EMASniperStrategy(BotConfig(sizing_mode="FIXED_LOTS", lots=2))
        self.assertEqual(f.compute_lots(160, 65, 60.0), 2)


if __name__ == "__main__":
    unittest.main()
