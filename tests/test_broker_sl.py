import tempfile
import unittest
from unittest.mock import MagicMock

from config import BotConfig
from sahi_client import SahiBrokerAdapter, SLPlacementError
from strategy import ActivePosition
from tests.test_exit_safety import NOW, live_runtime

CANCELLED = {"confirmed": True, "status": "Cancelled", "filled_qty": 0, "avg_price": 0.0}


class TestBrokerStopStaysInPlace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rt, self.broker = live_runtime(tmp.name, qty=65)
        self.pos = self.rt.strategy.position

    def test_rejected_stop_is_replaced(self):
        self.broker.get_order_detail_safe.return_value = {"status": "Rejected", "filled_qty": 0}
        self.rt._poll_catastrophe_sl(NOW, min_interval_sec=0)
        self.rt._ensure_broker_sl(NOW)
        self.assertEqual(self.pos.sl_orders, [{"id": "SL2", "qty": 65, "trigger": 112.0}])
        self.rt._ensure_broker_sl(NOW)
        self.broker.place_catastrophe_sl.assert_called_once()

    def test_failed_exit_gets_its_stop_back(self):
        self.broker.cancel_and_confirm.return_value = CANCELLED
        self.broker.place_market_order.side_effect = RuntimeError("Rejected")
        self.rt._execute_exit("5m Close SL Hit", NOW)
        self.assertEqual(self.pos.sl_covered_qty, 65)
        self.assertEqual(self.rt._pending_exit_reason, "5m Close SL Hit")

    def test_position_is_exited_when_no_stop_can_be_placed(self):
        self.pos.sl_orders = []
        self.broker.place_catastrophe_sl.side_effect = SLPlacementError("rejected", [])
        self.broker.place_market_order.return_value = {"order_ids": ["S"], "filled_qty": 65, "avg_price": 149.0,
                                                       "partial_fill": False, "uncertain": False}
        for _ in range(3):
            self.assertIsNotNone(self.rt.strategy.position)
            self.rt._sl_next_try = 0.0
            self.rt._ensure_broker_sl(NOW)
        self.assertIsNone(self.rt.strategy.position)
        self.assertIn("No broker SL", self.rt.strategy.closed_trades[-1].exit_reason)

    def test_stop_whose_reply_was_lost_is_adopted_not_duplicated(self):
        self.pos.sl_orders = []
        self.broker.list_open_sl_orders.return_value = [{"id": "LOST", "qty": 65, "trigger": 112.0}]
        self.rt._ensure_broker_sl(NOW)
        self.assertEqual([o["id"] for o in self.pos.sl_orders], ["LOST"])
        self.broker.place_catastrophe_sl.assert_not_called()

    def test_exit_also_cancels_a_stop_the_bot_lost_track_of(self):
        self.broker.list_open_sl_orders.return_value = [{"id": "LOST", "qty": 65, "trigger": 112.0}]
        self.broker.cancel_and_confirm.return_value = CANCELLED
        self.broker.place_market_order.return_value = {"order_ids": ["S"], "filled_qty": 65, "avg_price": 149.0,
                                                       "partial_fill": False, "uncertain": False}
        self.rt._execute_exit("SL", NOW)
        self.assertEqual([c.args[0] for c in self.broker.cancel_and_confirm.call_args_list], ["SL1", "LOST"])
        self.assertIsNone(self.rt.strategy.position)

    def test_price_past_an_unfilled_stop_exits(self):
        self.broker.get_order_detail_safe.return_value = {"status": "Open", "filled_qty": 0}
        self.broker.get_quote_safe.return_value = {"ltp": 112.0}
        self.rt._poll_catastrophe_sl(NOW, min_interval_sec=0)
        self.assertIsNotNone(self.rt.strategy.position)
        self.broker.get_quote_safe.return_value = {"ltp": 105.0}
        self.broker.cancel_and_confirm.return_value = CANCELLED
        self.broker.place_market_order.return_value = {"order_ids": ["S"], "filled_qty": 65, "avg_price": 104.0,
                                                       "partial_fill": False, "uncertain": False}
        self.rt._poll_catastrophe_sl(NOW, min_interval_sec=0)
        self.assertIsNone(self.rt.strategy.position)
        self.assertIn("fell past the broker SL", self.rt.strategy.closed_trades[-1].exit_reason)

    def test_no_second_sell_while_the_first_outcome_is_unknown(self):
        self.broker.cancel_and_confirm.return_value = CANCELLED
        self.broker.place_market_order.return_value = {"order_ids": [], "filled_qty": 0, "avg_price": 0.0,
                                                       "partial_fill": True, "uncertain": True}
        self.broker.get_net_qty.return_value = None
        for _ in range(3):
            self.rt._pending_exit_next_try = 0.0
            self.rt._execute_exit("SL", NOW)
        self.broker.place_market_order.assert_called_once()
        self.broker.place_catastrophe_sl.assert_not_called()
        self.broker.get_net_qty.return_value = 0  # the first SELL had filled
        self.rt._execute_exit("SL", NOW)
        self.assertIsNone(self.rt.strategy.position)
        self.broker.place_market_order.assert_called_once()

    def test_candle_exit_during_another_order_is_queued(self):
        self.rt._order_in_flight = True
        self.rt._request_exit("5m Close SL Hit", NOW)
        self.assertEqual(self.rt._pending_exit_reason, "5m Close SL Hit")

    def test_old_state_file_still_loads(self):
        pos = ActivePosition.from_saved({**{f: getattr(self.pos, f) for f in self.pos.__dataclass_fields__},
                                         "sl_orders": [], "catastrophe_sl_order_id": "OLD", "gone_field": 1})
        self.assertEqual(pos.sl_orders[0]["id"], "OLD")


