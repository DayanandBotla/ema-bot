import random
import unittest
from datetime import date, datetime, timedelta

from backtest import OptionPricer, bs_price, run_backtest, select_expiry, split_report, summarize, years_to_expiry
from config import BotConfig
from strategy import Candle, IST


def synthetic_days(n_days: int, seed: int = 3) -> list[Candle]:
    """Random-walk 5-min NIFTY-like bars, 09:15-15:25 IST, weekdays only."""
    rng = random.Random(seed)
    out: list[Candle] = []
    price = 26000.0
    day = datetime(2026, 11, 2, tzinfo=IST)
    made = 0
    while made < n_days:
        if day.weekday() < 5:
            t = day.replace(hour=9, minute=15)
            drift = rng.choice((-3.0, 0.0, 3.0))
            for _ in range(75):
                o = price
                c = o + drift + rng.gauss(0, 9)
                h = max(o, c) + abs(rng.gauss(0, 4))
                l = min(o, c) - abs(rng.gauss(0, 4))
                out.append(Candle(int(t.timestamp() * 1000), o, h, l, c))
                price = c
                t += timedelta(minutes=5)
            made += 1
        day += timedelta(days=1)
    return out


class TestBacktest(unittest.TestCase):
    def test_black_scholes_atm_sanity_and_theta(self):
        one_day = bs_price(26000, 26000, 1 / 365, 0.13, "CE")
        self.assertTrue(60 < one_day < 90)  # ~0.4 * S * sigma * sqrt(T)
        self.assertLess(bs_price(26000, 26000, 0.2 / 365, 0.13, "CE"), one_day)
        self.assertAlmostEqual(bs_price(26100, 26000, 0, 0.13, "CE"), 100.0)

    def test_time_to_expiry_follows_market_movement_not_clock_hours(self):
        expiry = date(2026, 12, 15)  # Tuesday
        at = lambda d, h, m: years_to_expiry(datetime(2026, 12, d, h, m, tzinfo=IST), expiry) * 252
        self.assertAlmostEqual(at(15, 9, 15), 0.567)  # whole session left, the overnight move is over
        self.assertAlmostEqual(at(15, 12, 22) - at(15, 12, 27), 0.567 / 75)  # one 5-minute bar
        self.assertEqual(at(15, 15, 30), 0.0)
        self.assertEqual(at(15, 15, 45), 0.0)
        self.assertAlmostEqual(at(14, 15, 30), 1.0)
        self.assertAlmostEqual(at(11, 15, 30), 2.0)  # Friday close: the weekend is not three days of movement
        self.assertAlmostEqual(at(12, 11, 0), 2.0)

    def test_time_to_expiry_skips_holidays(self):
        now = datetime(2026, 12, 11, 15, 30, tzinfo=IST)
        self.assertAlmostEqual(years_to_expiry(now, date(2026, 12, 15), {"2026-12-14"}) * 252, 1.0)

    def test_pricer_passes_configured_holidays(self):
        now = datetime(2026, 12, 11, 12, 0, tzinfo=IST)
        ts = int(now.timestamp() * 1000)
        price = lambda cfg: OptionPricer(cfg, iv=0.13).price(
            option_type="CE", strike=26000, expiry=date(2026, 12, 15), entry_spot=26000,
            entry_ts_ms=ts, spot=26000, ts_ms=ts)
        self.assertLess(price(BotConfig(market_holidays="2026-12-14")), price(BotConfig(market_holidays="")))

    def test_expiry_selection_rolls_after_1300_on_expiry_day(self):
        cfg = BotConfig()
        self.assertEqual(str(select_expiry(datetime(2026, 12, 15, 11, 0, tzinfo=IST), cfg)), "2026-12-15")
        self.assertEqual(str(select_expiry(datetime(2026, 12, 15, 13, 5, tzinfo=IST), cfg)), "2026-12-22")

    def test_run_is_live_timed_costed_and_reports_splits(self):
        candles = synthetic_days(30)
        cfg = BotConfig(enable_adx_filter=False, enable_max_candle_atr_filter=False, min_quality_score=0,
                        max_losses_per_day=0, cooldown_bars_after_loss=0)
        decisions = []
        res = run_backtest(candles, cfg, pricer=OptionPricer(cfg, mode="bs", iv=0.13), on_decision=decisions.append)
        trades = res["trades_detail"]
        self.assertGreater(len(trades), 5)
        self.assertTrue(all(t["charges_rs"] > 0 for t in trades))
        for t in trades:
            self.assertLessEqual(t["exit_time_ist"], "15:15:00")
            self.assertGreaterEqual(t["entry_time_ist"], "09:20:00")
        self.assertTrue(any(d["outcome"] and d["outcome"].startswith("TAKEN") for d in decisions))
        self.assertIn("shadow_filters", decisions[0]["features"])
        self.assertGreaterEqual(res["max_drawdown_rs"], res["closed_trade_max_dd_rs"] - 1e-6)
        mid = sorted({t["date_ist"] for t in trades})[len(trades) // 2]
        reps = split_report(trades, mid, 3)
        self.assertEqual(len(reps), 5)
        self.assertEqual(reps[0]["trades"] + reps[1]["trades"], len(trades))
        self.assertIn("warning", summarize(trades[:5]))

    def test_legacy_pricing_still_available(self):
        candles = synthetic_days(5)
        res = run_backtest(candles, BotConfig(), pricer=OptionPricer(BotConfig(), mode="legacy"))
        self.assertEqual(res["pricing_model"], "legacy")


if __name__ == "__main__":
    unittest.main()
