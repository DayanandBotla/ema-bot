import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

from app import BotRuntime
from config import BotConfig
from strategy import EMASniperStrategy, IST
from tests.test_strategy import make_candle


def _open(rt, qty=65):
    now = datetime.now(IST).replace(hour=11, minute=0, second=0, microsecond=0)
    pos = rt.strategy.open_position(
        option_type="CE", symbol="NIFTY_25950CE", instrument_id=555, strike=25950,
        qty=qty, lots=qty // 65, entry_option_price=160.0, signal_candle=make_candle(1, 25900, 25930, 25895, 25925),
        quality_score=100, now_ist=now, broker_order_id="BUY1",
    )
    return pos


class TestStateFiles(unittest.TestCase):
    def test_paper_cannot_overwrite_or_start_over_live_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "bot_state.json"
            live = BotRuntime(state_path=base)
            live.config = BotConfig(mode="LIVE", feed_source="SAHI", sahi_key_id="pk", sahi_secret="sk")
            live.strategy = EMASniperStrategy(live.config)
            _open(live)
            live._save_state()
            live_file = Path(tmp) / "bot_state_live_sahi.json"
            self.assertTrue(live_file.exists())

            paper = BotRuntime(state_path=base)  # defaults to PAPER
            paper._save_state()
            self.assertTrue(json.loads(live_file.read_text())["position"])  # untouched
            with self.assertRaises(ValueError) as ctx:
                paper.start()
            self.assertIn("LIVE position", str(ctx.exception))
            self.assertFalse(paper.running)


class TestBrokerReconciliation(unittest.TestCase):
    def _live(self, tmp):
        rt = BotRuntime(state_path=Path(tmp) / "s.json")
        rt.config = BotConfig(mode="LIVE", feed_source="SAHI", sahi_key_id="pk", sahi_secret="sk")
        rt.strategy = EMASniperStrategy(rt.config)
        return rt

    def test_restored_position_flat_at_broker_is_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = self._live(tmp)
            _open(rt)
            broker = MagicMock()
            broker.get_net_qty.return_value = 0
            rt._reconcile_with_broker(broker)
            self.assertIsNone(rt.strategy.position)
            self.assertEqual(len(rt.strategy.closed_trades), 1)

    def test_qty_mismatch_adopts_broker_and_unknown_halts(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = self._live(tmp)
            _open(rt, qty=130)
            broker = MagicMock()
            broker.get_net_qty.return_value = 65
            broker.get_order_detail_safe.return_value = {"status": "Open"}
            rt._reconcile_with_broker(broker)
            self.assertEqual(rt.strategy.position.qty, 65)

            broker.get_net_qty.return_value = None
            rt._reconcile_with_broker(broker)
            self.assertIn("Cannot verify", rt.strategy.halted_reason)

    def test_untracked_broker_position_halts_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = self._live(tmp)
            broker = MagicMock()
            broker.list_open_option_positions.return_value = [{"symbol": "NIFTY_26000PE", "net_qty": 65}]
            rt._reconcile_with_broker(broker)
            self.assertIn("Untracked", rt.strategy.halted_reason)


if __name__ == "__main__":
    unittest.main()


class TestServerResponsiveness(unittest.TestCase):
    def test_held_bot_lock_does_not_freeze_event_loop(self):
        import os
        import threading
        import time
        from unittest.mock import patch

        from fastapi.testclient import TestClient

        from app import app, runtime

        with patch.dict(os.environ, {"AUTO_START_PAPER": "false"}):
            with TestClient(app, client=("127.0.0.1", 50000)) as client:
                runtime._lock.acquire()
                try:
                    t = threading.Thread(target=lambda: client.get("/api/state"), daemon=True)
                    t.start()
                    time.sleep(0.2)  # /api/state is now blocked on the lock
                    t0 = time.monotonic()
                    res = client.get("/")
                    elapsed = time.monotonic() - t0
                finally:
                    runtime._lock.release()
                t.join(timeout=5)
        self.assertEqual(res.status_code, 200)
        self.assertLess(elapsed, 1.0)


class TestConfigUpdate(unittest.TestCase):
    def test_invalid_payload_leaves_config_untouched_and_types_are_coerced(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = BotRuntime(state_path=Path(tmp) / "s.json")
            before = rt.config
            with self.assertRaises(ValueError):
                rt.update_config({"mode": "LIVE", "lots": "abc"})
            self.assertIs(rt.config, before)
            self.assertEqual(rt.config.mode, "PAPER")
            with self.assertRaises(ValueError):
                rt.update_config({"mode": "LIVE", "feed_source": "SIMULATOR"})  # fails validate()
            self.assertEqual(rt.config.mode, "PAPER")
            cfg = rt.update_config({"lots": "3", "enable_adx_filter": "false", "min_adx": "20"})
            self.assertEqual(cfg.lots, 3)
            self.assertIs(cfg.enable_adx_filter, False)
            self.assertEqual(cfg.min_adx, 20.0)
            self.assertIs(rt.strategy.config, cfg)


class TestConnectFailures(unittest.TestCase):
    def test_repeated_connect_failures_stop_the_loop(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            rt = BotRuntime(state_path=Path(tmp) / "s.json")
            rt.config = BotConfig(mode="PAPER", feed_source="SAHI", sahi_key_id="pk", sahi_secret="sk",
                                  max_connect_failures=3)
            rt.running = True
            with patch("app.SahiBrokerAdapter") as cls, patch.object(rt._stop_event, "wait", return_value=False):
                cls.return_value.connect.side_effect = RuntimeError("401")
                rt._run_sahi_loop()
            self.assertEqual(cls.return_value.connect.call_count, 3)
            self.assertFalse(rt.running)
        self.assertEqual(BotConfig(market_holidays="2026-12-25, 2027-01-26").holiday_set(), {"2026-12-25", "2027-01-26"})
        self.assertTrue(BotConfig(market_holidays="25-12-2026").validate())
