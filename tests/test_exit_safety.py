import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

from app import BotRuntime
from config import BotConfig
from strategy import EMASniperStrategy, IST
from tests.test_strategy import make_candle

NOW = datetime(2026, 12, 11, 11, 0, tzinfo=IST)


def live_runtime(tmp: str, qty: int = 130) -> tuple[BotRuntime, MagicMock]:
    rt = BotRuntime(state_path=Path(tmp) / "state.json")
    rt.config = BotConfig(mode="LIVE", feed_source="SAHI", sahi_key_id="pk", sahi_secret="sk")
    rt.strategy = EMASniperStrategy(rt.config)
    rt.running = True
    broker = MagicMock()
    broker.list_open_sl_orders.return_value = []
    broker.get_net_qty.return_value = qty
    broker.get_quote_safe.return_value = {"ltp": 150.0}
    broker.place_catastrophe_sl.side_effect = lambda **kw: [{"id": "SL2", "qty": kw["qty"], "trigger": kw["trigger_rs"]}]
    rt.broker = broker
    rt._active_contract = {"symbol": "NIFTY_25950CE", "freeze_quantity": 1755, "lot_size": 65}
    pos = rt.strategy.open_position(
        option_type="CE", symbol="NIFTY_25950CE", instrument_id=555, strike=25950,
        qty=qty, lots=qty // 65, entry_option_price=160.0, signal_candle=make_candle(1, 25900, 25930, 25895, 25925),
        quality_score=100, now_ist=NOW, broker_order_id="BUY1",
    )
    pos.sl_orders = [{"id": "SL1", "qty": pos.qty, "trigger": 112.0}]
    pos.current_option_price = 150.0
    return rt, broker


