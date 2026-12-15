"""No-chase cap and follow-up entries after a crossover (confirmation window, pullback, breakout)."""
import io
import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from config import BotConfig
from strategy import EMASniperStrategy
import tests.test_strategy as base_tests
from tests.test_phase2_filters import BASE, first_ce_signal
from tests.test_strategy import make_candle


class TestNoChaseCap(unittest.TestCase):
    def test_logged_off_by_default_and_blocks_when_enabled(self):
        _, d = first_ce_signal(BASE)
        self.assertEqual(d.action, "BUY_CE")
        nc = d.features["shadow_filters"]["no_chase"]
        self.assertFalse(nc["enforced"])
        # 17 bars of +14 pts leave the close far above EMA22
        self.assertTrue(nc["would_block"])

        _, d2 = first_ce_signal(replace(BASE, enable_no_chase_cap=True))
        self.assertEqual(d2.action, "REJECTED")
        self.assertIn("No-chase cap", d2.reason)
        _, d3 = first_ce_signal(replace(BASE, enable_no_chase_cap=True, max_chase_atr=50.0))
        self.assertEqual(d3.action, "BUY_CE")

    def test_close_on_wrong_side_of_ema22_is_not_a_chase(self):
        strat = EMASniperStrategy(BASE)
        strat.load_history(base_tests.TestEMASniperStrategy()._build_bearish_base())
        c = strat.candles[-1]
        out = strat._shadow_filters(c, "CE", c.close + 30, c.close + 40, 10.0, 1.0, 20.0, True)
        self.assertFalse(out["no_chase"]["would_block"])

    def test_validation(self):
        self.assertTrue(any("chase" in e for e in replace(BotConfig(), max_chase_atr=0).validate()))


# ---------------------------------------------------------------- follow-up window helpers

STRICT = replace(BASE, min_quality_score=100)


class Driver:
    """Feeds bars after the bearish base used across the strategy tests (bar 55 onward)."""

    def __init__(self, cfg: BotConfig):
        self.s = EMASniperStrategy(cfg)
        self.s.load_history(base_tests.TestEMASniperStrategy()._build_bearish_base())
        self.last = self.s.candles[-1].close
        self.i = 55

    def bar(self, o, h, l, c):
        d = self.s.on_candle_close(make_candle(self.i, o, h, l, c))["entry_decision"]
        self.i += 1
        self.last = c
        return d

    def up(self, body, wick):
        o = self.last
        return self.bar(o, o + body + wick, o - wick, o + body)

    def weak_ce_cross(self):
        """Doji-like up bars (body 6 of range 26 = 23%) until EMA22 crosses above EMA44: rejected on body."""
        for _ in range(40):
            d = self.up(6, 10)
            if d.direction is not None:
                assert d.direction == "CE" and d.action == "REJECTED", d.reason
                return d
        raise AssertionError("no cross")


def rules(d):
    return d.features["followup"]["rules"]


