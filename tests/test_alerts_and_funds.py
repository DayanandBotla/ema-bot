import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from alerts import Alerter, run_heartbeat
from config import BotConfig
from sahi_client import SahiBrokerAdapter
from tests.test_exit_safety import NOW, TestEntryReconciliation, live_runtime
from tests.test_strategy import make_candle


class TestAlerter(unittest.TestCase):
    def test_disabled_without_credentials(self):
        self.assertFalse(Alerter().notify("x"))

    def test_repeated_errors_are_sent_once_but_every_trade_is_sent(self):
        a = Alerter("t", "c")
        a._thread = MagicMock()  # keep messages in the queue
        self.assertTrue(a.notify("Feed stale (20s)"))
        self.assertFalse(a.notify("Feed stale (45s)"))
        self.assertTrue(a.notify("BUY X", dedupe=False))
        self.assertTrue(a.notify("BUY X", dedupe=False))

    def test_failure_never_raises_or_logs_the_token(self):
        with patch("alerts.urllib.request.urlopen", side_effect=OSError("https://api.telegram.org/botSECRET/")), \
                self.assertLogs("sahi_sniper.alerts") as logs:
            self.assertFalse(Alerter("SECRET", "c")._send("hi"))
        self.assertNotIn("SECRET", "".join(logs.output))

    def test_bot_errors_and_trades_reach_the_alerter(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, _ = live_runtime(tmp)
            rt.alerter = MagicMock()
            rt.log_event("INFO", "nothing special")
            rt.alerter.notify.assert_not_called()
            rt.log_event("ERROR", "boom")
            self.assertIn("[LIVE]", rt.alerter.notify.call_args.args[0])

    def test_heartbeat_is_silent_when_unhealthy(self):
        stop = threading.Event()
        stop.set()
        with patch("alerts.urllib.request.urlopen") as urlopen:
            run_heartbeat("https://hb.example/x", lambda: False, stop)
            urlopen.assert_not_called()
            run_heartbeat("https://hb.example/x", lambda: True, stop)
            urlopen.assert_called_once()


class TestFundsCheck(unittest.TestCase):
    def test_buy_is_skipped_when_funds_are_short(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, broker = TestEntryReconciliation()._rt(tmp)
            broker.get_buy_margin.return_value = {"required": 10100.0, "available": 9000.0}
            rt._execute_entry("CE", make_candle(1, 25900, 25930, 25895, 25925), 100, NOW)
            broker.place_market_order.assert_not_called()
            self.assertIsNone(rt._pending_entry)

    def test_margin_is_converted_from_paise_and_failures_return_none(self):
        a = SahiBrokerAdapter(BotConfig())
        a.api = MagicMock()
        a.api.get_order_margin.return_value = {"required_margin": 1010000, "available_margin": 5000000}
        self.assertEqual(a.get_buy_margin("X", 65), {"required": 10100.0, "available": 50000.0})
        a.api.get_order_margin.side_effect = TimeoutError()
        self.assertIsNone(a.get_buy_margin("X", 65))


if __name__ == "__main__":
    unittest.main()