class TestExitSafety(unittest.TestCase):
    def test_unconfirmed_sl_cancel_withholds_sell(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, broker = live_runtime(tmp)
            broker.cancel_and_confirm.return_value = {
                "confirmed": False, "status": "Open", "filled_qty": 0, "avg_price": 0.0,
            }
            self.assertIsNone(rt._execute_exit("5m Close SL Hit", NOW))
            broker.place_market_order.assert_not_called()
            self.assertIsNotNone(rt.strategy.position)
            self.assertEqual(rt._pending_exit_reason, "5m Close SL Hit")

    def test_partial_sell_keeps_remainder_and_retry_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, broker = live_runtime(tmp, qty=130)
            broker.cancel_and_confirm.return_value = {
                "confirmed": True, "status": "Cancelled", "filled_qty": 0, "avg_price": 0.0,
            }
            broker.place_market_order.side_effect = [
                {"order_ids": ["S1"], "filled_qty": 65, "avg_price": 150.0, "rejections": [], "partial_fill": True, "uncertain": False},
                {"order_ids": ["S2"], "filled_qty": 65, "avg_price": 140.0, "rejections": [], "partial_fill": False, "uncertain": False},
            ]
            self.assertIsNone(rt._execute_exit("Opposite 22/44 Crossover Reversal", NOW))
            self.assertEqual(rt.strategy.position.qty, 65)
            self.assertIsNotNone(rt._pending_exit_reason)

            rt._pending_exit_next_try = 0.0
            rt._maybe_retry_pending_exit(NOW)
            self.assertIsNone(rt.strategy.position)
            trade = rt.strategy.closed_trades[-1]
            self.assertEqual(trade.qty, 130)
            self.assertAlmostEqual(trade.exit_price, 145.0)
            from costs import rates_from_config, round_trip_charges
            charges = round_trip_charges(160.0, 145.0, 130, rates_from_config(rt.config))["total_rs"]
            self.assertGreater(charges, 40.0)
            self.assertAlmostEqual(trade.pnl_rs, (150 - 160) * 65 + (140 - 160) * 65 - charges, places=2)
            second_call = broker.place_market_order.call_args_list[1].kwargs
            self.assertEqual(second_call["qty"], 65)

    def test_uncertain_sell_reconciles_with_broker_net_qty(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, broker = live_runtime(tmp, qty=65)
            broker.cancel_and_confirm.return_value = {
                "confirmed": True, "status": "Cancelled", "filled_qty": 0, "avg_price": 0.0,
            }
            broker.place_market_order.return_value = {
                "order_ids": [], "filled_qty": 0, "avg_price": 0.0, "rejections": ["timeout"],
                "partial_fill": True, "uncertain": True,
            }
            broker.get_net_qty.return_value = 0  # broker shows we are flat: the SELL went through
            trade = rt._execute_exit("5m Close SL Hit", NOW)
            self.assertIsNotNone(trade)
            self.assertIsNone(rt.strategy.position)

            rt2, broker2 = live_runtime(tmp, qty=65)
            broker2.cancel_and_confirm.return_value = broker.cancel_and_confirm.return_value
            broker2.place_market_order.return_value = broker.place_market_order.return_value
            broker2.get_net_qty.return_value = None  # unknown: must not assume flat
            self.assertIsNone(rt2._execute_exit("5m Close SL Hit", NOW))
            self.assertIsNotNone(rt2.strategy.position)

    def test_halt_with_failed_exit_keeps_bot_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, broker = live_runtime(tmp, qty=65)
            broker.cancel_and_confirm.return_value = {
                "confirmed": True, "status": "Cancelled", "filled_qty": 0, "avg_price": 0.0,
            }
            broker.place_market_order.side_effect = RuntimeError("Order SELL did not fill: Rejected")
            rt.config.max_daily_loss_rs = 100.0
            rt._handle_option_tick(150.0, NOW)  # loss 650 > 100 -> halt + exit attempt fails
            self.assertIsNotNone(rt.strategy.halted_reason)
            self.assertTrue(rt.running)
            self.assertIsNotNone(rt.strategy.position)

    def test_stop_flat_refuses_while_exit_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, broker = live_runtime(tmp, qty=65)
            broker.cancel_and_confirm.return_value = {
                "confirmed": False, "status": "Open", "filled_qty": 0, "avg_price": 0.0,
            }
            ok, msg = rt.stop_flat()
            self.assertFalse(ok)
            self.assertTrue(rt.running)


if __name__ == "__main__":
    unittest.main()


class TestEntryReconciliation(unittest.TestCase):
    def _rt(self, tmp):
        rt = BotRuntime(state_path=Path(tmp) / "state.json")
        rt.config = BotConfig(mode="LIVE", feed_source="SAHI", sahi_key_id="pk", sahi_secret="sk")
        rt.strategy = EMASniperStrategy(rt.config)
        broker = MagicMock()
        broker.find_atm_option.return_value = {
            "id": 777, "symbol": "NIFTY_25950CE", "strike": 25950, "expiry_date": "16-12-2026",
            "lot_size": 65, "tick_size": 0.05, "freeze_quantity": 1755,
        }
        broker.get_quote_snapshot.return_value = {"ltp": 155.0, "spread_pct": 0.3, "bid": 154.9, "ask": 155.1}
        broker.get_buy_margin.return_value = {"required": 10000.0, "available": 50000.0}
        broker.place_catastrophe_sl.return_value = [{"id": "SL9", "qty": 65, "trigger": 108.5}]
        broker.list_open_sl_orders.return_value = []
        broker.get_quote_safe.return_value = {"ltp": 155.0}
        rt.broker = broker
        return rt, broker

    def test_buy_timeout_adopts_broker_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, broker = self._rt(tmp)
            broker.place_market_order.side_effect = TimeoutError("read timeout")
            broker.get_net_qty.return_value = 65
            rt._execute_entry("CE", make_candle(1, 25900, 25930, 25895, 25925), 100, NOW)
            self.assertIsNotNone(rt.strategy.position)
            self.assertEqual(rt.strategy.position.qty, 65)
            broker.place_catastrophe_sl.assert_called_once()

    def test_buy_timeout_with_unreadable_positions_halts_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, broker = self._rt(tmp)
            broker.place_market_order.side_effect = TimeoutError("read timeout")
            broker.get_net_qty.return_value = None
            rt._execute_entry("CE", make_candle(1, 25900, 25930, 25895, 25925), 100, NOW)
            self.assertIsNone(rt.strategy.position)
            self.assertIn("Unreconciled BUY", rt.strategy.halted_reason)
            ok, _ = rt.strategy.can_enter_new_trade(NOW)
            self.assertFalse(ok)


class TestCostsAndPaperFills(unittest.TestCase):
    def test_itemised_charges_match_hand_calculation(self):
        from costs import ChargeRates, round_trip_charges
        c = round_trip_charges(160.0, 170.0, 65, ChargeRates())
        buy, sell = 160 * 65, 170 * 65
        exch = (buy + sell) * 0.0003503
        sebi = (buy + sell) * 0.000001
        expected = 40 + sell * 0.0015 + exch + sebi + buy * 0.00003 + (40 + exch + sebi) * 0.18
        self.assertAlmostEqual(c["total_rs"], round(expected, 2), places=1)

    def test_paper_entry_pays_ask_and_exit_hits_bid_with_costs(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = BotRuntime(state_path=Path(tmp) / "state.json")
            rt.config = BotConfig(mode="PAPER", feed_source="SAHI", sahi_key_id="pk", sahi_secret="sk")
            rt.strategy = EMASniperStrategy(rt.config)
            broker = MagicMock()
            broker.find_atm_option.return_value = {
                "id": 777, "symbol": "NIFTY_25950CE", "strike": 25950, "expiry_date": "16-12-2026",
                "lot_size": 65, "tick_size": 0.05, "freeze_quantity": 1755,
            }
            broker.get_quote_snapshot.return_value = {"ltp": 155.0, "spread_pct": 0.26, "bid": 154.8, "ask": 155.2}
            rt.broker = broker
            rt._execute_entry("CE", make_candle(1, 25900, 25930, 25895, 25925), 100, NOW)
            pos = rt.strategy.position
            self.assertAlmostEqual(pos.entry_option_price, 155.2)
            self.assertAlmostEqual(pos.context["entry_slippage_vs_ltp"], 0.2)
            self.assertEqual(pos.context["entry_bid"], 154.8)
            self.assertGreater(pos.est_cost_rs, 0)
            broker.place_market_order.assert_not_called()

            broker.get_quote_safe.return_value = {"ltp": 170.0, "bid": 169.7, "ask": 170.3}
            pos.current_option_price = 170.0
            trade = rt._execute_exit("Opposite 22/44 Crossover Reversal", NOW)
            self.assertAlmostEqual(trade.exit_price, 169.7)
            self.assertLess(trade.pnl_rs, (169.7 - 155.2) * 65)
            self.assertEqual(rt._last_closed_context["exit_fill_source"], "PAPER_BID")


class TestCatastropheSlPolling(unittest.TestCase):
    def test_broker_sl_fill_closes_position_without_selling(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, broker = live_runtime(tmp, qty=65)
            broker.get_order_detail_safe.return_value = {"status": "Completed", "filled_qty": 65, "avg_price": 11200}
            rt._poll_catastrophe_sl(NOW, min_interval_sec=0)
            self.assertIsNone(rt.strategy.position)
            self.assertAlmostEqual(rt.strategy.closed_trades[-1].exit_price, 112.0)
            broker.place_market_order.assert_not_called()

    def test_rejected_sl_is_reported_and_cleared(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, broker = live_runtime(tmp, qty=65)
            broker.get_order_detail_safe.return_value = {"status": "Rejected", "filled_qty": 0}
            rt._poll_catastrophe_sl(NOW, min_interval_sec=0)
            self.assertIsNotNone(rt.strategy.position)
            self.assertEqual(rt.strategy.position.sl_orders, [])
            self.assertTrue(any("no broker-side SL" in e["message"] for e in rt.events))


class TestSpreadFailClosed(unittest.TestCase):
    def test_live_entry_skips_when_spread_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, broker = TestEntryReconciliation()._rt(tmp)
            broker.get_quote_snapshot.return_value = {"ltp": 155.0, "spread_pct": None, "bid": None, "ask": None}
            rt._execute_entry("CE", make_candle(1, 25900, 25930, 25895, 25925), 100, NOW)
            self.assertIsNone(rt.strategy.position)
            broker.place_market_order.assert_not_called()
