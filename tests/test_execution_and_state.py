import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app import BotRuntime, app, runtime
from config import BotConfig
from sahi_client import SahiBrokerAdapter
from strategy import Candle, CandleAggregator, EMASniperStrategy, IST
from tests.test_strategy import make_candle


class TestExecutionAndState(unittest.TestCase):
    def test_state_persistence_restores_and_rolls_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "bot_state.json"
            rt = BotRuntime(state_path=state_file)
            now = datetime.now(IST).replace(hour=10, minute=30, second=0, microsecond=0)
            sig = make_candle(1, 25900, 25930, 25895, 25925)
            rt.strategy.open_position(
                option_type="CE", symbol="NIFTY_25950CE", instrument_id=12345, strike=25950,
                qty=65, lots=1, entry_option_price=160.0, signal_candle=sig, quality_score=100,
                now_ist=now, broker_order_id="ORD1",
            )
            rt.strategy.close_position(140.0, "5m Close SL Hit", now)
            rt._save_state()

            rt2 = BotRuntime(state_path=state_file)
            self.assertEqual(len(rt2.strategy.closed_trades), 1)
            self.assertEqual(rt2.strategy.day_losses, 1)
            self.assertAlmostEqual(rt2.strategy.realized_pnl_rs, -1300.0)

            next_day = now + timedelta(days=1)
            rt2._rollover_session_if_needed(next_day)
            self.assertEqual(len(rt2.strategy.closed_trades), 0)
            self.assertEqual(rt2.strategy.day_losses, 0)
            self.assertEqual(rt2.strategy.realized_pnl_rs, 0.0)
            self.assertIsNone(rt2.strategy.halted_reason)

    def test_live_exit_avoids_double_sell_if_catastrophe_sl_filled(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = BotRuntime(state_path=Path(tmp) / "state.json")
            rt.config = BotConfig(mode="LIVE", feed_source="SAHI", sahi_key_id="pk", sahi_secret="sk")
            rt.strategy = EMASniperStrategy(rt.config)
            broker = MagicMock()
            broker.cancel_and_confirm.return_value = {
                "confirmed": True, "status": "Completed", "filled_qty": 65, "avg_price": 112.0,
            }
            rt.broker = broker

            now = datetime(2026, 12, 11, 11, 0, tzinfo=IST)
            sig = make_candle(1, 25900, 25930, 25895, 25925)
            pos = rt.strategy.open_position(
                option_type="CE", symbol="NIFTY_25950CE", instrument_id=555, strike=25950,
                qty=65, lots=1, entry_option_price=160.0, signal_candle=sig, quality_score=100,
                now_ist=now, broker_order_id="BUY1",
            )
            pos.sl_orders = [{"id": "SL1", "qty": pos.qty, "trigger": 112.0}]

            trade = rt._execute_exit("5m Close SL Hit", now)
            self.assertIsNotNone(trade)
            self.assertAlmostEqual(trade.exit_price, 112.0)
            broker.place_market_order.assert_not_called()
            broker.unsubscribe_extra.assert_called_once_with([555])

    def test_live_entry_keeps_position_if_catastrophe_sl_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = BotRuntime(state_path=Path(tmp) / "state.json")
            rt.config = BotConfig(mode="LIVE", feed_source="SAHI", sahi_key_id="pk", sahi_secret="sk")
            rt.strategy = EMASniperStrategy(rt.config)
            broker = MagicMock()
            broker.find_atm_option.return_value = {
                "id": 777, "symbol": "NIFTY_25950CE", "strike": 25950,
                "lot_size": 65, "tick_size": 0.05, "freeze_quantity": 1800,
            }
            broker.get_quote_snapshot.return_value = {"ltp": 155.0, "spread_pct": 0.3}
            broker.place_market_order.return_value = {
                "order_ids": ["BUY777"], "filled_qty": 65, "avg_price": 156.0, "rejections": [], "partial_fill": False,
            }
            broker.place_catastrophe_sl.side_effect = RuntimeError("SL rejected")
            broker.get_buy_margin.return_value = None
            broker.list_open_sl_orders.return_value = []
            broker.get_quote_safe.return_value = {"ltp": 155.0}
            rt.broker = broker

            now = datetime(2026, 12, 11, 10, 30, tzinfo=IST)
            sig = make_candle(1, 25900, 25930, 25895, 25925)
            rt._execute_entry("CE", sig, 100, now)

            self.assertIsNotNone(rt.strategy.position)
            self.assertEqual(rt.strategy.position.broker_order_id, "BUY777")
            self.assertAlmostEqual(rt.strategy.position.entry_option_price, 156.0)
            self.assertTrue(any("Catastrophe SL placement failed" in e["message"] for e in rt.events))

    def test_live_entry_skips_high_spread_quote(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = BotRuntime(state_path=Path(tmp) / "state.json")
            rt.config = BotConfig(
                mode="LIVE", feed_source="SAHI", sahi_key_id="pk", sahi_secret="sk", max_spread_pct=1.0,
            )
            rt.strategy = EMASniperStrategy(rt.config)
            broker = MagicMock()
            broker.find_atm_option.return_value = {
                "id": 888, "symbol": "NIFTY_25950CE", "strike": 25950,
                "lot_size": 65, "tick_size": 0.05, "freeze_quantity": 1800,
            }
            broker.get_quote_snapshot.return_value = {"ltp": 155.0, "spread_pct": 2.4}
            rt.broker = broker

            now = datetime(2026, 12, 11, 10, 30, tzinfo=IST)
            rt._execute_entry("CE", make_candle(1, 25900, 25930, 25895, 25925), 100, now)

            self.assertIsNone(rt.strategy.position)
            broker.place_market_order.assert_not_called()
            self.assertTrue(any("bid-ask spread" in e["message"] for e in rt.events))

    def test_broker_timeout_cancels_open_order_and_paise_scaling(self):
        adapter = SahiBrokerAdapter(BotConfig())
        mock_api = MagicMock()
        # Explicit paise scaling on < 1000 INR instrument (e.g. ₹160 option = 16000 paise) + dedup
        mock_api.get_candle_history.return_value = [
            [1765425000000, 16000, 16500, 15800, 16200, 100],
            [1765425000000, 16000, 16500, 15800, 16200, 100],
        ]
        adapter.api = mock_api
        candles = adapter.fetch_historical_candles(999, days=1, is_paise=True)
        self.assertEqual(len(candles), 1)
        self.assertAlmostEqual(candles[0].close, 162.0)

        mock_api.place_order.return_value = {"order_ids": ["ORD_TIMEOUT"]}
        mock_api.get_order_detail.side_effect = [
            {"status": "Open", "filled_qty": 0, "avg_price": 0},
            {"status": "Cancelled", "filled_qty": 0, "avg_price": 0, "rejection_reason": "timeout"},
        ]
        with patch.object(adapter, "_wait_for_terminal_status", side_effect=[
            {"status": "Open", "filled_qty": 0, "avg_price": 0},
            {"status": "Cancelled", "filled_qty": 0, "avg_price": 0, "rejection_reason": "timeout"},
        ]):
            with self.assertRaises(RuntimeError):
                adapter.place_market_order(symbol="NIFTY_TEST", side="BUY", qty=65)
            mock_api.cancel_order.assert_called_once_with("ORD_TIMEOUT")

    def test_cooldown_max_losses_midday_dedup_and_validation(self):
        cfg = BotConfig(
            cooldown_bars_after_loss=6,
            max_losses_per_day=2,
            enable_midday_skip=True,
            midday_skip_start_ist="13:00",
            midday_skip_end_ist="13:59",
        )
        strat = EMASniperStrategy(cfg)
        bars = [make_candle(i, 25800 + i, 25805 + i, 25795 + i, 25802 + i) for i in range(50)]
        strat.load_history(bars)
        # Duplicate timestamp ignored
        dup = strat.on_candle_close(bars[-1])
        self.assertEqual(dup["entry_decision"].action, "WAIT")

        now_1330 = datetime(2026, 12, 11, 13, 30, tzinfo=IST)
        ok, why = strat.can_enter_new_trade(now_1330)
        self.assertFalse(ok)
        self.assertIn("Midday", why)

        now_1030 = datetime(2026, 12, 11, 10, 30, tzinfo=IST)
        strat.open_position(
            option_type="CE", symbol="NIFTY_CE", instrument_id=1, strike=25850,
            qty=65, lots=1, entry_option_price=160.0, signal_candle=bars[-1], quality_score=100, now_ist=now_1030,
        )
        strat.close_position(140.0, "5m Close SL Hit", now_1030)
        ok, why = strat.can_enter_new_trade(now_1030)
        self.assertFalse(ok)
        self.assertIn("cooldown", why)

        # Advance 7 bars to clear cooldown, then hit 2nd loss
        for k in range(50, 57):
            strat.on_candle_close(make_candle(k, 25850, 25855, 25845, 25852))
        strat.open_position(
            option_type="CE", symbol="NIFTY_CE", instrument_id=1, strike=25850,
            qty=65, lots=1, entry_option_price=160.0, signal_candle=bars[-1], quality_score=100, now_ist=now_1030,
        )
        strat.close_position(145.0, "5m Close SL Hit", now_1030)
        for k in range(57, 64):
            strat.on_candle_close(make_candle(k, 25850, 25855, 25845, 25852))
        ok, why = strat.can_enter_new_trade(now_1030)
        self.assertFalse(ok)
        self.assertIn("Max losses/day", why)

        # Aggregator wall-clock flush
        agg = CandleAggregator(5)
        t0 = 1765425000000
        agg.on_tick(25800.0, t0 + 1000)
        self.assertIsNone(agg.flush_if_elapsed(t0 + 299_000))
        self.assertIsNone(agg.flush_if_elapsed(t0 + 301_000))  # 2 s close grace for late ticks
        flushed = agg.flush_if_elapsed(t0 + 302_000)
        self.assertIsNotNone(flushed)

        # Config validation rejects inverted ranges and invalid HH:MM
        bad = BotConfig(min_candle_range_pts=80.0, max_candle_range_pts=40.0, entry_start_ist="99:99")
        errs = bad.validate()
        self.assertTrue(any("Min candle range" in e for e in errs))
        self.assertTrue(any("entry_start_ist" in e for e in errs))

    def test_sahi_best_buys_sells_spread_and_preopen_tick_guard(self):
        adapter = SahiBrokerAdapter(BotConfig())
        mock_api = MagicMock()
        mock_api.get_quotes.return_value = {
            "data": {
                "2101944": {
                    "last_trade_price": 16500,
                    "best_buys": [{"price": 16400, "qty": 65, "num_orders": 1}],
                    "best_sells": [{"price": 16600, "qty": 65, "num_orders": 1}],
                }
            }
        }
        adapter.api = mock_api
        snap = adapter.get_quote_snapshot(2101944)
        self.assertAlmostEqual(snap["ltp"], 165.0)
        self.assertAlmostEqual(snap["spread_pct"], (2.0 / 165.0) * 100.0, places=4)

        with tempfile.TemporaryDirectory() as tmp:
            rt = BotRuntime(state_path=Path(tmp) / "state.json")
            rt.config = BotConfig(mode="PAPER", feed_source="SAHI", sahi_key_id="pk", sahi_secret="sk")
            rt.strategy = EMASniperStrategy(rt.config)
            today_preopen = datetime.now(IST).replace(hour=9, minute=5, second=0, microsecond=0)
            yesterday = today_preopen.replace(hour=15, minute=20) - timedelta(days=1)
            rt._handle_spot_tick(25900.0, int(today_preopen.timestamp() * 1000), today_preopen)
            rt._handle_spot_tick(25880.0, int(yesterday.timestamp() * 1000), yesterday)
            self.assertIsNone(rt.aggregator.current)

    def test_state_isolation_by_feed_and_lifespan_autostart_paper(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            today = datetime.now(IST).strftime("%Y-%m-%d")
            state_file.write_text(
                json.dumps({
                    "date_ist": today,
                    "mode": "PAPER",
                    "feed_source": "SIMULATOR",
                    "realized_pnl_rs": -2500.0,
                    "trade_counter": 2,
                    "day_losses": 2,
                    "closed_trades": [],
                }),
                encoding="utf-8",
            )
            rt_sahi = BotRuntime(state_path=state_file)
            rt_sahi.config.feed_source = "SAHI"
            rt_sahi.strategy = EMASniperStrategy(rt_sahi.config)
            rt_sahi._load_persisted_state()
            self.assertEqual(rt_sahi.strategy.realized_pnl_rs, 0.0)
            self.assertEqual(rt_sahi.strategy.day_losses, 0)

        prev_cfg = runtime.config
        try:
            runtime.config = BotConfig(mode="PAPER", feed_source="SIMULATOR")
            with patch.dict(os.environ, {"AUTO_START_PAPER": "true"}):
                with TestClient(app, client=("127.0.0.1", 50000)) as client:
                    res = client.get("/api/state")
                    self.assertEqual(res.status_code, 200)
                    data = res.json()
                    self.assertTrue(data["running"])
                    self.assertEqual(data["config"]["mode"], "PAPER")
            self.assertFalse(runtime.running)
        finally:
            runtime.config = prev_cfg


if __name__ == "__main__":
    unittest.main()
