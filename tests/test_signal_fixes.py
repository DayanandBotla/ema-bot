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
