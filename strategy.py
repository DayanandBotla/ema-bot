from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Literal, Optional

from config import BotConfig

IST = timezone(timedelta(hours=5, minutes=30))


@dataclass
class Candle:
    timestamp_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    # True when the bar is known to be missing ticks (bot started or reconnected mid-bar):
    # its close is right, but open/high/low may not be.
    partial: bool = False

    @property
    def range_pts(self) -> float:
        return max(0.0, self.high - self.low)

    @property
    def body_pts(self) -> float:
        return abs(self.close - self.open)

    @property
    def body_ratio(self) -> float:
        r = self.range_pts
        return (self.body_pts / r) if r > 0 else 0.0

    @property
    def is_bullish(self) -> bool:
        return self.close > self.open

    @property
    def is_bearish(self) -> bool:
        return self.close < self.open

    def to_dict(self) -> dict:
        return {
            "timestamp_ms": self.timestamp_ms,
            "time_ist": datetime.fromtimestamp(self.timestamp_ms / 1000, tz=IST).strftime("%H:%M"),
            "open": round(self.open, 2),
            "high": round(self.high, 2),
            "low": round(self.low, 2),
            "close": round(self.close, 2),
            "volume": self.volume,
        }


@dataclass
class QualityCheck:
    name: str
    passed: bool
    detail: str
    weight: int


@dataclass
class SignalDecision:
    action: Literal["BUY_CE", "BUY_PE", "WAIT", "REJECTED"]
    direction: Optional[Literal["CE", "PE"]]
    quality_score: int
    ema22: Optional[float]
    ema44: Optional[float]
    candle: Candle
    checks: list[QualityCheck] = field(default_factory=list)
    reason: str = ""
    features: dict = field(default_factory=dict)
    # "cross" for the crossover bar itself, "window" for a follow-up bar that gave no entry,
    # else the follow-up rule that produced the entry ("confirm", "pullback", "breakout").
    entry_rule: str = "cross"
    # Spot SL level for the entry; None = the default (entry candle low/high -/+ sl_buffer_pts)
    sl_level: Optional[float] = None

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "direction": self.direction,
            "entry_rule": self.entry_rule,
            "sl_level": round(self.sl_level, 2) if self.sl_level is not None else None,
            "quality_score": self.quality_score,
            "ema22": round(self.ema22, 2) if self.ema22 is not None else None,
            "ema44": round(self.ema44, 2) if self.ema44 is not None else None,
            "reason": self.reason,
            "checks": [
                {"name": c.name, "passed": c.passed, "detail": c.detail, "weight": c.weight}
                for c in self.checks
            ],
        }


# Follow-up rules in priority order: when several enabled rules trigger on the same bar, the first wins.
FOLLOWUP_RULES = ("pullback", "confirm", "breakout")


@dataclass
class EntryWindow:
    """A crossover that did not give an entry, watched for up to followup_window_bars later closed bars."""
    direction: str
    cross_ts_ms: int
    cross_high: float
    cross_low: float
    cross_close: float
    cross_action: str
    cross_bar_close_ist: str  # YYYY-MM-DD HH:MM of the cross bar's close
    last_spread: float  # EMA22 - EMA44 on the latest evaluated bar
    bars_elapsed: int = 0
    first_trigger_bar: dict = field(default_factory=dict)  # rule -> window bar of its first trigger
    pullback_touched: bool = False
    pullback_extreme: Optional[float] = None  # lowest low (CE) / highest high (PE) since the first touch
    pullback_void: bool = False  # a close beyond EMA 44 against the trend voids the pullback setup

    def to_dict(self) -> dict:
        return {
            "direction": self.direction,
            "cross_bar_close_ist": self.cross_bar_close_ist,
            "cross_ts_ms": self.cross_ts_ms,
            "cross_high": round(self.cross_high, 2),
            "cross_low": round(self.cross_low, 2),
            "cross_close": round(self.cross_close, 2),
            "cross_action": self.cross_action,
            "bars_elapsed": self.bars_elapsed,
            "first_trigger_bar": dict(self.first_trigger_bar),
            "pullback_touched": self.pullback_touched,
            "pullback_extreme": round(self.pullback_extreme, 2) if self.pullback_extreme is not None else None,
            "pullback_void": self.pullback_void,
        }


@dataclass
class ActivePosition:
    trade_id: int
    option_type: Literal["CE", "PE"]
    symbol: str
    instrument_id: int
    strike: int
    qty: int
    lots: int
    entry_option_price: float
    current_option_price: float
    entry_spot: float
    signal_candle_low: float
    signal_candle_high: float
    sl_spot_level: float
    entry_time_ist: str
    quality_score: int
    broker_order_id: Optional[str] = None
    # Working broker-side stop orders: [{"id", "qty", "trigger"}] (several when qty exceeds the freeze limit)
    sl_orders: list = field(default_factory=list)
    # True after a SELL whose outcome could not be read: nothing may be sold until broker quantity is known
    sell_uncertain: bool = False
    peak_pnl_rs: float = 0.0
    locked_profit_rs: Optional[float] = None
    tsl_active: bool = False
    # Partial-exit bookkeeping: lots already sold stay part of the same trade.
    original_qty: int = 0
    partial_pnl_rs: float = 0.0
    partial_exit_value_rs: float = 0.0
    # Free-form audit record: signal features, quotes and fills (written to the trade journal)
    context: dict = field(default_factory=dict)
    # Estimated round-trip charges, so live P&L and the daily loss check are net of costs
    est_cost_rs: float = 0.0
    # R-multiple target on spot (always computed; only exits when enable_r_target) and excursions
    target_spot_level: Optional[float] = None
    target_touched: bool = False
    mfe_spot_pts: float = 0.0
    mae_spot_pts: float = 0.0
    # First time each optional spot exit (touch stop, R-trail) would have fired, whether enabled or not
    shadow_exits: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.original_qty:
            self.original_qty = self.qty

    @classmethod
    def from_saved(cls, data: dict) -> "ActivePosition":
        """Restores a saved position, accepting state files written by older versions."""
        data = dict(data)
        legacy_sl = data.pop("catastrophe_sl_order_id", None)
        if legacy_sl and not data.get("sl_orders"):
            data["sl_orders"] = [{"id": legacy_sl, "qty": data.get("qty", 0), "trigger": 0.0}]
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    @property
    def sl_covered_qty(self) -> int:
        return sum(int(o["qty"]) for o in self.sl_orders)

    @property
    def unrealized_pnl_rs(self) -> float:
        return self.partial_pnl_rs + (self.current_option_price - self.entry_option_price) * self.qty - self.est_cost_rs

    def to_dict(self) -> dict:
        return {
            "trade_id": self.trade_id,
            "option_type": self.option_type,
            "symbol": self.symbol,
            "strike": self.strike,
            "qty": self.qty,
            "lots": self.lots,
            "entry_option_price": round(self.entry_option_price, 2),
            "current_option_price": round(self.current_option_price, 2),
            "entry_spot": round(self.entry_spot, 2),
            "sl_spot_level": round(self.sl_spot_level, 2),
            "entry_time_ist": self.entry_time_ist,
            "quality_score": self.quality_score,
            "unrealized_pnl_rs": round(self.unrealized_pnl_rs, 2),
            "peak_pnl_rs": round(self.peak_pnl_rs, 2),
            "locked_profit_rs": round(self.locked_profit_rs, 2) if self.locked_profit_rs is not None else None,
            "tsl_active": self.tsl_active,
        }


