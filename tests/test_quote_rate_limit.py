import unittest
from unittest.mock import MagicMock, patch

from config import BotConfig
from sahi_client import SahiBrokerAdapter

QUOTE = {"data": {"5": {"last_trade_price": 15000}}}


class RateLimited(Exception):
    def __init__(self, retry_after):
        super().__init__("rate limit exceeded")
        self.retry_after = retry_after


class TestQuoteRateLimit(unittest.TestCase):
    def setUp(self):
        self.broker = SahiBrokerAdapter(BotConfig())
        self.broker.api = MagicMock()
        patcher = patch("sahi_client.time.sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_entry_quote_waits_out_other_bots_on_the_same_account(self):
        self.broker.api.get_quotes.side_effect = [RateLimited(1), RateLimited(1), QUOTE]
        self.assertEqual(self.broker.get_quote_snapshot(5, rate_limit_retries=4)["ltp"], 150.0)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [1, 1])

    def test_gives_up_after_the_allowed_retries(self):
        self.broker.api.get_quotes.side_effect = RateLimited(1)
        with self.assertRaises(RateLimited):
            self.broker.get_quote_snapshot(5, rate_limit_retries=2)
        self.assertEqual(self.broker.api.get_quotes.call_count, 3)

    def test_long_waits_and_other_errors_are_not_retried(self):
        for error in (RateLimited(40), RateLimited(None), RuntimeError("down")):
            self.broker.api.get_quotes.reset_mock()
            self.broker.api.get_quotes.side_effect = error
            with self.assertRaises(type(error)):
                self.broker.get_quote_snapshot(5, rate_limit_retries=4)
            self.assertEqual(self.broker.api.get_quotes.call_count, 1)
        self.sleep.assert_not_called()

    def test_exit_quotes_do_not_wait(self):
        self.broker.api.get_quotes.side_effect = RateLimited(1)
        self.assertEqual(self.broker.get_quote_safe(5), {})
        self.sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
