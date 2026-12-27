import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import BotRuntime
from strategy import IST
from tests.test_exit_safety import NOW, live_runtime
from tests.test_strategy import make_candle

SOLD = {"order_ids": ["S"], "filled_qty": 65, "avg_price": 149.0, "partial_fill": False, "uncertain": False}
CANCELLED = {"confirmed": True, "status": "Cancelled", "filled_qty": 0, "avg_price": 0.0}
UNKNOWN_BUY = {"order_ids": [], "filled_qty": 0, "avg_price": 0.0, "partial_fill": True, "uncertain": True}
CONTRACT = {"id": 777, "symbol": "NIFTY_25950CE", "strike": 25950, "expiry_date": "16-12-2026", "lot_size": 65,
            "tick_size": 0.05, "freeze_quantity": 1755}
KEYS = {"SAHI_KEY_ID": "k", "SAHI_SECRET": "s", "ALLOW_LIVE_TRADING": "true"}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.rt, self.broker = live_runtime(tmp.name, qty=65)
        self.broker.cancel_and_confirm.return_value = CANCELLED
        self.broker.place_market_order.return_value = SOLD
        self.live_file = self.rt._state_file()

    def edit_state(self, **changes):
        data = json.loads(self.live_file.read_text())
        data.update(changes)
        self.live_file.write_text(json.dumps(data))

    def restarted(self):
        """A new process with the trading loop stubbed out."""
        rt = BotRuntime(state_path=self.dir / "state.json")
        self.addCleanup(lambda: rt._stop_event.set())
        return rt, patch.object(rt, "_run_sahi_loop"), patch.object(rt, "_run_feed_watchdog")


class TestRestart(Base):
    def test_live_position_is_managed_again_without_new_entries(self):
        self.rt._save_state()
        with patch.dict(os.environ, KEYS):
            rt, loop, dog = self.restarted()
            with loop, dog:
                rt.resume_or_autostart(auto_start_paper=True)
        self.assertTrue(rt.running)
        self.assertEqual((rt.config.mode, rt.strategy.position.symbol), ("LIVE", "NIFTY_25950CE"))
        decision = MagicMock(action="BUY_CE", direction="CE", features={}, entry_rule="cross")
        decision.to_dict.return_value = {}
        rt.strategy.position = None
        with patch.object(rt.strategy, "on_candle_close", return_value={"exit_reason": None, "entry_decision": decision}), \
                patch.object(rt, "_execute_entry") as entry:
            rt._process_closed_candle(make_candle(5, 25900, 25930, 25895, 25925), NOW)
            entry.assert_not_called()
        rt._stop_if_halted_and_flat()
        self.assertFalse(rt.running)

    def test_live_not_allowed_leaves_paper_stopped_and_warns(self):
        self.rt._save_state()
        with patch.dict(os.environ, {**KEYS, "ALLOW_LIVE_TRADING": "false"}):
            rt, loop, dog = self.restarted()
            with loop, dog:
                rt.resume_or_autostart(auto_start_paper=True)
        self.assertFalse(rt.running)
        self.assertTrue(any("CHECK THE BROKER" in e["message"] for e in rt.events))

    def test_corrupt_state_uses_the_backup_and_unreadable_blocks_paper(self):
        self.rt._save_state()
        self.live_file.write_text('{"date_ist": "20')
        rt = BotRuntime(state_path=self.dir / "state.json")
        self.assertEqual(rt._unfinished_live_state(), "NIFTY_25950CE")
        self.rt._backup_file(self.live_file).write_text("")
        with self.assertRaises(ValueError):
            rt.start()

    def test_position_from_an_earlier_day_is_checked_but_not_booked_today(self):
        self.rt.strategy.position.context["date_ist"] = "2026-12-01"
        self.rt._save_state()
        self.edit_state(date_ist="2026-12-01", realized_pnl_rs=-4000.0)
        rt = BotRuntime(state_path=self.dir / "state.json")
        self.assertEqual(rt._unfinished_live_state(), "NIFTY_25950CE")
        rt.config = self.rt.config
        rt._load_persisted_state()
        self.assertIsNotNone(rt.strategy.position)
        self.assertEqual(rt.strategy.realized_pnl_rs, 0.0)
        self.broker.get_net_qty.return_value = 0
        rt._reconcile_with_broker(self.broker)
        self.assertIsNone(rt.strategy.position)
        self.assertEqual((rt.strategy.closed_trades, rt.strategy.realized_pnl_rs), ([], 0.0))

    def test_crash_while_live_and_flat_is_reported(self):
        self.rt.strategy.position = None
        self.rt._live_session = True
        self.rt._save_state()
        rt, _, _ = self.restarted()
        rt.resume_or_autostart(auto_start_paper=False)
        self.assertTrue(any("LIVE is now OFF" in e["message"] for e in rt.events))