class TestEntryWindow(unittest.TestCase):
    def test_rejected_cross_arms_window_and_logs_every_bar(self):
        dr = Driver(STRICT)
        dr.weak_ce_cross()
        self.assertIsNotNone(dr.s.entry_window)
        d = dr.up(20, 2)  # strong bar: passes every gate, spread widening
        self.assertEqual(d.action, "WAIT")  # rule is off: shadow only
        self.assertEqual(d.entry_rule, "window")
        r = rules(d)["confirm"]
        self.assertTrue(r["would_enter"] and r["first"] and not r["enabled"])
        self.assertEqual(d.features["followup"]["bar"], 1)
        d2 = dr.up(20, 2)
        self.assertFalse(rules(d2)["confirm"]["first"])  # first trigger is recorded once per window
        self.assertEqual(d2.features["followup"]["window"]["first_trigger_bar"]["confirm"], 1)

    def test_window_expires_after_n_bars(self):
        dr = Driver(replace(STRICT, followup_window_bars=3))
        dr.weak_ce_cross()
        for k in (1, 2, 3):
            d = dr.up(6, 10)
            self.assertEqual(d.features["followup"]["bar"], k)
        self.assertEqual(d.features["followup"]["status"], "expired")
        self.assertIsNone(dr.s.entry_window)
        self.assertNotIn("followup", dr.up(6, 10).features)

    def test_enabled_confirm_enters_with_trigger_bar_stop(self):
        dr = Driver(replace(STRICT, enable_confirm_window_entry=True))
        dr.weak_ce_cross()
        d = dr.up(6, 10)  # still weak: no entry
        self.assertEqual(d.action, "WAIT")
        o = dr.last
        d = dr.bar(o, o + 22, o - 2, o + 20)
        self.assertEqual(d.action, "BUY_CE")
        self.assertEqual(d.entry_rule, "confirm")
        self.assertAlmostEqual(d.sl_level, o - 2 - STRICT.sl_buffer_pts)
        self.assertEqual(dr.s.planned_sl_pts("CE", d.candle, d.sl_level), 20 + 2 + STRICT.sl_buffer_pts)

    def test_confirm_needs_widening_spread(self):
        dr = Driver(replace(STRICT, enable_confirm_window_entry=True))
        dr.weak_ce_cross()
        dr.s.entry_window.last_spread = 1e9  # force "not widening"
        d = dr.up(20, 2)
        self.assertEqual(d.action, "WAIT")
        self.assertFalse(rules(d)["confirm"]["triggered"])

    def test_opposite_cross_replaces_window(self):
        dr = Driver(STRICT)
        dr.weak_ce_cross()
        for _ in range(30):
            o = dr.last
            d = dr.bar(o, o + 10, o - 16, o - 6)
            if d.direction == "PE":
                break
        self.assertEqual(d.direction, "PE")
        self.assertEqual(dr.s.entry_window.direction, "PE")

    def test_new_session_cancels_window(self):
        dr = Driver(STRICT)
        dr.weak_ce_cross()
        dr.i += 288  # next calendar day
        d = dr.up(20, 2)
        self.assertEqual(d.features["followup"]["status"], "cancelled: new session")
        self.assertIsNone(dr.s.entry_window)

    def test_opening_a_position_clears_window_and_window_skips_while_in_position(self):
        dr = Driver(STRICT)
        d = dr.weak_ce_cross()
        dr.s.open_position(option_type="CE", symbol="X", instrument_id=1, strike=26000, qty=65, lots=1,
                           entry_option_price=100.0, signal_candle=d.candle, quality_score=80,
                           now_ist=datetime(2025, 12, 11, 15, 0, tzinfo=base_tests.IST))
        self.assertIsNone(dr.s.entry_window)
        self.assertNotIn("followup", dr.up(20, 2).features)

    def test_follow_up_entry_does_not_clear_same_direction_loss_block(self):
        dr = Driver(replace(STRICT, enable_confirm_window_entry=True))
        dr.weak_ce_cross()
        dr.s.last_loss_direction = "PE"  # only a real opposite cross may clear it
        out = dr.s.on_candle_close(make_candle(dr.i, dr.last, dr.last + 22, dr.last - 2, dr.last + 20))
        self.assertEqual(out["entry_decision"].action, "BUY_CE")
        self.assertIsNone(out["exit_reason"])
        self.assertEqual(dr.s.last_loss_direction, "PE")


