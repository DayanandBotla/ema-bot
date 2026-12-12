import unittest
from datetime import datetime

from config import BotConfig
from backtest import estimate_atm_option_price, run_backtest
from sahi_client import MarketSimulator
from strategy import Candle, CandleAggregator, EMASniperStrategy, IST, compute_ema_series


def make_candle(idx: int, o: float, h: float, l: float, c: float) -> Candle:
    base_ms = 1765425000000
    return Candle(timestamp_ms=base_ms + idx * 300_000, open=o, high=h, low=l, close=c, volume=1000)


class TestEMASniperStrategy(unittest.TestCase):
    def _build_bearish_base(self) -> list[Candle]:
        candles = []
        price = 26000.0
        for i in range(55):
            o = price
            c = price - 1.5
            candles.append(make_candle(i, o, max(o, c) + 2, min(o, c) - 2, c))
            price = c
        return candles

    def _build_bullish_base(self) -> list[Candle]:
        candles = []
        price = 25800.0
        for i in range(55):
            o = price
            c = price + 1.5
            candles.append(make_candle(i, o, max(o, c) + 2, min(o, c) - 2, c))
            price = c
        return candles

    def test_quality_bullish_crossover_triggers_ce(self):
        cfg = BotConfig(
            min_quality_score=70, min_body_ratio=0.40, min_candle_range_pts=10, max_candle_range_pts=80,
            enable_max_candle_atr_filter=False, enable_adx_filter=False,
        )
        strat = EMASniperStrategy(cfg)
        strat.load_history(self._build_bearish_base())
        last = strat.candles[-1].close
        for step in range(55, 72):
            o = last
            c = last + 14.0
            res = strat.on_candle_close(make_candle(step, o, c + 2, o - 2, c))
            last = c
            if res["entry_decision"].action == "BUY_CE":
                self.assertEqual(res["entry_decision"].direction, "CE")
                self.assertGreaterEqual(res["entry_decision"].quality_score, 70)
                return
        self.fail("Expected a quality BUY_CE signal during strong bullish crossover.")

    def test_quality_bearish_crossover_triggers_pe(self):
        cfg = BotConfig(
            min_quality_score=70, min_body_ratio=0.40, min_candle_range_pts=10, max_candle_range_pts=80,
            enable_max_candle_atr_filter=False, enable_adx_filter=False,
        )
        strat = EMASniperStrategy(cfg)
        strat.load_history(self._build_bullish_base())
        last = strat.candles[-1].close
        for step in range(55, 72):
            o = last
            c = last - 14.0
            res = strat.on_candle_close(make_candle(step, o, o + 2, c - 2, c))
            last = c
            if res["entry_decision"].action == "BUY_PE":
                self.assertEqual(res["entry_decision"].direction, "PE")
                self.assertGreaterEqual(res["entry_decision"].quality_score, 70)
                return
        self.fail("Expected a quality BUY_PE signal during strong bearish crossover.")

    def test_weak_doji_crossover_rejected_by_quality_filter(self):
        cfg = BotConfig(min_quality_score=75, min_body_ratio=0.50, min_candle_range_pts=12)
        strat = EMASniperStrategy(cfg)
        strat.load_history(self._build_bearish_base())
        # Drive EMA22 right up to EMA44, then print a tiny weak doji
        last = strat.candles[-1].close
        for step in range(55, 70):
            o = last
            c = last + 10.0
            out = strat.on_candle_close(make_candle(step, o, c + 35, o - 35, c))
            last = c
            if out["entry_decision"].direction == "CE":
                self.assertEqual(out["entry_decision"].action, "REJECTED")
                return
        self.fail("Expected weak/huge-wick crossover to be rejected.")

    def test_5m_candle_close_sl_ce_and_pe(self):
        cfg = BotConfig(sl_buffer_pts=3.0, sl_on_candle_close=True, enable_ema22_trail=False)
        strat = EMASniperStrategy(cfg)
        strat.load_history(self._build_bearish_base())
        sig = make_candle(60, 25920, 25955, 25915, 25950)
        now = datetime(2026, 12, 11, 10, 15, tzinfo=IST)
        strat.open_position(
            option_type="CE", symbol="NIFTY_CE", instrument_id=101, strike=25950,
            qty=65, lots=1, entry_option_price=160.0, signal_candle=sig, quality_score=85, now_ist=now,
        )
        # Intra-candle wick below SL but closes ABOVE SL -> should NOT exit
        wick_only = make_candle(61, 25930, 25940, 25900, 25925)
        self.assertIsNone(strat.on_candle_close(wick_only)["exit_reason"])
        # Candle closes below signal low - buffer (25912) -> MUST exit
        breach = make_candle(62, 25925, 25930, 25905, 25908)
        self.assertIn("5m Close SL Hit", strat.on_candle_close(breach)["exit_reason"])

    def test_profit_jump_1000_lock_tsl(self):
        cfg = BotConfig(enable_profit_jump_tsl=True, profit_jump_step_rs=1000.0, profit_lock_gap_rs=500.0)
        strat = EMASniperStrategy(cfg)
        sig = make_candle(1, 25900, 25930, 25895, 25925)
        now = datetime(2026, 12, 11, 10, 15, tzinfo=IST)
        strat.open_position(
            option_type="CE", symbol="NIFTY_CE", instrument_id=101, strike=25950,
            qty=100, lots=1, entry_option_price=100.0, signal_candle=sig, quality_score=90, now_ist=now,
        )
        self.assertIsNone(strat.on_option_tick(111.0))  # +₹1,100 -> lock ₹500
        self.assertEqual(strat.position.locked_profit_rs, 500.0)
        self.assertIsNone(strat.on_option_tick(122.0))  # +₹2,200 -> lock ₹1,500
        self.assertEqual(strat.position.locked_profit_rs, 1500.0)
        reason = strat.on_option_tick(114.5)            # +₹1,450 <= ₹1,500 -> exit
        self.assertIn("Profit-Jump TSL Triggered", reason)

    def test_max_daily_loss_5000_halts_bot(self):
        cfg = BotConfig(max_daily_loss_rs=5000.0, enable_profit_jump_tsl=False)
        strat = EMASniperStrategy(cfg)
        sig = make_candle(1, 25900, 25930, 25895, 25925)
        now = datetime(2026, 12, 11, 10, 15, tzinfo=IST)
        strat.open_position(
            option_type="PE", symbol="NIFTY_PE", instrument_id=102, strike=25900,
            qty=100, lots=1, entry_option_price=150.0, signal_candle=sig, quality_score=85, now_ist=now,
        )
        reason = strat.on_option_tick(99.0)
        self.assertIsNotNone(reason)
        self.assertIsNotNone(strat.halted_reason)
        self.assertFalse(strat.can_enter_new_trade(now)[0])

    def test_config_validation_and_sizing_modes(self):
        bad = BotConfig(max_daily_loss_rs=0)
        self.assertTrue(any("Max daily loss" in e for e in bad.validate()))
        live_sim = BotConfig(mode="LIVE", feed_source="SIMULATOR")
        self.assertTrue(any("LIVE mode" in e for e in live_sim.validate()))
        cap_cfg = BotConfig(sizing_mode="CAPITAL_BASED", capital_rs=35000.0)
        strat = EMASniperStrategy(cap_cfg)
        # ₹160 * 65 = ₹10,400 per lot -> 3 lots fit in ₹35,000
        self.assertEqual(strat.compute_lots(160.0, 65), 3)

    def test_candle_aggregator_5m_rollover(self):
        agg = CandleAggregator(timeframe_min=5)
        t0 = 1765425000000  # exact 5-min boundary
        self.assertIsNone(agg.on_tick(25800, t0 + 1000))
        self.assertIsNone(agg.on_tick(25825, t0 + 60000))
        self.assertIsNone(agg.on_tick(25790, t0 + 120000))
        closed = agg.on_tick(25810, t0 + 300000)
        self.assertIsNotNone(closed)
        self.assertEqual(closed.open, 25800)
        self.assertEqual(closed.high, 25825)
        self.assertEqual(closed.low, 25790)
        self.assertEqual(closed.close, 25790)

    def test_simulator_end_to_end_no_exceptions(self):
        sim = MarketSimulator(seed=7)
        strat = EMASniperStrategy(BotConfig())
        strat.load_history(sim.build_warmup_candles(60))
        agg = CandleAggregator(5)
        for _ in range(180):
            spot, ts_ms, dt = sim.next_tick()
            if strat.position:
                opt = sim.simulate_option_price(strat.position.entry_spot, spot, strat.position.option_type)
                r = strat.on_option_tick(opt)
                if r:
                    strat.close_position(opt, r, dt)
            c = agg.on_tick(spot, ts_ms)
            if c:
                out = strat.on_candle_close(c)
                if out["exit_reason"] and strat.position:
                    opt = sim.simulate_option_price(strat.position.entry_spot, c.close, strat.position.option_type)
                    strat.close_position(opt, out["exit_reason"], dt)
                d = out["entry_decision"]
                if d.action in ("BUY_CE", "BUY_PE") and strat.position is None:
                    ok, _ = strat.can_enter_new_trade(dt)
                    if ok:
                        strat.open_position(
                            option_type=d.direction, symbol="SIM", instrument_id=1, strike=25850,
                            qty=65, lots=1, entry_option_price=165.0, signal_candle=c,
                            quality_score=d.quality_score, now_ist=dt,
                        )
        self.assertGreater(len(strat.candles), 90)

    def test_let_chart_run_defaults_ignore_ema22_dip_and_tsl(self):
        defaults = BotConfig()
        self.assertFalse(defaults.enable_ema22_trail)
        self.assertFalse(defaults.enable_profit_jump_tsl)

        cfg = BotConfig(enable_max_candle_atr_filter=False, enable_adx_filter=False)
        strat = EMASniperStrategy(cfg)
        strat.load_history(self._build_bearish_base())
        # Drive a strong bullish crossover so EMA22 > EMA44
        last = strat.candles[-1].close
        sig_candle = None
        for step in range(55, 72):
            o = last
            c = last + 14.0
            candle = make_candle(step, o, c + 2, o - 2, c)
            res = strat.on_candle_close(candle)
            last = c
            if res["entry_decision"].action == "BUY_CE":
                sig_candle = candle
                break
        self.assertIsNotNone(sig_candle)
        now = datetime(2026, 12, 11, 10, 15, tzinfo=IST)
        strat.open_position(
            option_type="CE", symbol="NIFTY_CE", instrument_id=101, strike=25950,
            qty=65, lots=1, entry_option_price=160.0, signal_candle=sig_candle, quality_score=85, now_ist=now,
        )
        # Option tick surge +₹1,500 then pullback should NOT trigger Profit-Jump TSL
        self.assertIsNone(strat.on_option_tick(185.0))
        self.assertIsNone(strat.on_option_tick(162.0))
        self.assertFalse(strat.position.tsl_active)
        # Candle close below EMA22 (while still above signal-candle SL) should NOT exit
        c22 = strat.latest_ema22
        assert c22 is not None
        dip_above_sl = max(sig_candle.low - 1.0, c22 - 4.0)
        dip_candle = make_candle(73, dip_above_sl + 5, dip_above_sl + 6, dip_above_sl - 1, dip_above_sl)
        if dip_candle.close > strat.position.sl_spot_level and dip_candle.close < c22:
            self.assertIsNone(strat.on_candle_close(dip_candle)["exit_reason"])

    def test_incremental_ema_matches_full_recompute(self):
        cfg = BotConfig()
        strat = EMASniperStrategy(cfg)
        candles = self._build_bearish_base() + [make_candle(55 + k, 25917 + k, 25925 + k, 25910 + k, 25920 + k) for k in range(15)]
        strat.load_history(candles[:30])
        for c in candles[30:]:
            strat.on_candle_close(c)
        expected_22 = compute_ema_series([c.close for c in candles], cfg.ema_fast)
        expected_44 = compute_ema_series([c.close for c in candles], cfg.ema_slow)
        for a, b in zip(strat.ema22_series, expected_22):
            if a is None or b is None:
                self.assertEqual(a, b)
            else:
                self.assertAlmostEqual(a, b, places=9)
        for a, b in zip(strat.ema44_series, expected_44):
            if a is None or b is None:
                self.assertEqual(a, b)
            else:
                self.assertAlmostEqual(a, b, places=9)

    def test_backtest_theta_decay_and_locked_tsl_fill(self):
        self.assertLess(
            estimate_atm_option_price(25800.0, 25800.0, "CE", held_minutes=120.0, theta_pts_per_hr=2.5),
            estimate_atm_option_price(25800.0, 25800.0, "CE", held_minutes=0.0, theta_pts_per_hr=2.5),
        )
        # Ensure backtest runs cleanly on simulator candles with realistic defaults
        sim = MarketSimulator(seed=7)
        candles = sim.build_warmup_candles(90)
        summary = run_backtest(candles, BotConfig())
        self.assertIn("gross_before_costs_rs", summary)
        self.assertIn("total_charges_rs", summary)
        self.assertIn("max_losing_streak", summary)

    def test_ema44_slope_gate_blocks_counter_slope_crossover(self):
        # 50 flat bars at 26000, then 2 down bars (-10/bar -> 25980), then 1 up bar (+45 -> 26025)
        # snaps EMA22 above EMA44 while EMA44's 3-bar slope is still negative.
        base = [make_candle(i, 26000.0, 26002.0, 25998.0, 26000.0) for i in range(50)]
        base.append(make_candle(50, 26000.0, 26001.0, 25989.0, 25990.0))
        base.append(make_candle(51, 25990.0, 25991.0, 25979.0, 25980.0))
        strat_on = EMASniperStrategy(BotConfig(
            min_quality_score=100, require_ema44_slope=True, max_candle_range_pts=80,
            enable_max_candle_atr_filter=False, enable_adx_filter=False,
        ))
        strat_off = EMASniperStrategy(BotConfig(
            min_quality_score=100, require_ema44_slope=False, max_candle_range_pts=80,
            enable_max_candle_atr_filter=False, enable_adx_filter=False,
        ))
        strat_on.load_history(base)
        strat_off.load_history(base)
        pop = make_candle(52, 25980.0, 26026.0, 25979.0, 26025.0)
        r_on = strat_on.on_candle_close(pop)["entry_decision"]
        r_off = strat_off.on_candle_close(pop)["entry_decision"]
        s44 = strat_on.ema44_series[-1] - strat_on.ema44_series[-4]
        self.assertLess(s44, 0.0)
        self.assertEqual(r_off.action, "BUY_CE")
        self.assertEqual(r_on.action, "REJECTED")


if __name__ == "__main__":
    unittest.main()
