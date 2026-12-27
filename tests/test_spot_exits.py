import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app import BotRuntime
from config import BotConfig
from strategy import EMASniperStrategy, IST
from tests.test_strategy import make_candle

NOW = datetime(2026, 12, 11, 11, 0, tzinfo=IST)


def strat(option_type="CE", **cfg):
    s = EMASniperStrategy(BotConfig(**cfg))
    # CE: entry 25925, SL 25892 (R = 33). PE: entry 25905, SL 25933 (R = 28).
    candle = make_candle(1, 25900, 25930, 25895, 25925) if option_type == "CE" else make_candle(1, 25925, 25930, 25900, 25905)
    s.open_position(option_type=option_type, symbol="X", instrument_id=1, strike=25900, qty=65, lots=1,
                    entry_option_price=160.0, signal_candle=candle, quality_score=100, now_ist=NOW)
    return s


class TestSpotExits(unittest.TestCase):
    def test_off_by_default_but_first_trigger_is_logged(self):
        s = strat()
        s.position.current_option_price = 145.0
        self.assertIsNone(s.on_spot_price(25892.0))
        s.position.current_option_price = 100.0
        self.assertIsNone(s.on_spot_price(25850.0))
        rec = s.position.shadow_exits["sl_touch"]
        self.assertEqual((rec["spot"], rec["option_price"], rec["pnl_rs"]), (25892.0, 145.0, -975.0))

    def test_touch_stop_ce_and_pe(self):
        s = strat(enable_sl_on_touch=True)
        self.assertIsNone(s.on_spot_price(25892.1))
        self.assertIn("SL Touched", s.on_spot_price(25892.0))
        s = strat("PE", enable_sl_on_touch=True)
        self.assertIsNone(s.on_spot_price(25932.9))
        self.assertIn("SL Touched", s.on_spot_price(25933.0))

    def test_r_trail_arms_at_2r_and_follows_the_best_price(self):
        s = strat(enable_r_trail=True)
        self.assertIsNone(s.on_spot_price(25990.0))  # +65 < 2R: not armed
        self.assertIsNone(s.on_spot_price(25930.0))
        self.assertIsNone(s.on_spot_price(25925 + 100))  # best +100 -> level entry + 34
        self.assertIsNone(s.on_spot_price(25960.0))
        self.assertIn("2R Trail Hit", s.on_spot_price(25959.0))

    def test_r_trail_pe(self):
        s = strat("PE", enable_r_trail=True)
        self.assertIsNone(s.on_spot_price(25905 - 80))  # level entry - 24
        self.assertIsNone(s.on_spot_price(25880.0))
        self.assertIn("2R Trail Hit", s.on_spot_price(25881.0))

    def test_shadow_record_reaches_the_trade_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = BotRuntime(state_path=Path(tmp) / "s.json")
            rt.strategy = strat()
            rt.strategy.on_spot_price(25890.0)
            rt._execute_exit("test", NOW)
            self.assertIn("sl_touch", rt._last_closed_context["shadow_exits"])


if __name__ == "__main__":
    unittest.main()
