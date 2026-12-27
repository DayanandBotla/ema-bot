import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app import BotRuntime
from config import BotConfig
from strategy import Candle, EMASniperStrategy, IST

TODAY_11 = datetime.now(IST).replace(hour=11, minute=0, second=0, microsecond=0)


def bar(i, close, low=None, high=None):
    ts = int((TODAY_11 + timedelta(minutes=5 * i)).timestamp() * 1000)
    return Candle(ts, 25925, high or max(close, 25930), low or min(close, 25920), close)


class TestMissedBars(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def runtime(self, history):
        rt = BotRuntime(state_path=self.tmp / "s.json")
        rt.config = BotConfig(mode="PAPER", feed_source="SAHI", sahi_key_id="k", sahi_secret="s")
        rt.strategy = EMASniperStrategy(rt.config)
        rt.running = True
        rt.strategy.load_history(history)
        rt.strategy.open_position(
            option_type="CE", symbol="X", instrument_id=5, strike=25900, qty=65, lots=1, entry_option_price=160.0,
            signal_candle=Candle(history[-1].timestamp_ms, 25900, 25930, 25895, 25925), quality_score=100, now_ist=TODAY_11)
        return rt

    def reconnect(self, rt, warmup):
        """Runs one pass of the real connect loop; the stream ends at once."""
        with patch("app.SahiBrokerAdapter") as cls, patch.object(rt._stop_event, "wait", return_value=True):
            broker = cls.return_value
            broker.nifty_instrument_id = 1
            broker.connect.return_value = {}
            broker.fetch_historical_candles.return_value = warmup
            broker.get_quote_safe.return_value = {"ltp": 120.0, "bid": 119.5}
            rt._run_sahi_loop()

    def test_stop_breach_during_a_disconnect_exits_on_reconnect(self):
        history = [bar(i, 25925) for i in range(-20, 1)]
        rt = self.runtime(history)
        self.reconnect(rt, history + [bar(1, 25810), bar(2, 25925)])  # breached, then recovered
        self.assertIsNone(rt.strategy.position)
        self.assertIn("seen late", rt.strategy.closed_trades[-1].exit_reason)
        self.assertEqual(len(rt.strategy.candles), 23)

    def test_restart_also_checks_bars_since_the_last_processed_one(self):
        history = [bar(i, 25925) for i in range(-20, 1)]
        rt = self.runtime(history)
        rt._last_bar_ts_ms = history[-1].timestamp_ms
        rt.strategy.candles = []  # a new process has no bars in memory
        self.reconnect(rt, history + [bar(1, 25810)])
        self.assertIsNone(rt.strategy.position)

    def test_harmless_missed_bars_keep_the_position(self):
        history = [bar(i, 25925) for i in range(-20, 1)]
        rt = self.runtime(history)
        self.reconnect(rt, history + [bar(1, 25915)])
        self.assertIsNotNone(rt.strategy.position)

    def test_hole_before_a_live_bar_is_fetched_and_checked(self):
        rt = self.runtime([bar(i, 25925) for i in range(-20, 1)])
        with patch("app.SahiBrokerAdapter") as cls:
            rt.broker = cls.return_value
            rt.broker.nifty_instrument_id = 1
            rt.broker.fetch_bars_between.return_value = [bar(1, 25810)]
            rt.broker.get_quote_safe.return_value = {"ltp": 120.0, "bid": 119.5}
            rt._process_closed_candle(bar(2, 25925), TODAY_11)
            rt.broker.fetch_bars_between.assert_called_once()
        self.assertIsNone(rt.strategy.position)
        self.assertEqual(len(rt.strategy.candles), 23)


if __name__ == "__main__":
    unittest.main()
