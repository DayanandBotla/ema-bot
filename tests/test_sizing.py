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


class TestDailyCounters(unittest.TestCase):
    def test_max_trades_per_day_resets_each_day_in_backtest_strategy(self):
        from datetime import datetime
        from strategy import IST
        s = EMASniperStrategy(BotConfig(max_trades_per_day=1, cooldown_bars_after_loss=0, max_losses_per_day=0))
        now = datetime(2026, 12, 11, 10, 30, tzinfo=IST)
        s.open_position(option_type="CE", symbol="X", instrument_id=1, strike=1, qty=65, lots=1,
                        entry_option_price=100, signal_candle=make_candle(1, 1, 2, 0.5, 1.5), quality_score=100, now_ist=now)
        s.close_position(110, "x", now)
        self.assertFalse(s.can_enter_new_trade(now)[0])
        s.reset_daily_state()  # new session: closed_trades still holds yesterday's trade
        self.assertEqual(len(s.closed_trades), 1)
        self.assertTrue(s.can_enter_new_trade(now)[0])
