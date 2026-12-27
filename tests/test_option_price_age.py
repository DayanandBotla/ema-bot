import tempfile
import time
import unittest

from tests.test_exit_safety import NOW, live_runtime

SOLD = {"order_ids": ["S"], "filled_qty": 65, "avg_price": 100.0, "partial_fill": False, "uncertain": False}
CANCELLED = {"confirmed": True, "status": "Cancelled", "filled_qty": 0, "avg_price": 0.0}


class TestOptionPriceAge(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rt, self.broker = live_runtime(tmp.name, qty=65)
        self.broker.cancel_and_confirm.return_value = CANCELLED
        self.broker.place_market_order.return_value = SOLD
        self.broker.get_net_qty.return_value = 65

    def _age(self, seconds):
        self.rt._last_option_price_mono = time.monotonic() - seconds

    def test_fresh_price_does_nothing(self):
        self._age(5)
        self.rt._check_option_price_age(NOW)
        self.broker.get_quote_safe.assert_not_called()

    def test_max_loss_fires_from_polled_quotes_when_the_stream_is_silent(self):
        self.rt.config.max_daily_loss_rs = 2000.0
        self._age(20)
        self.broker.get_quote_safe.return_value = {"ltp": 120.0}
        self.rt._check_option_price_age(NOW)
        self.broker.subscribe_extra.assert_called_once_with([555])
        self.assertIsNone(self.rt.strategy.position)
        self.assertIn("Max daily loss", self.rt.strategy.closed_trades[-1].exit_reason)

    def test_keeps_polling_until_the_stream_returns(self):
        self._age(20)
        self.broker.get_quote_safe.return_value = {"ltp": 158.0}
        self.rt._check_option_price_age(NOW)
        self.rt._check_option_price_age(NOW)
        self.assertEqual(self.broker.get_quote_safe.call_count, 2)
        self.broker.subscribe_extra.assert_called_once()

    def test_live_exits_without_any_price_but_paper_only_warns(self):
        self.broker.get_quote_safe.return_value = {}
        self._age(61)
        self.rt.config.mode = "PAPER"
        self.rt._check_option_price_age(NOW)
        self.assertIsNotNone(self.rt.strategy.position)
        self.rt.config.mode = "LIVE"
        self.rt._check_option_price_age(NOW)
        self.assertIsNone(self.rt.strategy.position)


if __name__ == "__main__":
    unittest.main()