@dataclass
class ClosedTrade:
    trade_id: int
    option_type: Literal["CE", "PE"]
    symbol: str
    strike: int
    qty: int
    lots: int
    entry_time_ist: str
    exit_time_ist: str
    entry_price: float
    exit_price: float
    pnl_rs: float
    exit_reason: str
    quality_score: int
    date_ist: str = ""

    def to_dict(self) -> dict:
        return {
            "date_ist": self.date_ist,
            "trade_id": self.trade_id,
            "option_type": self.option_type,
            "symbol": self.symbol,
            "strike": self.strike,
            "qty": self.qty,
            "lots": self.lots,
            "entry_time_ist": self.entry_time_ist,
            "exit_time_ist": self.exit_time_ist,
            "entry_price": round(self.entry_price, 2),
            "exit_price": round(self.exit_price, 2),
            "pnl_rs": round(self.pnl_rs, 2),
            "exit_reason": self.exit_reason,
            "quality_score": self.quality_score,
        }


def compute_ema_series(closes: list[float], period: int) -> list[Optional[float]]:
    """Standard EMA matching Sahi Charts / TradingView (SMA seed, k = 2/(n+1))."""
    result: list[Optional[float]] = [None] * len(closes)
    if len(closes) < period:
        return result
    sma = sum(closes[:period]) / period
    result[period - 1] = sma
    k = 2.0 / (period + 1)
    prev = sma
    for i in range(period, len(closes)):
        ema = (closes[i] - prev) * k + prev
        result[i] = ema
        prev = ema
    return result


def _ist_day(ts_ms: int) -> int:
    return (ts_ms + 19_800_000) // 86_400_000


def _true_range(c: Candle, p: Candle, session_aware: bool) -> float:
    """True range; with session_aware the overnight gap is excluded on a session's first bar."""
    if session_aware and _ist_day(c.timestamp_ms) != _ist_day(p.timestamp_ms):
        return c.range_pts
    return max(c.range_pts, abs(c.high - p.close), abs(c.low - p.close))


def compute_atr_series(candles: list[Candle], period: int = 14, session_aware: bool = False) -> list[Optional[float]]:
    """Wilder's ATR(period) aligned 1:1 with `candles`."""
    n = len(candles)
    result: list[Optional[float]] = [None] * n
    if n <= period or period < 2:
        return result
    trs = [candles[0].range_pts]
    for i in range(1, n):
        trs.append(_true_range(candles[i], candles[i - 1], session_aware))
    sm_tr = sum(trs[1 : period + 1])
    result[period] = sm_tr / period
    for i in range(period + 1, n):
        sm_tr = sm_tr - (sm_tr / period) + trs[i]
        result[i] = sm_tr / period
    return result


def compute_adx_series(candles: list[Candle], period: int = 14, session_aware: bool = False) -> list[Optional[float]]:
    """Wilder's ADX(period) aligned 1:1 with `candles`."""
    n = len(candles)
    result: list[Optional[float]] = [None] * n
    if n < period * 2 or period < 2:
        return result
    trs = [candles[0].range_pts]
    plus_dm = [0.0]
    minus_dm = [0.0]
    for i in range(1, n):
        c, p = candles[i], candles[i - 1]
        trs.append(_true_range(c, p, session_aware))
        if session_aware and _ist_day(c.timestamp_ms) != _ist_day(p.timestamp_ms):
            plus_dm.append(0.0)
            minus_dm.append(0.0)
            continue
        up = c.high - p.high
        dn = p.low - c.low
        plus_dm.append(up if (up > dn and up > 0) else 0.0)
        minus_dm.append(dn if (dn > up and dn > 0) else 0.0)
    sm_tr = sum(trs[1 : period + 1])
    sm_pdm = sum(plus_dm[1 : period + 1])
    sm_mdm = sum(minus_dm[1 : period + 1])
    dx_list: list[tuple[int, float]] = []
    for i in range(period + 1, n):
        sm_tr = sm_tr - (sm_tr / period) + trs[i]
        sm_pdm = sm_pdm - (sm_pdm / period) + plus_dm[i]
        sm_mdm = sm_mdm - (sm_mdm / period) + minus_dm[i]
        pdi = (100.0 * sm_pdm / sm_tr) if sm_tr > 0 else 0.0
        mdi = (100.0 * sm_mdm / sm_tr) if sm_tr > 0 else 0.0
        dx = (100.0 * abs(pdi - mdi) / (pdi + mdi)) if (pdi + mdi) > 0 else 0.0
        dx_list.append((i, dx))
    if len(dx_list) >= period:
        adx = sum(x[1] for x in dx_list[:period]) / period
        result[dx_list[period - 1][0]] = adx
        for idx_dx, dx in dx_list[period:]:
            adx = (adx * (period - 1) + dx) / period
            result[idx_dx] = adx
    return result