class TestUnknownBuy(Base):
    def setUp(self):
        super().setUp()
        self.rt.strategy.position = None
        self.broker.find_atm_option.return_value = CONTRACT
        self.broker.get_quote_snapshot.return_value = {"ltp": 155.0, "spread_pct": 0.3, "bid": 154.9, "ask": 155.1}
        self.broker.place_market_order.return_value = UNKNOWN_BUY
        self.broker.get_net_avg_price.return_value = 156.0
        self.broker.get_buy_margin.return_value = None

    def _buy(self, net):
        self.broker.get_net_qty.return_value = net
        self.rt._execute_entry("CE", make_candle(1, 25900, 25930, 25895, 25925), 100, datetime.now(IST))

    def test_late_fill_is_adopted_with_its_stop(self):
        for first_read in (None, 0):
            with self.subTest(first_read=first_read):
                self.rt.strategy.position = None
                self._buy(first_read)
                self.assertIsNone(self.rt.strategy.position)
                self.assertFalse(self.rt.stop_flat()[0])
                self.broker.get_net_qty.return_value = 65
                self.rt._resolve_pending_entry(datetime.now(IST))
                pos = self.rt.strategy.position
                self.assertEqual((pos.qty, pos.entry_option_price, pos.sl_spot_level), (65, 156.0, 25892.0))
                self.assertEqual(pos.sl_covered_qty, 65)
                self.assertIsNone(self.rt.strategy.halted_reason)

    def test_crash_right_after_the_buy_keeps_the_record(self):
        self.broker.place_market_order.side_effect = KeyboardInterrupt  # process dies mid-order
        with self.assertRaises(KeyboardInterrupt):
            self._buy(0)
        rt = BotRuntime(state_path=self.dir / "state.json")
        self.assertIn("unconfirmed BUY NIFTY_25950CE", rt._unfinished_live_state())

    def test_unfilled_buy_is_cleared_only_after_a_minute(self):
        self._buy(0)
        self.rt._resolve_pending_entry(datetime.now(IST))
        self.assertIsNotNone(self.rt._pending_entry)
        self.rt._pending_entry["sent_at"] = time.time() - 61
        self.rt._resolve_pending_entry(datetime.now(IST))
        self.assertIsNone(self.rt._pending_entry)

    def test_known_rejection_clears_immediately(self):
        self.broker.place_market_order.side_effect = RuntimeError("Rejected")
        self._buy(0)
        self.assertIsNone(self.rt._pending_entry)


class TestBrokerQuantity(Base):
    def test_net_short_halts_cancels_stops_and_sells_nothing(self):
        self.broker.get_net_qty.return_value = -65
        with patch("app.time.sleep"):
            self.rt._reconcile_with_broker(self.broker)
        self.assertIn("SHORT", self.rt.strategy.halted_reason)
        self.assertIsNone(self.rt.strategy.position)
        self.broker.cancel_and_confirm.assert_called_once_with("SL1")
        self.broker.place_market_order.assert_not_called()
        self.broker.place_catastrophe_sl.assert_not_called()

    def test_position_closed_by_hand_is_never_sold_again(self):
        self.broker.get_net_qty.return_value = 0
        with patch("app.time.sleep"):
            trade = self.rt._execute_exit("5m Close SL Hit", NOW)
        self.assertIn("outside the bot", trade.exit_reason)
        self.broker.place_market_order.assert_not_called()

    def test_audit_needs_two_disagreeing_reads(self):
        self.broker.get_net_qty.return_value = 0
        self.rt._audit_position(NOW)
        self.assertIsNotNone(self.rt.strategy.position)
        with patch("app.time.sleep"):
            self.rt._audit_position(NOW)
        self.assertIsNone(self.rt.strategy.position)
        self.broker.place_market_order.assert_not_called()

    def test_audit_flags_a_short_after_the_exit(self):
        self.rt._last_live_symbol = "NIFTY_25950CE"
        self.rt.strategy.position = None
        self.broker.get_net_qty.return_value = -65
        self.rt._audit_position(NOW)
        self.assertIsNone(self.rt.strategy.halted_reason)
        self.rt._audit_position(NOW)
        self.assertIn("BUY IT BACK", self.rt.strategy.halted_reason)

    def test_fresh_position_is_not_dropped_on_a_lagging_position_list(self):
        self.rt.strategy.position.context["opened_at"] = time.time()
        self.broker.get_net_qty.return_value = 0
        self.rt._audit_position(NOW)
        self.assertFalse(self.rt._sold_outside(self.broker, self.rt.strategy.position))


if __name__ == "__main__":
    unittest.main()