class TestPullbackEntry(unittest.TestCase):
    def dip_bar(self, dr, low_below=5.0, close_above=10.0, open_above=2.0):
        e22 = dr.s.latest_ema22
        return dr.bar(e22 + open_above, e22 + close_above + 1, e22 - low_below, e22 + close_above)

    def test_dip_to_ema22_and_close_back_enters_with_stop_beyond_pullback_low(self):
        cfg = replace(STRICT, enable_pullback_entry=True)
        dr = Driver(cfg)
        dr.weak_ce_cross()
        d = dr.up(6, 10)
        self.assertFalse(rules(d)["pullback"]["triggered"])  # no touch of EMA22 yet
        e22 = dr.s.latest_ema22
        # touch bar: dips to EMA22 - 8 but closes bearish -> touch recorded, no trigger
        d = dr.bar(e22 + 4, e22 + 5, e22 - 8, e22 + 1)
        self.assertEqual(d.action, "WAIT")
        self.assertTrue(d.features["followup"]["window"]["pullback_touched"])
        self.assertFalse(rules(d)["pullback"]["triggered"])
        touch_low = e22 - 8
        d = self.dip_bar(dr, low_below=3.0)
        self.assertEqual(d.action, "BUY_CE")
        self.assertEqual(d.entry_rule, "pullback")
        self.assertAlmostEqual(d.sl_level, round(touch_low - cfg.sl_buffer_pts, 2))
        # the stop sits beyond the pullback extreme, below the trigger candle's own low
        self.assertLess(d.sl_level, d.candle.low - cfg.sl_buffer_pts)

    def test_close_beyond_ema44_voids_the_pullback(self):
        dr = Driver(replace(STRICT, enable_pullback_entry=True))
        dr.weak_ce_cross()
        e44 = dr.s.latest_ema44
        d = dr.bar(e44 + 3, e44 + 4, e44 - 9, e44 - 1)  # closes under EMA44 while EMA22 stays above
        if d.features["followup"]["status"].startswith("cancelled"):
            self.skipTest("bar uncrossed the EMAs in this fixture")
        self.assertTrue(d.features["followup"]["window"]["pullback_void"])
        d = self.dip_bar(dr)
        self.assertNotEqual(d.action, "BUY_CE")
        self.assertFalse(rules(d)["pullback"]["triggered"])

    def test_enforced_no_chase_blocks_pullback_trigger(self):
        dr = Driver(replace(STRICT, enable_pullback_entry=True, enable_no_chase_cap=True, max_chase_atr=0.01))
        dr.weak_ce_cross()
        d = self.dip_bar(dr)
        r = rules(d)["pullback"]
        self.assertTrue(r["triggered"])
        self.assertFalse(r["would_enter"])
        self.assertIn("No-chase cap (close vs EMA22, ATR)", r["blocked_by"])
        self.assertEqual(d.action, "WAIT")

    def test_pullback_has_priority_over_confirm_on_the_same_bar(self):
        dr = Driver(replace(STRICT, enable_pullback_entry=True, enable_confirm_window_entry=True))
        dr.weak_ce_cross()
        e22 = dr.s.latest_ema22
        d = dr.bar(e22 - 1, e22 + 21, e22 - 3, e22 + 20)  # dips under EMA22, strong close: both rules
        self.assertTrue(rules(d)["confirm"]["would_enter"])
        self.assertEqual(d.action, "BUY_CE")
        self.assertEqual(d.entry_rule, "pullback")


class TestBreakoutEntry(unittest.TestCase):
    def test_close_beyond_cross_high_enters_with_trigger_bar_stop(self):
        cfg = replace(STRICT, enable_breakout_entry=True)
        dr = Driver(cfg)
        cross = dr.weak_ce_cross()
        o = cross.candle.high - 6
        d = dr.bar(o, cross.candle.high + 1, o - 4, cross.candle.high - 0.5)  # closes just under the high
        self.assertFalse(rules(d)["breakout"]["triggered"])
        self.assertEqual(d.action, "WAIT")
        o = dr.last
        d = dr.bar(o, cross.candle.high + 4, o - 3, cross.candle.high + 2)
        self.assertEqual(d.action, "BUY_CE")
        self.assertEqual(d.entry_rule, "breakout")
        self.assertAlmostEqual(d.sl_level, round(o - 3 - cfg.sl_buffer_pts, 2))

    def test_bearish_bar_closing_above_high_does_not_trigger(self):
        dr = Driver(replace(STRICT, enable_breakout_entry=True))
        cross = dr.weak_ce_cross()
        h = cross.candle.high
        d = dr.bar(h + 8, h + 9, h + 1, h + 3)  # gap-up bar that closes red
        self.assertFalse(rules(d)["breakout"]["triggered"])

    def test_pe_mirror(self):
        dr = Driver(replace(STRICT, enable_breakout_entry=True))
        dr.weak_ce_cross()
        cross = None
        for _ in range(40):
            o = dr.last
            d = dr.bar(o, o + 10, o - 16, o - 6)
            if d.direction == "PE":
                cross = d
                break
        self.assertIsNotNone(cross)
        self.assertEqual(cross.action, "REJECTED")
        lo = cross.candle.low
        o = dr.last
        d = dr.bar(o, o + 3, lo - 4, lo - 2)
        self.assertEqual(d.action, "BUY_PE")
        self.assertEqual(d.entry_rule, "breakout")
        self.assertAlmostEqual(d.sl_level, round(o + 3 + STRICT.sl_buffer_pts, 2))