class TestAdapterStops(unittest.TestCase):
    def adapter(self):
        a = SahiBrokerAdapter(BotConfig())
        a.api = MagicMock()
        a.api.get_order_detail.return_value = {"status": "Open"}
        return a

    def test_stop_is_split_at_the_freeze_quantity(self):
        a = self.adapter()
        a.api.place_order.side_effect = [{"order_ids": ["A"]}, {"order_ids": ["B"]}]
        out = a.place_catastrophe_sl(symbol="X", qty=1950, trigger_rs=112.0, freeze_qty=1755, lot_size=65)
        self.assertEqual([(o["id"], o["qty"]) for o in out], [("A", 1755), ("B", 195)])

    def test_failed_slice_reports_the_ones_that_are_working(self):
        a = self.adapter()
        a.api.place_order.side_effect = [{"order_ids": ["A"]}, TimeoutError("t")]
        with self.assertRaises(SLPlacementError) as ctx:
            a.place_catastrophe_sl(symbol="X", qty=1950, trigger_rs=112.0, freeze_qty=1755, lot_size=65)
        self.assertEqual([o["id"] for o in ctx.exception.placed], ["A"])

    def test_partial_filled_is_final(self):
        a = self.adapter()
        a.api.get_order_detail.return_value = {"status": "PartialFilled", "filled_qty": 65, "avg_price": 11000}
        res = a.cancel_and_confirm("S")
        self.assertEqual((res["confirmed"], res["filled_qty"], res["avg_price"]), (True, 65, 110.0))
        a.api.cancel_order.assert_not_called()

    def test_order_book_lists_only_working_sell_stops_on_the_symbol(self):
        a = self.adapter()
        row = {"order_id": "1", "symbol": "X", "txn_type": "S", "order_type": "SL-LMT", "status": "Open", "qty": 65,
               "filled_qty": 0, "trigger_price": 11200}
        a.api.get_order_list.return_value = {"orders": [
            row, {**row, "status": "Cancelled"}, {**row, "txn_type": "B"}, {**row, "symbol": "Y"}, {**row, "order_type": "LMT"}]}
        self.assertEqual(a.list_open_sl_orders("X"), [{"id": "1", "qty": 65, "trigger": 112.0}])
        a.api.get_order_list.side_effect = TimeoutError()
        self.assertIsNone(a.list_open_sl_orders("X"))


if __name__ == "__main__":
    unittest.main()
