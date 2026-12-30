from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Literal


# Weekday F&O holidays from NSE circular FAOP/78112 (22 Dec 2026). Add the 2028 list when NSE publishes it.
NSE_HOLIDAYS = (
    "2026-12-25,2027-01-26,2027-03-10,2027-03-22,2027-03-26,2027-04-14,"
    "2027-04-15,2027-04-19,2027-05-17,2027-06-16,2027-10-29"
)


@dataclass
class BotConfig:
    # Execution mode
    mode: Literal["PAPER", "LIVE"] = "PAPER"
    feed_source: Literal["SIMULATOR", "SAHI"] = "SIMULATOR"

    # Sahi API credentials (loaded from .env or UI; never logged)
    sahi_key_id: str = ""
    sahi_secret: str = ""
    sahi_totp_secret: str = ""

    # Position sizing
    sizing_mode: Literal["FIXED_LOTS", "CAPITAL_BASED", "RISK_BASED"] = "FIXED_LOTS"
    lots: int = 1
    capital_rs: float = 50000.0
    # Buy the option this many strikes (50 points each) in the money; 0 = at the money. The premium per lot rises with it.
    itm_strikes: int = 0
    default_lot_size: int = 65  # Updated dynamically from Sahi scrip master
    # RISK_BASED: lots = floor(risk_per_trade_rs / (SL distance pts x assumed_option_delta x lot size));
    # the trade is skipped when that is below 1 lot.
    risk_per_trade_rs: float = 1500.0
    assumed_option_delta: float = 0.5

    # Risk limits (Max trades: 0 = unlimited; Max loss default ₹5,000)
    max_daily_loss_rs: float = 5000.0
    max_trades_per_day: int = 0  # 0 = No limit

    # Strategy indicators (5-min NIFTY50 Spot, EMA 22 & EMA 44 only)
    timeframe_min: int = 5
    ema_fast: int = 22
    ema_slow: int = 44

    # Quality signal filters
    min_body_ratio: float = 0.40       # Body >= 40% of high-low range
    min_candle_range_pts: float = 12.0 # Skip dead tiny candles
    max_candle_range_pts: float = 65.0 # Skip freak spike candles
    max_recent_crosses: int = 1        # Anti-chop: max crosses in last 6 bars
    chop_lookback_bars: int = 6
    min_ema_slope_pts: float = 1.0     # Minimum EMA 22 directional slope
    touch_tolerance_pts: float = 0.75  # Allows touch-and-break confirmation (only when require_true_cross=False)
    # Fix: a cross must be a real sign change of (EMA22 - EMA44). With False, the tolerance lets the bar
    # after a cross fire the same signal again (a later, more extended second chance).
    require_true_cross: bool = True
    min_quality_score: int = 100       # 0-100 minimum score to fire entry (100 = all 5 checks pass)
    require_ema44_slope: bool = True   # Gate: EMA 44 must slope in trade direction
    ema44_slope_lookback: int = 3      # Lookback bars for EMA 44 slope check
    enable_max_candle_atr_filter: bool = True   # Anti-FOMO: reject crossover spikes > mult * ATR
    max_candle_atr_mult: float = 1.60
    atr_period: int = 14
    # Exclude the overnight gap from true range on each session's first bar (affects ATR and ADX).
    # Off by default: it changes existing filter values and has not been measured.
    session_aware_atr: bool = False
    enable_adx_filter: bool = True              # No-trade chop filter: require ADX >= min_adx
    min_adx: float = 18.0
    adx_period: int = 14
    enable_midday_skip: bool = False            # Optional A/B toggle: skip midday chop window
    midday_skip_start_ist: str = "13:00"
    midday_skip_end_ist: str = "13:59"
    cooldown_bars_after_loss: int = 6           # Post-loss cooldown in 5m bars (0 = disabled)
    max_losses_per_day: int = 2                 # Daily loss-count cap (0 = unlimited)
    max_spread_pct: float = 1.5                 # Live SAHI option bid-ask spread cap % (0 = disabled)

    # ---- Phase 2 filters: all OFF by default and NOT validated on data. Each is evaluated and written to
    # logs/decisions.jsonl on every crossover (shadow mode) whether on or off, for A/B analysis.
    enable_extension_filter: bool = False      # F1: skip if |close - EMA44| > max_extension_atr x ATR
    max_extension_atr: float = 1.25
    enable_prior_run_filter: bool = False      # F2: skip if the last prior_run_bars already moved > x ATR
    prior_run_bars: int = 6
    max_prior_run_atr: float = 2.0
    enable_gap_filter: bool = False            # F6: on a gap day (|gap| >= max_gap_pct) skip until gap_skip_until_ist
    max_gap_pct: float = 0.5
    gap_skip_until_ist: str = "09:45"
    enable_late_entry_cutoff: bool = False     # F5: no entries after late_entry_cutoff_ist (bar close time)
    late_entry_cutoff_ist: str = "14:00"
    enable_expiry_day_cutoff: bool = False     # F4: no entries on weekly expiry day after expiry_day_cutoff_ist
    expiry_day_cutoff_ist: str = "11:00"
    enable_same_dir_block_after_loss: bool = False  # Anti-FOMO: after a loss, same direction blocked until an opposite cross
    # 15-minute trend: CE only when the last closed higher-timeframe candle is above its EMA and that EMA is
    # rising versus htf_slope_lookback candles earlier; PE mirrored. Needs ~3 weeks of warm-up (warmup_days).
    enable_htf_trend_filter: bool = False
    htf_minutes: int = 15
    htf_ema: int = 20
    htf_slope_lookback: int = 2
    # Previous close: CE only above the last close of the previous session, PE only below it.
    enable_prev_close_filter: bool = False
    # No-chase cap: skip any entry (crossover or follow-up) whose close is more than max_chase_atr x ATR
    # beyond EMA 22. Differs from F1 (extension), which measures from EMA 44 at 1.25 ATR.
    enable_no_chase_cap: bool = False
    max_chase_atr: float = 1.0

    # ---- Follow-up entries after a crossover. When the cross bar does not give an entry, a window of
    # followup_window_bars closed bars stays armed while EMA22/44 stay crossed in that direction.
    # Every rule is evaluated and logged to decisions.jsonl on every bar of the window (shadow mode);
    # only rules switched on can enter. All OFF by default and NOT validated on data.
    followup_window_bars: int = 6
    enable_confirm_window_entry: bool = False  # first later bar that passes every cross-bar gate, spread widening
    # Pullback: price dips back to EMA 22 (low <= EMA22 for CE), then a bar closes back beyond EMA 22 in the
    # trend direction with body >= min_body_ratio and a sane range. A close beyond EMA 44 voids it.
    # Stop: beyond the pullback extreme -/+ sl_buffer_pts.
    enable_pullback_entry: bool = False
    # Breakout: a later bar in the trend direction closes beyond the cross bar's high (CE) / low (PE).
    # Stop: the trigger candle low/high -/+ sl_buffer_pts.
    enable_breakout_entry: bool = False

    # Optional fixed target in R multiples of the signal-candle SL distance (off = "let it run")
    enable_r_target: bool = False
    target_r_mult: float = 2.0

    # Stop-loss & trailing exits ("Let Chart Move Run" defaults: TSL Off, EMA22 Trail Off)
    sl_buffer_pts: float = 3.0         # Buffer beyond signal candle low/high
    sl_on_candle_close: bool = True    # Trigger signal-candle SL on 5-min close
    # Exit as soon as spot touches the SL level instead of waiting for the 5-min close.
    enable_sl_on_touch: bool = False
    # Once the trade has moved r_trail_start_r x R in favour, exit when it gives back r_trail_gap_r x R
    # from its best spot (R = entry-to-SL distance).
    enable_r_trail: bool = False
    r_trail_start_r: float = 2.0
    r_trail_gap_r: float = 2.0
    enable_ema22_trail: bool = False   # Optional: trail exit on 5-min close beyond EMA 22
    enable_profit_jump_tsl: bool = False
    profit_jump_step_rs: float = 1000.0  # Every +₹1,000 jump updates TSL floor (when enabled)
    profit_lock_gap_rs: float = 500.0    # Distance behind jump step (when enabled)
    broker_catastrophe_sl_pct: float = 30.0  # Hard broker SL safety net in LIVE mode

    # LIVE: exit when the option has had no price (stream or polled quote) for this long; 0 = never
    option_stale_exit_sec: int = 60

    # Transaction costs (itemised; see costs.py). Deducted from PAPER and LIVE P&L and the daily loss check.
    brokerage_per_order_rs: float = 20.0
    stt_sell_pct: float = 0.15
    exchange_txn_pct: float = 0.03503
    sebi_fee_pct: float = 0.0001
    stamp_duty_buy_pct: float = 0.003
    gst_pct: float = 18.0
    # PAPER fills: buy at ask / sell at bid when the quote has them, else LTP -/+ this many option points
    paper_slippage_pts: float = 0.5

    # Durable journals (trades.jsonl / trades.csv / decisions.jsonl); relative paths are under the app folder
    journal_dir: str = "logs"

    # Intraday session timing (IST)
    entry_start_ist: str = "09:20"
    entry_end_ist: str = "14:45"
    square_off_ist: str = "15:15"
    use_next_expiry_after_1300: bool = True
    # NSE trading holidays, comma-separated YYYY-MM-DD (watchdog stays quiet; expiry calendar shifts)
    market_holidays: str = NSE_HOLIDAYS
    # Calendar days of 5-min history loaded on each Sahi connect
    warmup_days: int = 5
    # Stop after this many consecutive Sahi connect failures (0 = retry forever)
    max_connect_failures: int = 10

    def holiday_set(self) -> set[str]:
        return {d.strip() for d in self.market_holidays.split(",") if d.strip()}

    def to_public_dict(self) -> dict:
        data = asdict(self)
        # Mask secrets before sending to UI
        data["sahi_secret"] = "••••••••" if self.sahi_secret else ""
        data["sahi_totp_secret"] = "••••••••" if self.sahi_totp_secret else ""
        return data

    def validate(self) -> list[str]:
        import re

        errors: list[str] = []
        if self.max_daily_loss_rs <= 0:
            errors.append("Max daily loss must be greater than ₹0.")
        if self.sizing_mode == "FIXED_LOTS" and self.lots < 1:
            errors.append("Lots must be at least 1.")
        if self.sizing_mode == "CAPITAL_BASED" and self.capital_rs < 5000:
            errors.append("Capital must be at least ₹5,000.")
        if self.sizing_mode == "RISK_BASED" and self.risk_per_trade_rs <= 0:
            errors.append("Risk per trade must be greater than ₹0.")
        if not (0.05 <= self.assumed_option_delta <= 1.0):
            errors.append("Assumed option delta must be between 0.05 and 1.0.")
        if self.ema_fast >= self.ema_slow:
            errors.append("Fast EMA must be smaller than Slow EMA.")
        if not (0 <= self.min_quality_score <= 100):
            errors.append("Min quality score must be between 0 and 100.")
        if self.sl_buffer_pts < 0:
            errors.append("SL buffer cannot be negative.")
        if not (0.0 < self.min_body_ratio <= 1.0):
            errors.append("Min body ratio must be in (0, 1].")
        if self.min_candle_range_pts <= 0 or self.min_candle_range_pts >= self.max_candle_range_pts:
            errors.append("Min candle range must be > 0 and smaller than max candle range.")
        if self.atr_period < 2 or self.adx_period < 2:
            errors.append("ATR and ADX periods must be at least 2.")
        if self.max_candle_atr_mult <= 0:
            errors.append("Max candle ATR multiplier must be greater than 0.")
        if self.min_adx < 0:
            errors.append("Min ADX cannot be negative.")
        if self.cooldown_bars_after_loss < 0 or self.max_losses_per_day < 0:
            errors.append("Cooldown bars and max losses per day cannot be negative.")
        if min(self.brokerage_per_order_rs, self.stt_sell_pct, self.exchange_txn_pct, self.sebi_fee_pct,
               self.stamp_duty_buy_pct, self.gst_pct, self.paper_slippage_pts) < 0:
            errors.append("Cost rates and paper slippage cannot be negative.")
        if min(self.max_extension_atr, self.max_prior_run_atr, self.max_gap_pct) <= 0 or self.prior_run_bars < 1:
            errors.append("Phase 2 filter thresholds must be positive (prior_run_bars >= 1).")
        if not (1 <= self.followup_window_bars <= 24):
            errors.append("Follow-up window must be 1-24 bars.")
        if self.max_chase_atr <= 0:
            errors.append("Max chase (ATR multiple) must be greater than 0.")
        if self.target_r_mult <= 0:
            errors.append("Target R multiple must be greater than 0.")
        if self.max_spread_pct < 0:
            errors.append("Max spread % cannot be negative.")
        if not self.sl_on_candle_close and not self.enable_sl_on_touch:
            errors.append("Turn on at least one stop: sl_on_candle_close or enable_sl_on_touch.")
        if not (0 <= self.broker_catastrophe_sl_pct < 100):
            errors.append("Broker catastrophe SL % must be from 0 to below 100.")
        if self.mode == "LIVE" and self.broker_catastrophe_sl_pct <= 0:
            errors.append("LIVE mode requires a broker catastrophe SL (broker_catastrophe_sl_pct > 0).")
        if self.option_stale_exit_sec < 0:
            errors.append("option_stale_exit_sec cannot be negative.")
        if self.r_trail_start_r <= 0 or self.r_trail_gap_r <= 0:
            errors.append("R-trail start and gap must be greater than 0.")
        if self.htf_minutes <= self.timeframe_min or self.htf_minutes % max(1, self.timeframe_min):
            errors.append("Higher timeframe must be a larger multiple of the candle timeframe.")
        if self.htf_ema < 2 or self.htf_slope_lookback < 1:
            errors.append("Higher-timeframe EMA must be at least 2 and its slope lookback at least 1.")
        if not (0 <= self.itm_strikes <= 5):
            errors.append("In-the-money strikes must be 0-5.")
        if not (1 <= self.warmup_days <= 60):
            errors.append("Warm-up must be 1-60 days.")
        if self.enable_profit_jump_tsl and self.profit_jump_step_rs < 100:
            errors.append("Profit jump step must be at least ₹100.")
        if self.enable_profit_jump_tsl and self.profit_lock_gap_rs < 0:
            errors.append("Profit lock gap cannot be negative.")
        hhmm_re = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
        for label, val in (
            ("entry_start_ist", self.entry_start_ist),
            ("entry_end_ist", self.entry_end_ist),
            ("square_off_ist", self.square_off_ist),
            ("midday_skip_start_ist", self.midday_skip_start_ist),
            ("midday_skip_end_ist", self.midday_skip_end_ist),
            ("gap_skip_until_ist", self.gap_skip_until_ist),
            ("late_entry_cutoff_ist", self.late_entry_cutoff_ist),
            ("expiry_day_cutoff_ist", self.expiry_day_cutoff_ist),
        ):
            if not hhmm_re.match(val):
                errors.append(f"{label} must be HH:MM (24h).")
        if hhmm_re.match(self.entry_start_ist) and hhmm_re.match(self.entry_end_ist) and hhmm_re.match(self.square_off_ist):
            if not (self.entry_start_ist < self.entry_end_ist <= self.square_off_ist):
                errors.append("Session times must satisfy entry_start_ist < entry_end_ist <= square_off_ist.")
        for d in self.holiday_set():
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
                errors.append(f"market_holidays entry '{d}' must be YYYY-MM-DD.")
        if self.max_connect_failures < 0:
            errors.append("max_connect_failures cannot be negative.")
        if self.mode == "LIVE" and self.feed_source != "SAHI":
            errors.append("LIVE mode requires feed_source='SAHI'.")
        if self.feed_source == "SAHI" and (not self.sahi_key_id or not self.sahi_secret):
            errors.append("Sahi API key_id and secret are required for SAHI feed.")
        return errors