class TestLateRallyAfterWeakCross(unittest.TestCase):
    """
    Shape of 15 Dec 2026: a weak CE cross (thin body, rejected), a stall of small bars, then a
    strong rally about an hour later. Synthetic bars, not the real data: it only checks that each
    rule's first trigger lands where it should and that the cross bar alone gives nothing.
    """

    def test_rules_fire_in_shadow_on_the_rally(self):
        dr = Driver(replace(STRICT, followup_window_bars=12))
        dr.weak_ce_cross()
        firsts = {}
        for k in range(1, 13):
            if k <= 8:
                d = dr.up(1, 7)  # stall: tiny bodies, no rule except possibly breakout on drift
            else:
                d = dr.up(18, 3)  # rally
            for name, r in rules(d).items():
                if r["first"]:
                    firsts[name] = k
            self.assertEqual(d.action, "WAIT")  # everything off -> shadow only
        self.assertIn("confirm", firsts)
        self.assertGreaterEqual(firsts["confirm"], 9)
        self.assertGreaterEqual(firsts.get("breakout", 0), 9)
        self.assertNotIn("pullback", firsts)  # price never came back to EMA22 with a decent body


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- runtime wiring and analysis

def weak_cross_then_rally_bars(days: int = 2) -> list:
    """Bearish base, weak CE cross, stall, rally; repeated on consecutive days (bars as Candles)."""
    out = []
    price = 26000.0
    for day in range(days):
        start = day * 288
        idx = start
        for _ in range(30):  # falling
            out.append(make_candle(idx, price, price + 2, price - 3.5, price - 1.5)); price -= 1.5; idx += 1
        for _ in range(15):  # weak up bars that eventually cross
            out.append(make_candle(idx, price, price + 16, price - 10, price + 6)); price += 6; idx += 1
        for _ in range(8):  # stall
            out.append(make_candle(idx, price, price + 8, price - 7, price + 1)); price += 1; idx += 1
        for _ in range(10):  # rally
            out.append(make_candle(idx, price, price + 21, price - 3, price + 18)); price += 18; idx += 1
        for _ in range(12):  # fall back: reversal exit
            out.append(make_candle(idx, price, price + 3, price - 24, price - 20)); price -= 20; idx += 1
    return out


class TestRuntimeWiring(unittest.TestCase):
    def _runtime(self, tmp, cfg):
        from app import BotRuntime
        rt = BotRuntime(state_path=Path(tmp) / "s.json")
        rt.config = cfg
        rt.strategy = EMASniperStrategy(cfg)
        return rt

    def test_window_bar_journaled_and_follow_up_entry_uses_rule_stop(self):
        from strategy import IST
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as jdir:
            with patch.dict(os.environ, {"EMA_BOT_JOURNAL_DIR": jdir}):
                cfg = replace(STRICT, mode="PAPER", feed_source="SIMULATOR", enable_pullback_entry=True)
                rt = self._runtime(tmp, cfg)
                rt.strategy.load_history(base_tests.TestEMASniperStrategy()._build_bearish_base())
                last, i = rt.strategy.candles[-1].close, 55
                now = datetime(2025, 12, 11, 11, 0, tzinfo=IST)
                while rt.strategy.entry_window is None:  # weak up bars until the cross arms a window
                    rt._process_closed_candle(make_candle(i, last, last + 16, last - 10, last + 6), now)
                    last += 6; i += 1
                rt._process_closed_candle(make_candle(i, last, last + 8, last - 7, last + 1), now)
                i += 1; last += 1
                e22 = rt.strategy.latest_ema22
                rt._process_closed_candle(make_candle(i, e22 + 2, e22 + 11, e22 - 6, e22 + 10), now)
                recs = [json.loads(x) for x in (Path(jdir) / "decisions.jsonl").read_text().splitlines()]
                outcomes = [r["outcome"] for r in recs]
                self.assertIn("REJECTED", outcomes)
                self.assertIn("WINDOW", outcomes)
                self.assertTrue(outcomes[-1].startswith("TAKEN"), outcomes[-1])
                self.assertEqual(recs[-1]["entry_rule"], "pullback")
                pos = rt.strategy.position
                self.assertAlmostEqual(pos.sl_spot_level, recs[-1]["sl_level"], places=2)
                self.assertEqual(pos.context["entry_rule"], "pullback")
                # SIMULATOR feed: no bars journal
                self.assertFalse((Path(jdir) / "bars.jsonl").exists())

    def test_sahi_bars_are_journaled(self):
        from strategy import IST
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as jdir:
            with patch.dict(os.environ, {"EMA_BOT_JOURNAL_DIR": jdir}):
                cfg = replace(STRICT, feed_source="SAHI", sahi_key_id="k", sahi_secret="s")
                rt = self._runtime(tmp, cfg)
                rt._journal_bars([make_candle(0, 1, 2, 0.5, 1.5)], "history")
                rt._process_closed_candle(make_candle(1, 1.5, 2, 1, 1.8), datetime(2025, 12, 11, 9, 30, tzinfo=IST))
                rows = [json.loads(x) for x in (Path(jdir) / "bars.jsonl").read_text().splitlines()]
                self.assertEqual([r["source"] for r in rows], ["history", "live"])
                self.assertEqual(rows[1]["close"], 1.8)


