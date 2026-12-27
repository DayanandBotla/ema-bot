import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import sahi_client
from sahiapi import SahiAuthenticationException, SahiConnectionException
from app import BotRuntime, STALE_FIRST_SEC, STALE_MAX_HOLDING_SEC, STALE_MAX_SEC
from config import BotConfig
from sahi_client import SahiBrokerAdapter
from strategy import IST

NIFTY = [{"id": 1, "company_name": "Nifty 50"}]


class TestLoginReuse(unittest.TestCase):
    def setUp(self):
        for store in (sahi_client._LOGINS, sahi_client._LAST_LOGIN):
            store.clear()
            self.addCleanup(store.clear)
        self.mint = patch("sahiapi.SahiAPI.from_credentials", side_effect=lambda **_: self.new_api()).start()
        self.addCleanup(patch.stopall)
        self.apis = []

    def new_api(self, hours=12):
        api = MagicMock()
        api.token_expires_at = datetime.now(IST) + timedelta(hours=hours)
        api.get_instruments.return_value = NIFTY
        self.apis.append(api)
        return api

    def connect(self):
        broker = SahiBrokerAdapter(BotConfig(sahi_key_id="k", sahi_secret="s"))
        broker.connect()
        return broker

    def test_150_reconnects_use_one_login(self):
        for _ in range(150):
            broker = self.connect()
        self.assertEqual(self.mint.call_count, 1)
        self.assertEqual(broker.nifty_instrument_id, 1)
        self.assertIs(broker.api, self.apis[0])

    def test_expired_login_is_replaced(self):
        self.connect()
        key = ("k", "s")
        sahi_client._LOGINS[key]["expires_at"] = datetime.now(IST)
        sahi_client._LAST_LOGIN[key] -= 86400
        self.connect()
        self.assertEqual(self.mint.call_count, 2)

    def test_rejected_login_is_replaced_but_not_repeatedly(self):
        self.connect()
        self.apis[0].get_profile.side_effect = SahiAuthenticationException("expired", status=401)
        for _ in range(20):
            with self.assertRaisesRegex(RuntimeError, "not logging in again yet"):
                self.connect()
        self.assertEqual(self.mint.call_count, 1)
        sahi_client._LAST_LOGIN[("k", "s")] -= sahi_client.MIN_RELOGIN_SEC
        self.connect()
        self.assertEqual(self.mint.call_count, 2)

    def test_network_error_keeps_the_login(self):
        self.connect()
        self.apis[0].get_profile.side_effect = SahiConnectionException("down")
        with self.assertRaises(SahiConnectionException):
            self.connect()
        self.apis[0].get_profile.side_effect = None
        self.connect()
        self.assertEqual(self.mint.call_count, 1)

    def test_token_expiry_fallback_is_next_6am(self):
        at = lambda h: datetime(2027, 1, 4, h, 30, tzinfo=IST)
        self.assertEqual(sahi_client._next_token_expiry(at(5)), datetime(2027, 1, 4, 6, tzinfo=IST))
        self.assertEqual(sahi_client._next_token_expiry(at(9)), datetime(2027, 1, 5, 6, tzinfo=IST))