class CandleAggregator:
    """
    Aggregates live spot ticks into exact N-minute OHLC candles aligned to exchange clock.

    - A bar whose first tick arrives more than `partial_grace_ms` after the bar start is
      marked partial (its open/high/low miss earlier ticks).
    - The wall-clock flush waits `close_grace_ms` past the boundary so late exchange-
      timestamped ticks of the closing bar are not cut off.
    """

    def __init__(self, timeframe_min: int = 5, partial_grace_ms: int = 10_000, close_grace_ms: int = 2_000):
        self.timeframe_ms = timeframe_min * 60 * 1000
        self.partial_grace_ms = partial_grace_ms
        self.close_grace_ms = close_grace_ms
        self.current: Optional[Candle] = None

    def _bucket_start(self, ts_ms: int) -> int:
        return (ts_ms // self.timeframe_ms) * self.timeframe_ms

    def _new_candle(self, bucket: int, price: float, ts_ms: int, volume: float) -> Candle:
        partial = (ts_ms - bucket) > self.partial_grace_ms
        return Candle(bucket, price, price, price, price, volume, partial=partial)

    def mark_gap(self) -> None:
        """Called on feed reconnect: the bar in progress may be missing ticks."""
        if self.current is not None:
            self.current.partial = True

    def on_tick(self, price: float, ts_ms: int, volume: float = 0.0) -> Optional[Candle]:
        bucket = self._bucket_start(ts_ms)
        if self.current is None:
            self.current = self._new_candle(bucket, price, ts_ms, volume)
            return None
        if bucket == self.current.timestamp_ms:
            self.current.high = max(self.current.high, price)
            self.current.low = min(self.current.low, price)
            self.current.close = price
            self.current.volume += volume
            return None
        if bucket > self.current.timestamp_ms:
            closed = self.current
            self.current = self._new_candle(bucket, price, ts_ms, volume)
            return closed
        return None

    def flush_if_elapsed(self, now_ms: int) -> Optional[Candle]:
        """Emits the active bar once wall-clock time is `close_grace_ms` into the next bucket."""
        if self.current is None:
            return None
        if self._bucket_start(now_ms - self.close_grace_ms) > self.current.timestamp_ms:
            closed = self.current
            self.current = None
            return closed
        return None


class EMASniperStrategy:
    """
    Core 5-min NIFTY50 EMA 22 / EMA 44 crossover strategy with:
    - Quality-scored crossover confirmation (filters weak/choppy crosses)
    - Signal-candle SL triggered on 5-min candle close
    - EMA 22 chasing trailing exit (5-min close)
    - Real-time Profit-Jump Lock TSL (e.g. every +₹1,000 jump locks profit floor)
    - Daily max loss circuit breaker (default ₹5,000, user-configurable)
    """

    def __init__(self, config: BotConfig):
        self.config = config
        self.candles: list[Candle] = []
        self.ema22_series: list[Optional[float]] = []
        self.ema44_series: list[Optional[float]] = []
        self.position: Optional[ActivePosition] = None
        self.closed_trades: list[ClosedTrade] = []
        self.realized_pnl_rs: float = 0.0
        self.trade_counter: int = 0
        self.day_losses: int = 0
        self.day_trades: int = 0
        self.last_loss_direction: Optional[str] = None
        self.last_loss_ts_ms: Optional[int] = None
        self.halted_reason: Optional[str] = None
        self.last_decision: Optional[SignalDecision] = None
        self.entry_window: Optional[EntryWindow] = None

    def reset_daily_state(self) -> None:
        self.entry_window = None
        self.realized_pnl_rs = 0.0
        self.day_losses = 0
        self.day_trades = 0
        self.last_loss_direction = None
        self.last_loss_ts_ms = None
        self.halted_reason = None

    def load_history(self, candles: list[Candle]) -> None:
        by_ts = {c.timestamp_ms: c for c in candles}
        self.candles = [by_ts[ts] for ts in sorted(by_ts)]
        self._recompute_emas()

    def _recompute_emas(self) -> None:
        closes = [c.close for c in self.candles]
        self.ema22_series = compute_ema_series(closes, self.config.ema_fast)
        self.ema44_series = compute_ema_series(closes, self.config.ema_slow)

    def _append_candle_ema(self, candle: Candle) -> None:
        self.candles.append(candle)
        n = len(self.candles)
        if n < self.config.ema_fast:
            self.ema22_series.append(None)
        elif n == self.config.ema_fast or self.ema22_series[-1] is None:
            seed = self.candles[-self.config.ema_fast :]
            self.ema22_series.append(sum(c.close for c in seed) / self.config.ema_fast)
        else:
            k22 = 2.0 / (self.config.ema_fast + 1)
            prev22 = self.ema22_series[-1]
            assert prev22 is not None
            self.ema22_series.append((candle.close - prev22) * k22 + prev22)

        if n < self.config.ema_slow:
            self.ema44_series.append(None)
        elif n == self.config.ema_slow or self.ema44_series[-1] is None:
            seed = self.candles[-self.config.ema_slow :]
            self.ema44_series.append(sum(c.close for c in seed) / self.config.ema_slow)
        else:
            k44 = 2.0 / (self.config.ema_slow + 1)
            prev44 = self.ema44_series[-1]
            assert prev44 is not None
            self.ema44_series.append((candle.close - prev44) * k44 + prev44)

    @property
    def latest_ema22(self) -> Optional[float]:
        return self.ema22_series[-1] if self.ema22_series else None

    @property
    def latest_ema44(self) -> Optional[float]:
        return self.ema44_series[-1] if self.ema44_series else None

    @property
    def total_daily_pnl_rs(self) -> float:
        unrealized = self.position.unrealized_pnl_rs if self.position else 0.0
        return self.realized_pnl_rs + unrealized

    def compute_atm_strike(self, spot: float) -> int:
        return int(round(spot / 50.0) * 50)

    def compute_strike(self, spot: float, option_type: str) -> int:
        """ATM strike moved itm_strikes x 50 points into the money."""
        shift = 50 * self.config.itm_strikes
        return self.compute_atm_strike(spot) + (-shift if option_type == "CE" else shift)

    def planned_sl_pts(self, option_type: str, signal_candle: Candle, sl_level: Optional[float] = None) -> float:
        """Spot distance from the signal close to the SL level (default: signal candle low/high -/+ buffer)."""
        if sl_level is not None:
            return max(0.0, abs(signal_candle.close - sl_level))
        if option_type == "CE":
            return max(0.0, signal_candle.close - (signal_candle.low - self.config.sl_buffer_pts))
        return max(0.0, (signal_candle.high + self.config.sl_buffer_pts) - signal_candle.close)

    def compute_lots(self, option_ltp: float, lot_size: int, sl_pts: Optional[float] = None) -> int:
        """
        Lots to trade. Returns 0 when the sizing rule cannot afford even one lot
        (callers must skip the trade rather than force a minimum of 1).
        """
        lot_size = max(1, int(lot_size))
        if self.config.sizing_mode == "FIXED_LOTS":
            return max(1, int(self.config.lots))
        if self.config.sizing_mode == "RISK_BASED":
            if sl_pts is None or sl_pts <= 0:
                return 0
            risk_per_lot = sl_pts * self.config.assumed_option_delta * lot_size
            return int(self.config.risk_per_trade_rs // risk_per_lot) if risk_per_lot > 0 else 0
        cost_per_lot = max(option_ltp * lot_size, 1.0)
        return int(self.config.capital_rs // cost_per_lot)

    def _count_recent_crosses(self, lookback: int) -> int:
        """Counts 22/44 crossovers in the prior `lookback` bars (excluding current bar)."""
        n = len(self.candles)
        if n < self.config.ema_slow + 3:
            return 0
        start = max(self.config.ema_slow, n - 1 - lookback)
        crosses = 0
        for i in range(start, n - 1):
            p22, p44 = self.ema22_series[i - 1], self.ema44_series[i - 1]
            c22, c44 = self.ema22_series[i], self.ema44_series[i]
            if None in (p22, p44, c22, c44):
                continue
            prev_diff = p22 - p44
            curr_diff = c22 - c44
            if (prev_diff <= 0 < curr_diff) or (prev_diff >= 0 > curr_diff):
                crosses += 1
        return crosses

    def evaluate_signal(self, candle: Candle) -> SignalDecision:
        """Evaluates the most recently closed 5-min candle for a quality 22/44 crossover."""
        n = len(self.candles)
        if n < self.config.ema_slow + 2:
            return SignalDecision(
                action="WAIT",
                direction=None,
                quality_score=0,
                ema22=self.latest_ema22,
                ema44=self.latest_ema44,
                candle=candle,
                reason=f"Warming up indicators ({n}/{self.config.ema_slow + 2} candles).",
            )

        c22, c44 = self.ema22_series[-1], self.ema44_series[-1]
        p22, p44 = self.ema22_series[-2], self.ema44_series[-2]
        if c22 is None or c44 is None or p22 is None or p44 is None:
            return SignalDecision(
                action="WAIT", direction=None, quality_score=0, ema22=c22, ema44=c44, candle=candle,
                reason="EMA values unavailable (gap in candle history); no signal.",
            )

        prev_diff = p22 - p44
        curr_diff = c22 - c44
        tol = self.config.touch_tolerance_pts

        if self.config.require_true_cross:
            bullish_cross = prev_diff <= 0 < curr_diff
            bearish_cross = prev_diff >= 0 > curr_diff
        else:
            bullish_cross = (prev_diff <= tol) and (curr_diff > 0) and (curr_diff > prev_diff) and (
                prev_diff <= 0 or (abs(prev_diff) <= tol and curr_diff > tol)
            )
            bearish_cross = (prev_diff >= -tol) and (curr_diff < 0) and (curr_diff < prev_diff) and (
                prev_diff >= 0 or (abs(prev_diff) <= tol and curr_diff < -tol)
            )

        if not bullish_cross and not bearish_cross:
            return SignalDecision(
                action="WAIT",
                direction=None,
                quality_score=0,
                ema22=c22,
                ema44=c44,
                candle=candle,
                reason="No 22/44 EMA crossover on this 5-min close.",
            )

        direction: Literal["CE", "PE"] = "CE" if bullish_cross else "PE"
        q = self._score_bar(candle, direction, c22, c44, p22)
        checks, score, passed, features = q["checks"], q["score"], q["passed"], q["features"]

        if passed:
            action: Literal["BUY_CE", "BUY_PE", "WAIT", "REJECTED"] = "BUY_CE" if direction == "CE" else "BUY_PE"
            reason = f"Quality {direction} crossover confirmed (score {score}/100)."
        else:
            action = "REJECTED"
            failed = ", ".join(c.name for c in checks if not c.passed)
            reason = f"{direction} cross filtered out (score {score}/100; failed: {failed})."

        return SignalDecision(
            action=action,
            direction=direction,
            quality_score=score,
            ema22=c22,
            ema44=c44,
            candle=candle,
            checks=checks,
            reason=reason,
            features=features,
        )

    def _score_bar(self, candle: Candle, direction: str, c22: float, c44: float, p22: float) -> dict:
        """
        Runs every quality check and filter for `candle` as an entry bar in `direction`, using the EMA
        values of this bar (c22, c44) and EMA22 of the previous bar (p22). Shared by crossover bars and
        follow-up entries. Returns checks, score, passed, features and the individual gate results.
        """
        checks: list[QualityCheck] = []

        # 1. Candle direction & close on right side of EMA 22 (30 pts, mandatory)
        if direction == "CE":
            dir_ok = candle.is_bullish and candle.close > c22
            dir_detail = f"Bullish close {candle.close:.1f} > EMA22 {c22:.1f}"
        else:
            dir_ok = candle.is_bearish and candle.close < c22
            dir_detail = f"Bearish close {candle.close:.1f} < EMA22 {c22:.1f}"
        checks.append(QualityCheck("Direction & Close vs EMA22", dir_ok, dir_detail, 30))

        # 2. Body strength ratio (20 pts)
        body_ok = candle.body_ratio >= self.config.min_body_ratio
        checks.append(
            QualityCheck(
                "Candle Body Strength",
                body_ok,
                f"Body {candle.body_ratio * 100:.0f}% (min {self.config.min_body_ratio * 100:.0f}%)",
                20,
            )
        )

        # 3. Candle range sanity — not dead, not freak spike (15 pts)
        rng = candle.range_pts
        rng_ok = self.config.min_candle_range_pts <= rng <= self.config.max_candle_range_pts
        checks.append(
            QualityCheck(
                "Candle Range Sanity",
                rng_ok,
                f"Range {rng:.1f} pts ({self.config.min_candle_range_pts:.0f}–{self.config.max_candle_range_pts:.0f})",
                15,
            )
        )

        # 4. Anti-chop filter (20 pts)
        recent_crosses = self._count_recent_crosses(self.config.chop_lookback_bars)
        chop_ok = recent_crosses <= self.config.max_recent_crosses
        checks.append(
            QualityCheck(
                "Anti-Chop Filter",
                chop_ok,
                f"{recent_crosses} prior cross(es) in {self.config.chop_lookback_bars} bars",
                20,
            )
        )

        # 5. EMA 22 slope momentum (15 pts)
        slope = c22 - p22
        slope_ok = (slope >= self.config.min_ema_slope_pts) if direction == "CE" else (slope <= -self.config.min_ema_slope_pts)
        checks.append(
            QualityCheck(
                "EMA 22 Slope Momentum",
                slope_ok,
                f"Slope {slope:+.2f} pts/bar",
                15,
            )
        )

        # 6. Slow EMA 44 trend slope gate (mandatory when require_ema44_slope=True)
        ema44_ok = True
        s44: Optional[float] = None
        lb = max(1, int(self.config.ema44_slope_lookback))
        if len(self.ema44_series) > lb and self.ema44_series[-1 - lb] is not None:
            prev44 = self.ema44_series[-1 - lb]
            s44 = c44 - prev44  # type: ignore[operator]
        s44_ok = s44 is None or ((s44 > 0) if direction == "CE" else (s44 < 0))
        if self.config.require_ema44_slope and s44 is not None:
            ema44_ok = s44_ok
            checks.append(QualityCheck("EMA 44 Trend Slope", ema44_ok, f"EMA44 Δ{lb}b {s44:+.2f} pts", 0))

        # 7. Anti-FOMO Candle/ATR expansion gate (optional, default True)
        atr_window = self.candles[-max(120, self.config.atr_period * 4) :]
        atr_val = compute_atr_series(atr_window, self.config.atr_period, self.config.session_aware_atr)[-1]
        range_atr = (rng / atr_val) if atr_val else None
        atr_ok = True
        if self.config.enable_max_candle_atr_filter and range_atr is not None:
            atr_ok = range_atr <= self.config.max_candle_atr_mult
            checks.append(
                QualityCheck(
                    "Anti-FOMO Range/ATR",
                    atr_ok,
                    f"{range_atr:.2f}x ATR (max {self.config.max_candle_atr_mult:.2f}x)",
                    0,
                )
            )

        # 8. Chop / Trend Regime ADX gate (optional, default True)
        adx_window = self.candles[-max(150, self.config.adx_period * 6) :]
        adx_val = compute_adx_series(adx_window, self.config.adx_period, self.config.session_aware_atr)[-1]
        adx_ok = True
        if self.config.enable_adx_filter and adx_val is not None:
            adx_ok = adx_val >= self.config.min_adx
            checks.append(
                QualityCheck("Trend Regime ADX", adx_ok, f"ADX {adx_val:.1f} (min {self.config.min_adx:.1f})", 0)
            )

        # 9. Phase 2 filters. Every filter is evaluated and recorded on every crossover
        #    (shadow mode); only filters whose flag is on can block the entry.
        shadow = self._shadow_filters(candle, direction, c22, c44, atr_val, range_atr, adx_val, s44_ok)
        shadow_block = False
        for name, info in shadow.items():
            if info["enforced"]:
                checks.append(QualityCheck(info["label"], not info["would_block"], info["detail"], 0))
                shadow_block = shadow_block or info["would_block"]

        score = sum(c.weight for c in checks if c.passed)
        passed = (
            dir_ok and ema44_ok and atr_ok and adx_ok and not shadow_block
            and score >= self.config.min_quality_score
        )
        features = {
            "direction": direction,
            "bar_close_ist": self._bar_close_dt(candle).strftime("%Y-%m-%d %H:%M"),
            "range_pts": round(rng, 2),
            "body_ratio": round(candle.body_ratio, 3),
            "ema22_slope": round(slope, 3),
            "ema44_slope": round(s44, 3) if s44 is not None else None,
            "atr": round(atr_val, 2) if atr_val else None,
            "range_atr": round(range_atr, 3) if range_atr is not None else None,
            "adx": round(adx_val, 2) if adx_val is not None else None,
            "recent_crosses": recent_crosses,
            "quality_score": score,
            "shadow_filters": shadow,
        }

        return {
            "checks": checks, "score": score, "passed": passed, "features": features,
            "dir_ok": dir_ok, "body_ok": body_ok, "rng_ok": rng_ok, "atr_ok": atr_ok, "adx_ok": adx_ok,
            "ema44_ok": ema44_ok, "shadow_block": shadow_block, "atr_val": atr_val,
        }

    def _htf_trend(self) -> Optional[tuple[float, float, float]]:
        """(close, EMA, EMA htf_slope_lookback candles earlier) at the last closed higher-timeframe candle."""
        cfg = self.config
        step = cfg.htf_minutes * 60_000
        closes: list[float] = []
        bucket = None
        for c in self.candles:  # IST session candles (09:15 on) line up with epoch multiples of 5/15 minutes
            b = (c.timestamp_ms + 19_800_000) // step
            if b != bucket:
                closes.append(c.close)
                bucket = b
            closes[-1] = c.close
        if self.candles and (self.candles[-1].timestamp_ms + 19_800_000 + cfg.timeframe_min * 60_000) % step:
            closes.pop()  # the newest candle is still forming
        ema = compute_ema_series(closes, cfg.htf_ema)
        lb = cfg.htf_slope_lookback
        if len(ema) <= lb or ema[-1] is None or ema[-1 - lb] is None:
            return None
        return closes[-1], ema[-1], ema[-1 - lb]

    def _bar_close_dt(self, candle: Candle) -> datetime:
        return datetime.fromtimestamp((candle.timestamp_ms + self.config.timeframe_min * 60_000) / 1000, tz=IST)

    def _session_gap_pct(self, candle: Candle) -> Optional[float]:
        """Today's opening gap vs the previous session's last close, in % (None without history)."""
        day = _ist_day(candle.timestamp_ms)
        first_today: Optional[Candle] = None
        prev_close: Optional[float] = None
        for c in reversed(self.candles):
            if _ist_day(c.timestamp_ms) == day:
                first_today = c
            else:
                prev_close = c.close
                break
        if first_today is None or prev_close is None or prev_close <= 0:
            return None
        return (first_today.open - prev_close) / prev_close * 100.0

    def _shadow_filters(
        self,
        candle: Candle,
        direction: str,
        ema22: float,
        ema44: float,
        atr_val: Optional[float],
        range_atr: Optional[float],
        adx_val: Optional[float],
        ema44_slope_ok: bool,
    ) -> dict:
        """
        Evaluates every optional filter for this crossover. Returns
        {name: {label, enforced, would_block, detail}}. None of the Phase 2 filters
        (extension, prior run, gap, late entry, expiry day, same-direction block) has
        been validated on data; they default to off and are logged for A/B analysis.
        """
        cfg = self.config
        close_dt = self._bar_close_dt(candle)
        hhmm = close_dt.strftime("%H:%M")
        sign = 1.0 if direction == "CE" else -1.0
        out: dict = {}

        def add(name: str, label: str, enforced: bool, would_block: bool, detail: str) -> None:
            out[name] = {"label": label, "enforced": bool(enforced), "would_block": bool(would_block), "detail": detail}

        # Existing filters, recorded even when disabled
        add("atr_spike", "Anti-FOMO Range/ATR", False,
            range_atr is not None and range_atr > cfg.max_candle_atr_mult,
            f"range {range_atr:.2f}x ATR" if range_atr is not None else "ATR unavailable")
        add("adx", "Trend Regime ADX", False, adx_val is not None and adx_val < cfg.min_adx,
            f"ADX {adx_val:.1f}" if adx_val is not None else "ADX unavailable")
        add("ema44_slope", "EMA 44 Trend Slope", False, not ema44_slope_ok, "EMA44 slope vs direction")
        add("midday_skip", "Midday window", False,
            cfg.midday_skip_start_ist <= hhmm <= cfg.midday_skip_end_ist, f"bar closes {hhmm}")

        # F1. Extension: price already far from the slow EMA when the cross confirms
        ext = abs(candle.close - ema44) / atr_val if atr_val else None
        add("extension", "Extension from EMA44 (ATR)", cfg.enable_extension_filter,
            ext is not None and ext > cfg.max_extension_atr,
            f"|close-EMA44| = {ext:.2f} ATR (max {cfg.max_extension_atr:.2f})" if ext is not None else "ATR unavailable")

        # No-chase cap: a close stretched far beyond EMA 22 in the trade direction is a chase entry.
        # Only the stretch in the trade direction counts; a close on the wrong side of EMA 22 is not a chase.
        chase = sign * (candle.close - ema22) / atr_val if atr_val else None
        add("no_chase", "No-chase cap (close vs EMA22, ATR)", cfg.enable_no_chase_cap,
            chase is not None and chase > cfg.max_chase_atr,
            f"close-EMA22 = {chase:+.2f} ATR (max {cfg.max_chase_atr:.2f})" if chase is not None else "ATR unavailable")

        # Previous session's last close. Without an earlier session in memory the filter blocks.
        today = _ist_day(candle.timestamp_ms)
        prev = next((c.close for c in reversed(self.candles) if _ist_day(c.timestamp_ms) != today), None)
        add("prev_close", "Beyond previous close", cfg.enable_prev_close_filter,
            prev is None or sign * (candle.close - prev) <= 0,
            f"close {candle.close:.2f}, previous close {prev:.2f}" if prev is not None else "no previous session")

        # Higher-timeframe trend. Without enough history the filter blocks: the trend is unknown.
        htf = self._htf_trend()
        htf_ok = htf is not None and sign * (htf[0] - htf[1]) > 0 and sign * (htf[1] - htf[2]) > 0
        add("htf_trend", f"{cfg.htf_minutes}m Trend", cfg.enable_htf_trend_filter, not htf_ok,
            f"{cfg.htf_minutes}m close {htf[0]:.1f}, EMA{cfg.htf_ema} {htf[1]:.1f}, "
            f"{cfg.htf_slope_lookback} candles earlier {htf[2]:.1f}" if htf else "not enough history")

        # F2. Prior run: the move in the trade direction over the last N bars, before this cross
        n = max(1, int(cfg.prior_run_bars))
        run = None
        if atr_val and len(self.candles) > n:
            run = sign * (candle.close - self.candles[-1 - n].close) / atr_val
        add("prior_run", f"Prior {n}-bar run (ATR)", cfg.enable_prior_run_filter,
            run is not None and run > cfg.max_prior_run_atr,
            f"run {run:+.2f} ATR (max {cfg.max_prior_run_atr:.2f})" if run is not None else "unavailable")

        # F6. Opening gap: crosses early on a gap day are mostly the gap dragging the EMAs
        gap = self._session_gap_pct(candle)
        add("gap_open", "Gap-day early skip", cfg.enable_gap_filter,
            gap is not None and abs(gap) >= cfg.max_gap_pct and hhmm <= cfg.gap_skip_until_ist,
            f"gap {gap:+.2f}% (limit {cfg.max_gap_pct:.2f}%) until {cfg.gap_skip_until_ist}" if gap is not None else "no prior session")

        # F5. Late entry: too little time left for a let-it-run exit before square-off
        add("late_entry", "Late entry cutoff", cfg.enable_late_entry_cutoff,
            hhmm > cfg.late_entry_cutoff_ist, f"bar closes {hhmm} (cutoff {cfg.late_entry_cutoff_ist})")

        # F4. Expiry day: 0DTE ATM premium decays fastest
        from expiry import is_expiry_day  # local import keeps strategy importable standalone

        exp_day = is_expiry_day(close_dt.date(), cfg.holiday_set())
        add("expiry_day", "Expiry-day cutoff", cfg.enable_expiry_day_cutoff,
            exp_day and hhmm >= cfg.expiry_day_cutoff_ist,
            f"expiry day={exp_day}, bar closes {hhmm} (cutoff {cfg.expiry_day_cutoff_ist})")

        # Anti-FOMO: no re-entry in the direction of the last loss until an opposite cross
        blocked_dir = self.last_loss_direction
        add("same_dir_after_loss", "Same-direction block after loss", cfg.enable_same_dir_block_after_loss,
            blocked_dir is not None and blocked_dir == direction,
            f"last loss direction {blocked_dir or '-'}")
        return out

    def on_candle_close(self, candle: Candle) -> dict:
        """
        Processes a newly closed 5-min candle.
        Returns an action dict: {"exit_reason": Optional[str], "entry_decision": Optional[SignalDecision]}.
        """
        if self.candles and candle.timestamp_ms <= self.candles[-1].timestamp_ms:
            return {
                "exit_reason": None,
                "entry_decision": SignalDecision(
                    action="WAIT",
                    direction=None,
                    quality_score=0,
                    ema22=self.latest_ema22,
                    ema44=self.latest_ema44,
                    candle=candle,
                    reason="Duplicate or stale candle timestamp ignored.",
                ),
            }
        self._append_candle_ema(candle)
        c22 = self.latest_ema22
        exit_reason: Optional[str] = None

        # 1. Check active position exits on 5-min close
        if self.position is not None:
            pos = self.position
            if pos.option_type == "CE":
                if self.config.sl_on_candle_close and candle.close < pos.sl_spot_level:
                    exit_reason = f"5m Close SL Hit (Close {candle.close:.1f} < Signal Low SL {pos.sl_spot_level:.1f})"
                elif self.config.enable_ema22_trail and c22 is not None and candle.close < c22:
                    exit_reason = f"EMA 22 Trail Exit (Close {candle.close:.1f} < EMA22 {c22:.1f})"
            else:  # PE
                if self.config.sl_on_candle_close and candle.close > pos.sl_spot_level:
                    exit_reason = f"5m Close SL Hit (Close {candle.close:.1f} > Signal High SL {pos.sl_spot_level:.1f})"
                elif self.config.enable_ema22_trail and c22 is not None and candle.close > c22:
                    exit_reason = f"EMA 22 Trail Exit (Close {candle.close:.1f} > EMA22 {c22:.1f})"

        # 2. Evaluate fresh signal (also catches opposite crossover reversal)
        decision = self.evaluate_signal(candle)
        is_cross = decision.direction is not None
        if is_cross:
            self._arm_window(candle, decision)
        elif self.entry_window is not None:
            decision = self._evaluate_followup(candle, decision)
        self.last_decision = decision
        if (
            is_cross
            and self.last_loss_direction is not None
            and decision.direction != self.last_loss_direction
        ):
            self.last_loss_direction = None  # an opposite cross clears the same-direction block

        if self.position is not None and exit_reason is None and is_cross:
            if (self.position.option_type == "CE" and decision.direction == "PE") or (
                self.position.option_type == "PE" and decision.direction == "CE"
            ):
                exit_reason = f"Opposite 22/44 Crossover Reversal ({decision.direction})"

        return {"exit_reason": exit_reason, "entry_decision": decision}

    # ------------------------------------------------------------ follow-up entries

    def _arm_window(self, candle: Candle, decision: SignalDecision) -> None:
        """Every crossover (re)arms the window; opening a position clears it."""
        assert decision.direction is not None and decision.ema22 is not None and decision.ema44 is not None
        self.entry_window = EntryWindow(
            direction=decision.direction,
            cross_ts_ms=candle.timestamp_ms,
            cross_high=candle.high,
            cross_low=candle.low,
            cross_close=candle.close,
            cross_action=decision.action,
            cross_bar_close_ist=self._bar_close_dt(candle).strftime("%Y-%m-%d %H:%M"),
            last_spread=decision.ema22 - decision.ema44,
        )

    def _default_sl(self, direction: str, candle: Candle) -> float:
        buf = self.config.sl_buffer_pts
        return candle.low - buf if direction == "CE" else candle.high + buf

    def _evaluate_followup(self, candle: Candle, base: SignalDecision) -> SignalDecision:
        """
        Evaluates a closed non-cross bar inside an armed window. Every rule is evaluated and recorded
        (shadow mode) whether enabled or not; an enabled rule that triggers returns a BUY decision.
        Uses only this bar and earlier closed bars.
        """
        w = self.entry_window
        assert w is not None
        cfg = self.config
        if self.position is not None:
            self.entry_window = None
            return base
        n_max = max(1, int(cfg.followup_window_bars))
        c22, c44 = self.ema22_series[-1], self.ema44_series[-1]
        p22 = self.ema22_series[-2] if len(self.ema22_series) > 1 else None
        if _ist_day(candle.timestamp_ms) != _ist_day(w.cross_ts_ms):
            return self._close_window(base, "cancelled: new session")
        if c22 is None or c44 is None or p22 is None:
            return self._close_window(base, "cancelled: EMA values unavailable")
        w.bars_elapsed += 1
        sign = 1.0 if w.direction == "CE" else -1.0
        spread = c22 - c44
        if sign * spread <= 0:
            return self._close_window(base, "cancelled: EMAs no longer crossed")
        widening = sign * (spread - w.last_spread) > 0
        w.last_spread = spread

        q = self._score_bar(candle, w.direction, c22, c44, p22)
        hhmm = self._bar_close_dt(candle).strftime("%H:%M")
        rules: dict[str, dict] = {}

        def add(name: str, enabled: bool, triggered: bool, blocked_by: list[str], sl: float, detail: str) -> None:
            would = bool(triggered and not blocked_by)
            first = would and name not in w.first_trigger_bar
            if first:
                w.first_trigger_bar[name] = w.bars_elapsed
            rules[name] = {
                "enabled": bool(enabled), "triggered": bool(triggered), "blocked_by": blocked_by,
                "would_enter": would, "first": first, "sl_level": round(sl, 2), "detail": detail,
            }

        # Confirmation: the first later bar that passes every gate a cross bar must pass, with the
        # EMA spread widening (the trend is strengthening, not fading).
        failed = [c.name for c in q["checks"] if not c.passed]
        add("confirm", cfg.enable_confirm_window_entry, q["passed"] and widening, [],
            self._default_sl(w.direction, candle),
            f"score {q['score']}, spread {'widening' if widening else 'not widening'}"
            + (f"; failed: {', '.join(failed)}" if failed else ""))

        # Rules other than confirmation do not require the cross-bar quality gates, but an enforced
        # Phase 2 filter (incl. the no-chase cap) and the anti-FOMO range/ATR gate still block them.
        common_block = [info["label"] for info in q["features"]["shadow_filters"].values()
                        if info["enforced"] and info["would_block"]]
        if cfg.enable_max_candle_atr_filter and not q["atr_ok"]:
            common_block.append("Anti-FOMO Range/ATR")

        # Pullback into the EMA22-EMA44 zone, then a close back in the trend direction.
        adverse = candle.low if w.direction == "CE" else candle.high
        if sign * (candle.close - c44) < 0:
            w.pullback_void = True
        if sign * (adverse - c22) <= 0:
            w.pullback_touched = True
        if w.pullback_touched:
            w.pullback_extreme = adverse if w.pullback_extreme is None else (
                min(w.pullback_extreme, adverse) if w.direction == "CE" else max(w.pullback_extreme, adverse))
        pb_trig = w.pullback_touched and not w.pullback_void and q["dir_ok"] and q["body_ok"] and q["rng_ok"]
        buf = cfg.sl_buffer_pts
        pb_ext = w.pullback_extreme if w.pullback_extreme is not None else adverse
        add("pullback", cfg.enable_pullback_entry, pb_trig, common_block if pb_trig else [],
            pb_ext - buf if w.direction == "CE" else pb_ext + buf,
            ("void (closed beyond EMA44)" if w.pullback_void else
             f"touched EMA22, extreme {pb_ext:.1f}" if w.pullback_touched else "no pullback to EMA22 yet")
            + f"; body {candle.body_ratio * 100:.0f}%, close {'beyond' if q['dir_ok'] else 'not beyond'} EMA22")

        # Breakout of the cross candle: a close beyond its high (CE) / low (PE) on a trend-direction bar.
        level = w.cross_high if w.direction == "CE" else w.cross_low
        trend_bar = candle.is_bullish if w.direction == "CE" else candle.is_bearish
        bo_trig = sign * (candle.close - level) > 0 and trend_bar
        add("breakout", cfg.enable_breakout_entry, bo_trig, common_block if bo_trig else [],
            self._default_sl(w.direction, candle),
            f"close {candle.close:.1f} vs cross {'high' if w.direction == 'CE' else 'low'} {level:.1f}")

        expired = w.bars_elapsed >= n_max
        status = "expired" if expired else "armed"
        features = dict(q["features"])
        features["followup"] = {
            "window": w.to_dict(), "bar": w.bars_elapsed, "max_bars": n_max, "status": status,
            "spread": round(spread, 2), "spread_widening": widening,
            "in_entry_window": cfg.entry_start_ist <= hhmm <= cfg.entry_end_ist, "rules": rules,
        }
        if expired:
            self.entry_window = None
        chosen = next((r for r in FOLLOWUP_RULES if rules[r]["enabled"] and rules[r]["would_enter"]), None)
        label = f"{w.direction} window bar {w.bars_elapsed}/{n_max} after the cross closing {w.cross_bar_close_ist[-5:]}"
        if chosen is None:
            shadow = [r for r in FOLLOWUP_RULES if rules[r]["would_enter"]]
            return SignalDecision(
                action="WAIT", direction=None, quality_score=q["score"], ema22=c22, ema44=c44, candle=candle,
                checks=q["checks"], features=features, entry_rule="window",
                reason=f"{label}: no enabled rule triggered"
                + (f" (shadow: {', '.join(shadow)} would enter)" if shadow else "") + (", window expired." if expired else "."),
            )
        return SignalDecision(
            action="BUY_CE" if w.direction == "CE" else "BUY_PE", direction=w.direction,  # type: ignore[arg-type]
            quality_score=q["score"], ema22=c22, ema44=c44, candle=candle, checks=q["checks"], features=features,
            entry_rule=chosen, sl_level=rules[chosen]["sl_level"],
            reason=f"{chosen} follow-up entry: {label} ({rules[chosen]['detail']}).",
        )

    def _close_window(self, base: SignalDecision, status: str) -> SignalDecision:
        w = self.entry_window
        self.entry_window = None
        if w is None:
            return base
        base.features = {"followup": {"window": w.to_dict(), "bar": w.bars_elapsed, "status": status, "rules": {}}}
        base.entry_rule = "window"
        base.reason = f"{w.direction} entry window {status}."
        return base

    def on_spot_price(self, spot: float) -> Optional[str]:
        """
        Tracks max favourable/adverse spot excursion (for SL/target analysis) and checks the
        optional R-multiple target, touch stop and R-trail. Every trigger is recorded in
        `shadow_exits`; an exit reason is returned only for a rule that is switched on.
        """
        pos = self.position
        if pos is None:
            return None
        sign = 1.0 if pos.option_type == "CE" else -1.0
        move = sign * (spot - pos.entry_spot)
        pos.mfe_spot_pts = max(pos.mfe_spot_pts, move)
        pos.mae_spot_pts = min(pos.mae_spot_pts, move)
        if pos.target_spot_level is not None and sign * (spot - pos.target_spot_level) >= 0:
            pos.target_touched = True
            if self.config.enable_r_target:
                return f"R-Target Hit ({self.config.target_r_mult:g}R, spot {spot:.1f} vs target {pos.target_spot_level:.1f})"
        reason: Optional[str] = None
        for name, (enabled, level, label) in self.spot_exit_levels().items():
            if sign * (spot - level) > 0:
                continue
            if name not in pos.shadow_exits:
                pos.shadow_exits[name] = {
                    "level": round(level, 2), "spot": round(spot, 2),
                    "option_price": round(pos.current_option_price, 2), "pnl_rs": round(pos.unrealized_pnl_rs, 2),
                }
            if enabled and reason is None:
                reason = f"{label} (spot {spot:.1f} vs {level:.1f})"
        return reason

    def spot_exit_levels(self) -> dict[str, tuple[bool, float, str]]:
        """Armed spot exits for the open position: name -> (enabled, spot level, label)."""
        pos = self.position
        if pos is None:
            return {}
        cfg = self.config
        sign = 1.0 if pos.option_type == "CE" else -1.0
        risk = abs(pos.entry_spot - pos.sl_spot_level)
        out = {"sl_touch": (cfg.enable_sl_on_touch, pos.sl_spot_level, "SL Touched")}
        if risk > 0 and pos.mfe_spot_pts >= cfg.r_trail_start_r * risk:
            level = pos.entry_spot + sign * (pos.mfe_spot_pts - cfg.r_trail_gap_r * risk)
            out["r_trail"] = (cfg.enable_r_trail, level, f"{cfg.r_trail_gap_r:g}R Trail Hit")
        return out

    def enforced_spot_stop(self) -> Optional[tuple[float, str]]:
        """The switched-on spot exit nearest to price, as (level, label); None when none is armed."""
        levels = [(level, label) for enabled, level, label in self.spot_exit_levels().values() if enabled]
        if self.position is None or not levels:
            return None
        return max(levels) if self.position.option_type == "CE" else min(levels)

    def on_option_tick(self, option_price: float) -> Optional[str]:
        """
        Updates active position P&L on every live tick and checks:
        1. Daily Max Loss circuit breaker
        2. Profit-Jump Lock TSL (e.g., every +₹1,000 profit jump locks profit floor)
        Returns an exit reason string if immediate exit is required, else None.
        """
        if self.position is None:
            return None

        pos = self.position
        pos.current_option_price = option_price
        pnl = pos.unrealized_pnl_rs
        if pnl > pos.peak_pnl_rs:
            pos.peak_pnl_rs = pnl

        # 1. Daily Max Loss Circuit Breaker
        if self.total_daily_pnl_rs <= -abs(self.config.max_daily_loss_rs):
            self.halted_reason = (
                f"Max daily loss limit reached (₹{self.total_daily_pnl_rs:,.2f} <= -₹{self.config.max_daily_loss_rs:,.0f})"
            )
            return self.halted_reason

        # 2. Profit-Jump Lock TSL
        if self.config.enable_profit_jump_tsl and self.config.profit_jump_step_rs > 0:
            step = self.config.profit_jump_step_rs
            gap = self.config.profit_lock_gap_rs
            if pnl >= step:
                jumps = math.floor(pnl / step)
                new_floor = (jumps * step) - gap
                if pos.locked_profit_rs is None or new_floor > pos.locked_profit_rs:
                    pos.locked_profit_rs = new_floor
                    pos.tsl_active = True

            if pos.tsl_active and pos.locked_profit_rs is not None and pnl <= pos.locked_profit_rs:
                return (
                    f"Profit-Jump TSL Triggered (P&L ₹{pnl:,.0f} hit locked floor ₹{pos.locked_profit_rs:,.0f}, "
                    f"peak ₹{pos.peak_pnl_rs:,.0f})"
                )

        return None

    def can_enter_new_trade(self, now_ist: datetime) -> tuple[bool, str]:
        if self.halted_reason:
            return False, self.halted_reason
        if self.total_daily_pnl_rs <= -abs(self.config.max_daily_loss_rs):
            self.halted_reason = f"Max daily loss ₹{self.config.max_daily_loss_rs:,.0f} reached."
            return False, self.halted_reason
        if self.config.max_trades_per_day > 0 and self.day_trades >= self.config.max_trades_per_day:
            return False, f"Max trades/day ({self.config.max_trades_per_day}) reached."
        if self.config.max_losses_per_day > 0 and self.day_losses >= self.config.max_losses_per_day:
            return False, f"Max losses/day ({self.config.max_losses_per_day}) reached."
        if self.config.cooldown_bars_after_loss > 0 and self.last_loss_ts_ms is not None and self.candles:
            bar_ms = max(1, self.config.timeframe_min) * 60_000
            bars_since = max(0, (self.candles[-1].timestamp_ms - self.last_loss_ts_ms) // bar_ms)
            if bars_since <= self.config.cooldown_bars_after_loss:
                return (
                    False,
                    f"Post-loss cooldown ({bars_since}/{self.config.cooldown_bars_after_loss} bars).",
                )
        hhmm = now_ist.strftime("%H:%M")
        if (
            self.config.enable_midday_skip
            and self.config.midday_skip_start_ist <= hhmm <= self.config.midday_skip_end_ist
        ):
            return (
                False,
                f"Midday chop window ({self.config.midday_skip_start_ist}–{self.config.midday_skip_end_ist} IST).",
            )
        if hhmm < self.config.entry_start_ist or hhmm > self.config.entry_end_ist:
            return False, f"Outside entry window ({self.config.entry_start_ist}–{self.config.entry_end_ist} IST)."
        return True, "OK"

    def open_position(
        self,
        *,
        option_type: Literal["CE", "PE"],
        symbol: str,
        instrument_id: int,
        strike: int,
        qty: int,
        lots: int,
        entry_option_price: float,
        signal_candle: Candle,
        quality_score: int,
        now_ist: datetime,
        broker_order_id: Optional[str] = None,
        sl_level: Optional[float] = None,
    ) -> ActivePosition:
        self.trade_counter += 1
        self.day_trades += 1
        self.entry_window = None
        if sl_level is None:
            sl_level = self._default_sl(option_type, signal_candle)
        risk_pts = abs(signal_candle.close - sl_level)
        target = (
            signal_candle.close + self.config.target_r_mult * risk_pts
            if option_type == "CE"
            else signal_candle.close - self.config.target_r_mult * risk_pts
        )
        pos = ActivePosition(
            target_spot_level=target,
            trade_id=self.trade_counter,
            option_type=option_type,
            symbol=symbol,
            instrument_id=instrument_id,
            strike=strike,
            qty=qty,
            lots=lots,
            entry_option_price=entry_option_price,
            current_option_price=entry_option_price,
            entry_spot=signal_candle.close,
            signal_candle_low=signal_candle.low,
            signal_candle_high=signal_candle.high,
            sl_spot_level=sl_level,
            entry_time_ist=now_ist.strftime("%H:%M:%S"),
            quality_score=quality_score,
            broker_order_id=broker_order_id,
        )
        self.position = pos
        return pos

    def reduce_position(self, qty: int, exit_price: float) -> None:
        """Books a partial exit of `qty` units at `exit_price`; the position stays open for the rest."""
        if self.position is None or qty <= 0:
            return
        pos = self.position
        qty = min(int(qty), pos.qty)
        pos.partial_pnl_rs += (exit_price - pos.entry_option_price) * qty
        pos.partial_exit_value_rs += exit_price * qty
        pos.qty -= qty

    def close_position(
        self,
        exit_price: float,
        exit_reason: str,
        now_ist: datetime,
        extra_cost_rs: float = 0.0,
    ) -> Optional[ClosedTrade]:
        """Closes the remaining quantity at `exit_price` (if any) and books the whole trade."""
        if self.position is None:
            return None
        pos = self.position
        if pos.qty > 0:
            self.reduce_position(pos.qty, exit_price)
        closed_qty = max(1, pos.original_qty)
        avg_exit = pos.partial_exit_value_rs / closed_qty
        pnl = pos.partial_pnl_rs - extra_cost_rs
        self.realized_pnl_rs += pnl
        if pnl <= 0:
            self.last_loss_direction = pos.option_type
            self.day_losses += 1
            if self.candles:
                self.last_loss_ts_ms = self.candles[-1].timestamp_ms
            else:
                self.last_loss_ts_ms = int(now_ist.timestamp() * 1000)
        trade = ClosedTrade(
            trade_id=pos.trade_id,
            option_type=pos.option_type,
            symbol=pos.symbol,
            strike=pos.strike,
            qty=pos.original_qty,
            lots=pos.lots,
            entry_time_ist=pos.entry_time_ist,
            exit_time_ist=now_ist.strftime("%H:%M:%S"),
            entry_price=pos.entry_option_price,
            exit_price=round(avg_exit, 2),
            pnl_rs=pnl,
            exit_reason=exit_reason,
            quality_score=pos.quality_score,
            date_ist=now_ist.strftime("%Y-%m-%d"),
        )
        self.closed_trades.append(trade)
        self.position = None
        if self.realized_pnl_rs <= -abs(self.config.max_daily_loss_rs):
            self.halted_reason = f"Max daily loss ₹{self.config.max_daily_loss_rs:,.0f} reached."
        return trade
