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
    rt.broker = broker
    rt._active_contract = {"symbol": "NIFTY_25950CE", "freeze_quantity": 1755, "lot_size": 65}
    pos = rt.strategy.open_position(
        option_type="CE", symbol="NIFTY_25950CE", instrument_id=555, strike=25950,
        qty=qty, lots=qty // 65, entry_option_price=160.0, signal_candle=make_candle(1, 25900, 25930, 25895, 25925),
        quality_score=100, now_ist=NOW, broker_order_id="BUY1",
    )
    pos.catastrophe_sl_order_id = "SL1"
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
            self.assertAlmostEqual(trade.pnl_rs, (150 - 160) * 65 + (140 - 160) * 65)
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
        broker.place_catastrophe_sl.return_value = "SL9"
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