class TestSilentFeed(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rt = BotRuntime(state_path=Path(tmp.name) / "s.json")
        self.rt.config = BotConfig(mode="PAPER", feed_source="SAHI")
        self.rt.running = True

    def run_day(self, day, holding=False, seconds=22200):
        """Runs the real watchdog every 5 s through a session with no ticks; returns the reconnect times."""
        rt, clock, times = self.rt, [0.0], []
        rt.broker = MagicMock()

        def reconnect():
            times.append(clock[0])
            rt._last_tick_monotonic = clock[0]
        rt.broker.stop_stream.side_effect = reconnect
        if holding:
            rt.strategy.position = MagicMock()
        start = datetime.strptime(day + " 09:15", "%Y-%m-%d %H:%M").replace(tzinfo=IST)

        def wait(_):
            clock[0] += 5.0
            return clock[0] > seconds
        others = ["_resolve_pending_entry", "_check_option_price_age", "_poll_catastrophe_sl", "_audit_position",
                  "_ensure_broker_sl", "_execute_exit"]
        with patch("app.time") as t, patch("app.datetime") as d, patch.object(rt._stop_event, "wait", side_effect=wait), \
                patch.multiple(rt, **{name: MagicMock() for name in others}):
            t.monotonic.side_effect = lambda: clock[0]
            d.now.side_effect = lambda tz=None: start + timedelta(seconds=clock[0])
            rt._last_tick_monotonic = rt._last_real_tick = 0.0
            rt._run_feed_watchdog()
            self.healthy = rt.healthy()
        return times

    def test_silent_day_reconnects_slowly_alerts_once_and_is_unhealthy(self):
        times = self.run_day("2027-01-04")
        gaps = [b - a for a, b in zip([0.0] + times, times)]
        self.assertLessEqual(gaps[0], STALE_FIRST_SEC + 5)
        self.assertLessEqual(max(gaps), STALE_MAX_SEC + 5)
        self.assertLess(len(times), 100)
        self.assertEqual(sum(e["message"].startswith("No NIFTY prices") for e in self.rt.events), 1)

    def test_heartbeat_fails_while_feed_is_silent(self):
        self.run_day("2027-01-04", seconds=3600)
        self.assertFalse(self.healthy)

    def test_open_position_is_retried_every_minute(self):
        times = self.run_day("2027-01-04", holding=True, seconds=3600)
        self.assertLessEqual(max(b - a for a, b in zip(times, times[1:])), STALE_MAX_HOLDING_SEC + 5)

    def pump(self, connect_error=None, ticks=(), passes=30):
        """Runs the real connect loop for `passes` attempts."""
        waits = []
        with patch("app.SahiBrokerAdapter") as cls, patch.object(
                self.rt._stop_event, "wait", side_effect=lambda s: waits.append(s) or len(waits) >= passes):
            broker = cls.return_value
            broker.nifty_instrument_id = 1
            broker.connect.side_effect = connect_error
            broker.connect.return_value = {}
            broker.fetch_historical_candles.return_value = []
            broker.start_tick_stream.side_effect = lambda ids, cb: [cb(*t) for t in ticks]
            self.rt._run_sahi_loop()
        return waits

    def test_long_outage_does_not_stop_the_bot(self):
        self.assertEqual(len(self.pump(SahiConnectionException("down"))), 30)
        self.assertTrue(self.rt.running)

    def test_refused_login_still_stops_the_bot(self):
        self.pump(SahiAuthenticationException("bad key", status=401))
        self.assertFalse(self.rt.running)

    def test_stream_that_closes_without_ticks_backs_off(self):
        self.assertEqual(self.pump(passes=6), [2, 4, 8, 16, 30, 30])

    def test_only_spot_ticks_count_as_a_live_feed(self):
        self.rt._last_real_tick = 0.0
        now = int(datetime.now(IST).timestamp() * 1000)
        self.pump(ticks=[(99, 150.0, now)], passes=1)
        self.assertEqual(self.rt._last_real_tick, 0.0)
        with patch.object(self.rt, "_handle_spot_tick"):
            self.pump(ticks=[(1, 25900.0, now)], passes=1)
        self.assertGreater(self.rt._last_real_tick, 0.0)

    def test_known_holiday_forces_no_reconnect(self):
        self.assertEqual(self.run_day("2027-01-26"), [])

    def test_position_opened_after_a_long_silence_uses_the_short_wait(self):
        self.rt._stale_after = STALE_MAX_SEC
        self.assertLessEqual(self.run_day("2027-01-04", holding=True, seconds=600)[0], STALE_MAX_HOLDING_SEC + 5)


if __name__ == "__main__":
    unittest.main()