class TestAnalyzerFollowups(unittest.TestCase):
    def test_reports_opportunities_and_replay_on_recorded_bars(self):
        import analyze_journal as aj
        from backtest import run_backtest
        bars = weak_cross_then_rally_bars(2)
        with tempfile.TemporaryDirectory() as d:
            bp, dp, tp = Path(d) / "bars.jsonl", Path(d) / "decisions.jsonl", Path(d) / "trades.jsonl"
            with open(bp, "w") as f:
                for c in bars:
                    f.write(json.dumps({"ts_ms": c.timestamp_ms, "source": "live", "feed": "SAHI", "open": c.open,
                                        "high": c.high, "low": c.low, "close": c.close}) + "\n")
                f.write(json.dumps({"ts_ms": bars[0].timestamp_ms, "source": "history", "feed": "SAHI",
                                    "open": 1, "high": 1, "low": 1, "close": 1}) + "\n")  # live wins
                f.write(json.dumps({"ts_ms": 1, "source": "live", "feed": "SIMULATOR",
                                    "open": 1, "high": 1, "low": 1, "close": 1}) + "\n")  # filtered out
            loaded = aj.load_bars(bp, "SAHI")
            self.assertEqual(len(loaded), len(bars))
            self.assertEqual(loaded[0].close, bars[0].close)

            decisions = []
            run_backtest(bars, STRICT, on_decision=decisions.append)
            for r in decisions:
                r["feed"] = "SAHI"
            dp.write_text("".join(json.dumps(r, default=str) + "\n" for r in decisions))
            self.assertTrue(any(r["outcome"] == "WINDOW" for r in decisions))
            windows = aj.followup_windows(decisions)
            self.assertGreaterEqual(len(windows), 2)

            tp.write_text(json.dumps({"date_ist": "2025-12-11", "pnl_rs": 5.0, "feed": "SIMULATOR"}) + "\n")
            out = io.StringIO()
            argv = ["x", "--trades", str(tp), "--decisions", str(dp), "--bars", str(bp),
                    "--set", "min_quality_score=100", "--set", "enable_adx_filter=false",
                    "--set", "enable_max_candle_atr_filter=false", "--set", "min_candle_range_pts=10",
                    "--set", "max_candle_range_pts=80"]
            with patch.object(sys, "argv", argv), patch("sys.stdout", out):
                aj.main()
            text = out.getvalue()
            self.assertIn("Trades: 0", text)  # the SIMULATOR trade is excluded by default
            self.assertIn("Follow-up windows with logged bars", text)
            for label in ("cross only", "+confirm", "+pullback", "+breakout", "+all three", "+no-chase"):
                self.assertIn(label, text)
            self.assertIn("(pts)", text)

    def test_replay_trades_carry_spot_points_and_rule(self):
        from backtest import run_backtest
        bars = weak_cross_then_rally_bars(3)
        res = run_backtest(bars, replace(STRICT, enable_confirm_window_entry=True, followup_window_bars=12))
        rules_seen = {t["entry_rule"] for t in res["trades_detail"]}
        self.assertIn("confirm", rules_seen)
        for t in res["trades_detail"]:
            sign = 1 if t["option_type"] == "CE" else -1
            self.assertAlmostEqual(t["spot_pts"], round(sign * (t["exit_spot"] - t["entry_spot"]), 2), places=1)
