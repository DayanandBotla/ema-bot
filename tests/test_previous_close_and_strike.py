import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from config import BotConfig
from sahi_client import SahiBrokerAdapter
from strategy import Candle, EMASniperStrategy, IST

DAY1 = datetime(2026, 12, 28, 9, 15, tzinfo=IST)


def previous_close_check(day1_closes, last, direction, **cfg):
    s = EMASniperStrategy(BotConfig(**cfg))
    for i, c in enumerate(day1_closes):
        s.candles.append(Candle(int((DAY1 + timedelta(minutes=5 * i)).timestamp() * 1000), c, c + 1, c - 1, c, 0.0))
    today = Candle(int((DAY1 + timedelta(days=1)).timestamp() * 1000), last, last + 1, last - 1, last, 0.0)
    s.candles.append(today)
    return s._shadow_filters(today, direction, last, last, 10.0, 1.0, 20.0, True)["prev_close"]


class TestPreviousClose(unittest.TestCase):
    def test_ce_only_above_and_pe_only_below_the_last_close_of_the_previous_session(self):
        for last, direction, blocked in ((111, "CE", False), (109, "CE", True), (109, "PE", False),
                                         (111, "PE", True), (110, "CE", True), (110, "PE", True)):
            f = previous_close_check([100.0, 120.0, 110.0], last, direction)
            self.assertEqual(f["would_block"], blocked, (last, direction))
            self.assertFalse(f["enforced"])

    def test_enforced_when_enabled_and_blocks_without_an_earlier_session(self):
        f = previous_close_check([], 100, "CE", enable_prev_close_filter=True)
        self.assertTrue(f["enforced"] and f["would_block"])


class TestStrike(unittest.TestCase):
    def test_in_the_money_is_below_spot_for_ce_and_above_for_pe(self):
        for itm, ce, pe in ((0, 25300, 25300), (2, 25200, 25400)):
            s = EMASniperStrategy(BotConfig(itm_strikes=itm))
            self.assertEqual((s.compute_strike(25310, "CE"), s.compute_strike(25310, "PE")), (ce, pe))
        self.assertTrue(BotConfig(itm_strikes=6).validate())

    def test_broker_lookup_uses_the_strike_it_is_given(self):
        rows = [{"id": k, "symbol": f"NIFTY{k}PE", "underlying_symbol": "NIFTY", "segment": "NFO", "option_type": "PE",
                 "strike_price": str(k), "expiry_date": "29-12-2026"} for k in (25300, 25400)]
        broker = SimpleNamespace(_instruments_cache=rows, config=BotConfig())
        got = SahiBrokerAdapter.find_option(broker, 25400, "PE", DAY1)
        self.assertEqual((got["id"], got["strike"]), (25400, 25400))


if __name__ == "__main__":
    unittest.main()
