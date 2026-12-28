from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

from alerts import Alerter, run_heartbeat
from config import BotConfig
from costs import rates_from_config, round_trip_charges
from journal import Journal
from security import DashboardAuthMiddleware, check_bind_allowed
from sahi_client import (
    ENTRY_QUOTE_RETRIES,
    DEFAULT_NIFTY_FREEZE_QTY, TERMINAL_STATUSES, MarketSimulator, SahiBrokerAdapter, SLPlacementError, is_network_error,
)
from strategy import ActivePosition, Candle, CandleAggregator, ClosedTrade, EMASniperStrategy, IST

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("sahi_sniper.app")

BASE_DIR = Path(__file__).resolve().parent


def _write_atomic(path: Path, text: str) -> None:
    """Replaces `path` only once the new content is safely on disk."""
    tmp_path = path.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    tmp_path.replace(path)


def _ist_date(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=IST).strftime("%Y-%m-%d")


def _is_today(ts_ms: int) -> bool:
    return _ist_date(ts_ms) == datetime.now(IST).strftime("%Y-%m-%d")


def _coerce_like(current: Any, value: Any) -> Any:
    """Coerces a JSON value to the type of the existing config field."""
    if isinstance(current, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in ("true", "1", "yes", "on", "false", "0", "no", "off"):
            return value.strip().lower() in ("true", "1", "yes", "on")
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        raise ValueError("expected a boolean")
    if isinstance(current, int):
        f = float(value)
        if not f.is_integer():
            raise ValueError("expected a whole number")
        return int(f)
    if isinstance(current, float):
        f = float(value)
        if f != f or f in (float("inf"), float("-inf")):
            raise ValueError("expected a finite number")
        return f
    if isinstance(current, str):
        if not isinstance(value, str):
            raise ValueError("expected text")
        return value
    return value


# Never written to the settings file: credentials come from .env, and mode/feed are chosen per start
# so that a restart can never switch real-money trading on by itself.
UNSAVED_SETTINGS = ("mode", "feed_source", "sahi_key_id", "sahi_secret", "sahi_totp_secret")


RECHECKED_HALTS = (
    "Cannot verify restored position", "Untracked broker", "Broker shows a SHORT", "Broker still holds", "Unreconciled BUY",
)


class StateUnreadable(ValueError):
    """The saved state and its backup exist but cannot be read."""


class ExitDeferred(RuntimeError):
    """The exit could not be completed safely now; it stays pending and is retried."""


# Seconds without a tick before a forced reconnect; doubles after each one until a tick arrives.
STALE_FIRST_SEC = 20.0
STALE_MAX_SEC = 300.0
STALE_MAX_HOLDING_SEC = 60.0


class BotRuntime:
    def __init__(self, state_path: Optional[Path] = None) -> None:
        key_id = os.getenv("SAHI_KEY_ID", "").strip()
        secret = os.getenv("SAHI_SECRET", "").strip()
        totp = os.getenv("SAHI_TOTP_SECRET", "").strip()
        default_feed = os.getenv("FEED_SOURCE", "").strip().upper()
        if default_feed not in ("SAHI", "SIMULATOR"):
            default_feed = "SAHI" if (key_id and secret) else "SIMULATOR"

        self.config = BotConfig(
            mode="PAPER",
            feed_source=default_feed,  # type: ignore[arg-type]
            sahi_key_id=key_id,
            sahi_secret=secret,
            sahi_totp_secret=totp,
        )
        self.strategy = EMASniperStrategy(self.config)
        self.aggregator = CandleAggregator(self.config.timeframe_min)
        self.broker: Optional[SahiBrokerAdapter] = None
        self.simulator: Optional[MarketSimulator] = None

        self.running = False
        self.status_text = "IDLE"
        self.last_spot = 0.0
        self.last_tick_time = "--:--:--"
        self.events: deque[dict] = deque(maxlen=150)
        self.alerter = Alerter.from_env()

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._watchdog_thread: Optional[threading.Thread] = None
        self._active_contract: Optional[dict] = None
        self._order_in_flight = False
        self._last_tick_monotonic = 0.0  # last tick, or the last (re)connect if later
        self._last_real_tick = 0.0
        self._stale_after = STALE_FIRST_SEC
        self._silence_alerted = False
        self._pending_exit_reason: Optional[str] = None
        self._pending_exit_attempts = 0
        self._pending_exit_next_try = 0.0
        self._last_closed_context: dict = {}
        self._journal_obj: Optional[Journal] = None
        self._last_sl_poll = 0.0
        self._sl_failures = 0
        self._sl_next_try = 0.0
        self._last_option_price_mono = 0.0
        self._option_feed_silent = False
        # LIVE BUY sent whose result is not booked yet; saved before the order so a crash cannot lose it
        self._pending_entry: Optional[dict] = None
        self._manage_only = False  # resumed after a restart: manage the open position, take no entries
        self._live_session = False  # LIVE was started and not stopped by the user or a halt
        self._last_live_symbol: Optional[str] = None
        self._position_mismatches = 0
        self._last_audit = float("-inf")
        self._last_bar_ts_ms: Optional[int] = None
        self._entry_features: dict = {}
        self._session_date_ist = datetime.now(IST).strftime("%Y-%m-%d")
        self._state_path = state_path or (Path(os.getenv("EMA_BOT_STATE_DIR") or BASE_DIR) / "bot_state.json")
        self._load_settings()
        self._load_persisted_state()

    def _settings_file(self) -> Path:
        return self._state_path.with_name(f"{self._state_path.stem}_settings.json")

    def _load_settings(self) -> None:
        """Applies the dashboard settings saved by update_config; an invalid file falls back to defaults."""
        path = self._settings_file()
        if not path.exists():
            return
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            candidate = dataclasses.replace(self.config)
            for key, value in saved.items():
                if key not in UNSAVED_SETTINGS and hasattr(candidate, key):
                    setattr(candidate, key, _coerce_like(getattr(candidate, key), value))
            errors = candidate.validate()
            if errors:
                raise ValueError(" | ".join(errors))
        except Exception as exc:
            self.log_event("ERROR", f"Saved settings in {path.name} not applied, using defaults: {exc}")
            return
        self.config = candidate
        self.strategy.config = candidate
        if saved:
            self.log_event("INFO", "Loaded saved settings: " + ", ".join(f"{k}={v}" for k, v in saved.items()))

    def _save_settings(self) -> None:
        """Stores only values that differ from the defaults, so later default changes still take effect."""
        defaults = asdict(BotConfig())
        changed = {k: v for k, v in asdict(self.config).items() if k not in UNSAVED_SETTINGS and v != defaults[k]}
        try:
            _write_atomic(self._settings_file(), json.dumps(changed, indent=2))
        except Exception as exc:
            self.log_event("ERROR", f"Settings apply until the next restart only; saving failed: {exc}")

    def _save_state(self) -> None:
        try:
            with self._lock:
                payload = {
                    "date_ist": self._session_date_ist,
                    "mode": self.config.mode,
                    "feed_source": self.config.feed_source,
                    "realized_pnl_rs": self.strategy.realized_pnl_rs,
                    "trade_counter": self.strategy.trade_counter,
                    "day_losses": self.strategy.day_losses,
                    "day_trades": self.strategy.day_trades,
                    "last_loss_direction": self.strategy.last_loss_direction,
                    "last_loss_ts_ms": self.strategy.last_loss_ts_ms,
                    "halted_reason": self.strategy.halted_reason,
                    "active_contract": self._active_contract,
                    "pending_entry": self._pending_entry,
                    "last_bar_ts_ms": self._last_bar_ts_ms,
                    "live_session": self._live_session,
                    "position": asdict(self.strategy.position) if self.strategy.position else None,
                    "closed_trades": [asdict(t) for t in self.strategy.closed_trades],
                }
            path = self._state_file()
            text = json.dumps(payload, indent=2)
            _write_atomic(path, text)
            if payload["mode"] == "LIVE":
                _write_atomic(self._backup_file(path), text)
        except Exception as exc:
            self.log_event("ERROR", f"Failed to persist state to {self._state_file()}: {exc}")

    def _state_file(self, mode: Optional[str] = None, feed: Optional[str] = None) -> Path:
        """One state file per mode+feed, so a PAPER run can never overwrite LIVE state."""
        mode = (mode or self.config.mode).lower()
        feed = (feed or self.config.feed_source).lower()
        base = self._state_path
        return base.with_name(f"{base.stem}_{mode}_{feed}{base.suffix or '.json'}")

    @staticmethod
    def _backup_file(path: Path) -> Path:
        return path.with_name(path.stem + "_backup" + path.suffix)

    def _read_state(self, path: Path) -> Optional[dict]:
        """State from `path`, else from its backup. None when there is none; raises when neither can be read."""
        if not path.exists():
            return None
        errors = []
        for candidate in (path, self._backup_file(path)):
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
                errors.append(f"{candidate.name}: not a JSON object")
            except (OSError, ValueError) as exc:
                errors.append(f"{candidate.name}: {exc}")
        raise StateUnreadable("State file and backup unreadable: " + "; ".join(errors))

    def _unfinished_live_state(self) -> Optional[str]:
        """Describes a LIVE trade the bot has not finished (any date), or None. Unreadable state counts as one."""
        try:
            data = self._read_state(self._state_file("LIVE", "SAHI"))
        except StateUnreadable as exc:
            return f"unknown: {exc}"
        if data:
            if data.get("position"):
                return str(data["position"].get("symbol") or "unknown")
            if data.get("pending_entry") and data.get("date_ist") == datetime.now(IST).strftime("%Y-%m-%d"):
                return f"unconfirmed BUY {data['pending_entry'].get('symbol')}"
        return None

    def _live_session_interrupted(self) -> bool:
        """True when LIVE was running today and the process went away without a stop."""
        try:
            data = self._read_state(self._state_file("LIVE", "SAHI")) or {}
        except StateUnreadable:
            return False
        return bool(data.get("live_session")) and data.get("date_ist") == datetime.now(IST).strftime("%Y-%m-%d")

    def _load_persisted_state(self) -> None:
        path = self._state_file()
        try:
            data = self._read_state(path)
        except StateUnreadable as exc:
            self.log_event("ERROR", str(exc))
            return
        if data is None:
            return
        today = datetime.now(IST).strftime("%Y-%m-%d")
        if data.get("date_ist") != today:
            if self.config.mode == "LIVE" and data.get("mode") == "LIVE" and data.get("position"):
                # Daily counters are stale, but the position must be checked against the broker.
                with self._lock:
                    self._active_contract = data.get("active_contract")
                    self.strategy.position = ActivePosition.from_saved(data["position"])
                self.log_event("ERROR", f"Position from {data.get('date_ist')} was never closed in the bot; checking the broker.")
            return
        if data.get("mode") and data.get("mode") != self.config.mode:
            return
        if data.get("feed_source") and data.get("feed_source") != self.config.feed_source:
            return
        with self._lock:
            self._session_date_ist = today
            self.strategy.realized_pnl_rs = float(data.get("realized_pnl_rs") or 0.0)
            self.strategy.trade_counter = int(data.get("trade_counter") or 0)
            self.strategy.day_losses = int(data.get("day_losses") or 0)
            self.strategy.last_loss_ts_ms = data.get("last_loss_ts_ms")
            self.strategy.last_loss_direction = data.get("last_loss_direction")
            halted = data.get("halted_reason")
            # Halts about the broker's positions are re-checked on every LIVE connect, not remembered.
            self.strategy.halted_reason = None if halted and halted.startswith(RECHECKED_HALTS) else halted
            self._active_contract = data.get("active_contract")
            self._pending_entry = data.get("pending_entry")
            self._last_bar_ts_ms = data.get("last_bar_ts_ms")
            self.strategy.closed_trades = [
                ClosedTrade(**row) for row in (data.get("closed_trades") or [])
            ]
            pos_data = data.get("position")
            self.strategy.position = ActivePosition.from_saved(pos_data) if pos_data else None
            self.strategy.day_trades = int(
                data.get("day_trades")
                if data.get("day_trades") is not None
                else len(self.strategy.closed_trades) + (1 if self.strategy.position else 0)
            )
            if self.strategy.position or self.strategy.closed_trades:
                self.log_event(
                    "INFO",
                    f"Restored today's state: P&L=₹{self.strategy.realized_pnl_rs:+,.2f}, "
                    f"Trades={len(self.strategy.closed_trades)}, OpenPos={self.strategy.position.symbol if self.strategy.position else 'None'}",
                )

    def _rollover_session_if_needed(self, now_ist: datetime) -> None:
        today = now_ist.strftime("%Y-%m-%d")
        if today == self._session_date_ist:
            return
        self._session_date_ist = today
        self.strategy.reset_daily_state()
        self.strategy.closed_trades = []
        self._save_state()
        self.log_event("INFO", f"Session rolled over to {today}; daily P&L and halt reset.", now_ist)

    def log_event(self, level: str, message: str, ts: Optional[datetime] = None) -> None:
        t = (ts or datetime.now(IST)).strftime("%H:%M:%S")
        with self._lock:
            self.events.appendleft({"time": t, "level": level, "message": message})
        logger.info("[%s] %s", level, message)
        # Simulator events are not worth waking anyone for.
        if self.config.feed_source == "SAHI" and (level in ("ERROR", "TRADE") or message.startswith("Bot st")):
            mark = {"ERROR": "🔴", "TRADE": "💹"}.get(level, "ℹ️")
            self.alerter.notify(f"{mark} EMA bot [{self.config.mode}] {t}\n{message}", dedupe=level == "ERROR")

    def healthy(self) -> bool:
        """For the heartbeat: running, and receiving ticks while the market is open."""
        if not self.running:
            return False
        now_ist = datetime.now(IST)
        if (now_ist.weekday() >= 5 or now_ist.strftime("%Y-%m-%d") in self.config.holiday_set()
                or not "09:20" <= now_ist.strftime("%H:%M") < "15:30"):
            return True
        return self.config.feed_source != "SAHI" or time.monotonic() - self._last_real_tick < 120.0

    def update_config(self, payload: dict[str, Any]) -> BotConfig:
        """Validates a copy with coerced types and swaps it in only if valid (never half-applied)."""
        with self._lock:
            if self.running:
                raise ValueError("Stop the bot before modifying settings.")
            candidate = dataclasses.replace(self.config)
            errors: list[str] = []
            for key, value in payload.items():
                if not hasattr(candidate, key):
                    continue
                if key in ("sahi_secret", "sahi_totp_secret") and isinstance(value, str) and "••" in value:
                    continue
                try:
                    setattr(candidate, key, _coerce_like(getattr(candidate, key), value))
                except (TypeError, ValueError):
                    errors.append(f"{key}: invalid value {value!r}")
            errors.extend(candidate.validate())
            if errors:
                raise ValueError(" | ".join(errors))
            self.config = candidate
            self.strategy.config = self.config
            self._save_settings()
            return self.config

    def resume_or_autostart(self, auto_start_paper: bool) -> None:
        """
        Server start: a recorded LIVE position is always picked up again (managing it only, no new
        entries). Otherwise PAPER starts if enabled. LIVE itself is only ever started by the user.
        """
        unfinished = self._unfinished_live_state()
        if unfinished:
            before = (self.config.mode, self.config.feed_source)
            try:
                self.config.mode, self.config.feed_source = "LIVE", "SAHI"
                self.start(manage_only=True)
                self.log_event("ERROR", f"Server restarted with a LIVE trade recorded ({unfinished}). Managing it; no new entries.")
            except Exception as exc:
                self.config.mode, self.config.feed_source = before
                self.log_event(
                    "ERROR", f"LIVE trade recorded ({unfinished}) but the bot cannot manage it: {exc} "
                    "CHECK THE BROKER TERMINAL NOW.")
            return
        if self._live_session_interrupted():
            self.log_event("ERROR", "Server restarted while LIVE was running. LIVE is now OFF; start it again from the dashboard.")
        if auto_start_paper:
            self.config.mode = "PAPER"
            self.start()

    def start(self, manage_only: bool = False) -> None:
        with self._lock:
            if self.running:
                return
            errors = self.config.validate()
            if errors:
                raise ValueError(" | ".join(errors))
            if self.config.mode == "LIVE" and os.getenv("ALLOW_LIVE_TRADING", "").strip().lower() not in ("1", "true", "yes"):
                raise ValueError(
                    "LIVE mode is disabled on this server. Set ALLOW_LIVE_TRADING=true in .env and restart to allow it."
                )
            if self.config.mode != "LIVE":
                live_symbol = self._unfinished_live_state()
                if live_symbol:
                    raise ValueError(
                        f"A LIVE position ({live_symbol}) is recorded. Start in LIVE mode so the bot "
                        "reconciles and manages it, or flatten it at the broker and delete the LIVE state file."
                    )

            self.strategy = EMASniperStrategy(self.config)
            self._active_contract = None
            self._pending_entry = None
            self._last_bar_ts_ms = None
            self._last_live_symbol = None
            self._position_mismatches = 0
            self._manage_only = manage_only
            self._load_persisted_state()
            self.aggregator = CandleAggregator(self.config.timeframe_min)
            self._stop_event.clear()
            self._order_in_flight = False
            self._last_tick_monotonic = self._last_real_tick = time.monotonic()
            self._stale_after = STALE_FIRST_SEC
            self._silence_alerted = False
            self._last_option_price_mono = time.monotonic()
            self._option_feed_silent = False
            self.running = True
            self.status_text = f"RUNNING ({self.config.mode} / {self.config.feed_source})" + (
                " - managing open position only" if manage_only else "")
            self._live_session = self.config.mode == "LIVE" and not manage_only
            if self.config.mode == "LIVE":
                self._save_state()

            target = self._run_simulator_loop if self.config.feed_source == "SIMULATOR" else self._run_sahi_loop
            self._thread = threading.Thread(target=target, daemon=True)
            self._thread.start()
            if self.config.feed_source == "SAHI":
                self._watchdog_thread = threading.Thread(target=self._run_feed_watchdog, daemon=True)
                self._watchdog_thread.start()
            self.log_event(
                "INFO",
                f"Bot started | Mode={self.config.mode} | Feed={self.config.feed_source} | "
                f"MaxLoss=₹{self.config.max_daily_loss_rs:,.0f} | Sizing={self.config.sizing_mode}",
            )

    def stop(self, reason: str = "Stopped by user", server_shutdown: bool = False) -> None:
        # Signal the worker threads before taking the lock so a stop is never queued behind an order.
        self._stop_event.set()
        with self._lock:
            if not self.running:
                return
            if self.strategy.position is not None:
                self.log_event(
                    "ERROR",
                    f"Bot stopping WITH AN OPEN POSITION ({self.strategy.position.symbol}); "
                    "only the broker-side catastrophe SL (LIVE) protects it now.",
                )
            if self.broker is not None:
                self.broker.stop_stream()
            self.running = False
            self.status_text = f"STOPPED ({reason})"
            if self.config.mode == "LIVE" and not server_shutdown:
                self._live_session = False
                self._save_state()
            self.log_event("WARN", f"Bot stopped: {reason}")

    def stop_flat(self, reason: str = "Stopped from dashboard") -> tuple[bool, str]:
        """Kill switch: square off any open position first; only stop once flat."""
        if self.strategy.position is not None:
            self.manual_square_off()
        with self._lock:
            if self._pending_entry is not None:
                return False, (
                    f"A BUY on {self._pending_entry['symbol']} is still unconfirmed; bot kept running to manage it "
                    "if it filled. Check the broker terminal."
                )
            if self.strategy.position is not None:
                return False, (
                    f"Exit for {self.strategy.position.symbol} did not complete; bot kept running so it "
                    "can retry. Check the broker terminal."
                )
        self.stop(reason)
        return True, self.status_text

    def manual_square_off(self) -> Optional[dict]:
        with self._lock:
            if self.strategy.position is None:
                return None
            if self._order_in_flight:
                self.log_event("WARN", "Manual square-off requested while another order is in flight; retrying briefly.")
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            with self._lock:
                if self.strategy.position is None:
                    return None
                if not self._order_in_flight:
                    now_ist = datetime.now(IST)
                    reason = self._pending_exit_reason or "Manual Emergency Square-Off"
                    self._clear_pending_exit()
                    trade = self._execute_exit(reason, now_ist)
                    return trade.to_dict() if trade else None
            time.sleep(0.15)
        self.log_event("ERROR", "Manual square-off timed out waiting for in-flight order.")
        return None

    def _run_simulator_loop(self) -> None:
        try:
            sim = MarketSimulator()
            self.simulator = sim
            warmup = sim.build_warmup_candles(60)
            with self._lock:
                self.strategy.load_history(warmup)
                self.last_spot = warmup[-1].close
                self.log_event("INFO", f"Loaded {len(warmup)} warmup 5-min candles. Ready for live signals.")

            while not self._stop_event.is_set():
                spot, ts_ms, sim_dt = sim.next_tick()
                self._handle_spot_tick(spot, ts_ms, sim_dt)
                if self.strategy.halted_reason and self.strategy.position is None:
                    self.stop(self.strategy.halted_reason)
                    break
                time.sleep(0.6)
        except Exception as exc:
            self.log_event("ERROR", f"Simulator error: {exc}")
            self.stop(f"Error: {exc}")

    def _run_feed_watchdog(self) -> None:
        while not self._stop_event.wait(5.0):
            now_ist = datetime.now(IST)
            hhmm = now_ist.strftime("%H:%M")
            if not ("09:15" <= hhmm <= "15:30"):
                continue
            if now_ist.weekday() >= 5 or now_ist.strftime("%Y-%m-%d") in self.config.holiday_set():
                continue  # market closed: no ticks expected, don't force reconnects
            with self._lock:
                elapsed = time.monotonic() - self._last_tick_monotonic
                has_pos = self.strategy.position is not None
                broker = self.broker
                flushed = self.aggregator.flush_if_elapsed(int(now_ist.timestamp() * 1000))
                if flushed is not None:
                    self._process_closed_candle(flushed, now_ist)
                if self.strategy.position is not None:
                    if self._pending_exit_reason:
                        self._maybe_retry_pending_exit(now_ist)
                    elif hhmm >= self.config.square_off_ist and not self._order_in_flight:
                        # Clock-driven square-off: does not depend on a spot tick arriving.
                        self._execute_exit(f"Auto Square-Off ({self.config.square_off_ist} IST, watchdog)", now_ist)
            self._resolve_pending_entry(now_ist)
            self._check_option_price_age(now_ist)
            self._poll_catastrophe_sl(now_ist)
            self._audit_position(now_ist)
            self._ensure_broker_sl(now_ist)
            longest_wait = STALE_MAX_HOLDING_SEC if has_pos else STALE_MAX_SEC
            if elapsed > min(self._stale_after, longest_wait) and broker is not None:
                silent = time.monotonic() - self._last_real_tick
                # Wait longer each time, because a dead feed is rarely fixed by reconnecting faster.
                self._stale_after = min(self._stale_after * 2, longest_wait)
                if silent > 120.0 and not self._silence_alerted:
                    self._silence_alerted = True
                    self.log_event("ERROR", f"No NIFTY prices from Sahi for {silent:.0f}s; still reconnecting.", now_ist)
                self.log_event(
                    "WARN",
                    f"Feed stale ({elapsed:.0f}s without ticks{' while holding position' if has_pos else ''}); forcing reconnect.",
                    now_ist,
                )
                broker.stop_stream()

    def _run_sahi_loop(self) -> None:
        backoff = 2.0
        connect_failures = 0
        while not self._stop_event.is_set():
            try:
                broker = SahiBrokerAdapter(self.config)
                self.broker = broker
                with self._lock:
                    self.aggregator.mark_gap()
                try:
                    profile = broker.connect()
                except Exception as exc:
                    if is_network_error(exc):
                        raise  # an outage at Sahi or on the network ends by itself; keep retrying
                    connect_failures += 1
                    managing = self.config.mode == "LIVE" and (self.strategy.position or self._pending_entry)
                    if not managing and self.config.max_connect_failures > 0 and connect_failures >= self.config.max_connect_failures:
                        self.log_event(
                            "ERROR",
                            f"Sahi connect failed {connect_failures} times in a row: {exc}. Stopping instead of "
                            "retrying forever.",
                        )
                        self.stop("Repeated Sahi connection failures")
                        return
                    raise
                connect_failures = 0
                self.log_event("INFO", f"Authenticated with Sahi API ({profile.get('name', 'Account')}).")

                if broker.nifty_instrument_id is None:
                    raise RuntimeError("NIFTY 50 instrument id not resolved from the scrip master.")
                warmup = broker.fetch_historical_candles(broker.nifty_instrument_id, days=self.config.warmup_days)
                missed: list = []
                with self._lock:
                    if warmup:
                        # Bars that closed while the bot was disconnected must still be checked for a stop or
                        # a reversal, so they are replayed below instead of being loaded as plain history.
                        seen = self.strategy.candles[-1].timestamp_ms if self.strategy.candles else self._last_bar_ts_ms
                        if seen:
                            missed = [c for c in warmup if c.timestamp_ms > seen and _is_today(c.timestamp_ms)]
                        merged = {c.timestamp_ms: c for c in self.strategy.candles}
                        for c in warmup[: len(warmup) - len(missed)]:
                            merged.setdefault(c.timestamp_ms, c)
                        ordered = [merged[ts] for ts in sorted(merged)]
                        self.strategy.load_history(ordered)
                        self._journal_bars(warmup, "history")
                        self.last_spot = warmup[-1].close
                        self.log_event("INFO", f"Loaded {len(warmup)} historical 5-min NIFTY candles from Sahi.")
                    else:
                        self.log_event(
                            "WARN",
                            "0 historical candles returned from Sahi; bot will warm up live (~46 five-min bars) before trading.",
                        )
                if self.config.mode == "LIVE":
                    self._reconcile_with_broker(broker)
                    self._stop_if_halted_and_flat()
                    if self._stop_event.is_set():
                        return
                self._process_missed_bars(missed, datetime.now(IST))

                def on_tick(iid: int, ltp: float, ts_ms: int) -> None:
                    if self._stop_event.is_set():
                        return
                    now_ist = datetime.fromtimestamp(ts_ms / 1000.0, tz=IST)
                    if iid == broker.nifty_instrument_id:
                        # Only spot ticks count: option ticks must not hide a dead NIFTY stream.
                        nonlocal backoff
                        backoff = 2.0
                        with self._lock:
                            self._last_tick_monotonic = self._last_real_tick = time.monotonic()
                            self._stale_after = STALE_FIRST_SEC
                            self._silence_alerted = False
                        self._handle_spot_tick(ltp, ts_ms, now_ist)
                    elif self.strategy.position and iid == self.strategy.position.instrument_id:
                        self._option_feed_silent = False
                        self._handle_option_tick(ltp, now_ist)

                sub_ids = [broker.nifty_instrument_id]
                with self._lock:
                    if self.strategy.position is not None:
                        sub_ids.append(self.strategy.position.instrument_id)
                self._last_tick_monotonic = time.monotonic()
                broker.start_tick_stream(sub_ids, on_tick)
                if not self._stop_event.is_set():
                    self.log_event("WARN", "Sahi tick stream ended unexpectedly; reconnecting...")
            except Exception as exc:
                self.log_event("ERROR", f"Sahi feed error: {exc}")
                if self._stop_event.is_set():
                    break
            if self._stop_event.wait(backoff):
                break
            backoff = min(30.0, backoff * 2.0)

    def _poll_catastrophe_sl(self, now_ist: datetime, min_interval_sec: float = 5.0) -> None:
        """
        LIVE: checks the broker stops between exits. Books fills, drops dead stops (which
        _ensure_broker_sl then replaces) and exits when the price fell past a stop without filling it.
        """
        with self._lock:
            pos = self.strategy.position
            broker = self.broker
            if (
                self.config.mode != "LIVE" or pos is None or broker is None or not pos.sl_orders
                or self._order_in_flight or time.monotonic() - self._last_sl_poll < min_interval_sec
            ):
                return
            self._last_sl_poll = time.monotonic()
            orders = list(pos.sl_orders)
        details = {o["id"]: broker.get_order_detail_safe(o["id"]) or {} for o in orders}
        ltp = float((broker.get_quote_safe(pos.instrument_id) or {}).get("ltp") or 0)
        with self._lock:
            if self.strategy.position is not pos or self._order_in_flight:
                return
            filled_now = 0
            jumped = False
            for order in orders:
                if order not in pos.sl_orders:
                    continue
                detail = details[order["id"]]
                status = detail.get("status", "")
                filled = int(detail.get("filled_qty") or 0)
                avg = float(detail.get("avg_price") or 0) / 100.0
                if status in TERMINAL_STATUSES:
                    pos.sl_orders.remove(order)
                    if filled > 0:
                        filled_now += filled
                        self.strategy.reduce_position(filled, avg or pos.current_option_price)
                    else:
                        self.log_event(
                            "ERROR", f"Catastrophe SL {order['id']} is {status}; {pos.symbol} has no broker-side SL for "
                            f"{order['qty']} qty.", now_ist)
                elif status and 0 < ltp < float(order.get("trigger") or 0):
                    jumped = True
            self._save_state()
            if filled_now and pos.qty <= 0:
                broker.unsubscribe_extra([pos.instrument_id])
                trade = self._close_with_costs(pos.partial_exit_value_rs / max(1, pos.original_qty),
                                               "Catastrophe SL filled at broker", now_ist, {}, "BROKER_SL_AVG")
                self._clear_pending_exit()
                self._save_state()
                if trade:
                    self._log_trade_exit(trade, trade.exit_reason, now_ist)
                self._stop_if_halted_and_flat()
            elif filled_now:
                self._request_exit(f"Catastrophe SL filled {filled_now} qty; selling remainder", now_ist)
            elif jumped and not self._pending_exit_reason:
                self._request_exit(f"Option at ₹{ltp:.2f} fell past the broker SL without filling it", now_ist)

    def _reconcile_with_broker(self, broker: SahiBrokerAdapter) -> None:
        """
        LIVE start/reconnect: make the bot's view of the position match the broker's.
        Unknown broker state halts new entries rather than guessing.
        """
        now_ist = datetime.now(IST)
        with self._lock:
            pos = self.strategy.position
        if pos is not None:
            net = broker.get_net_qty(pos.symbol)
            if net is None:
                with self._lock:
                    self.strategy.halted_reason = f"Cannot verify restored position {pos.symbol} at broker; entries halted."
                self.log_event("ERROR", self.strategy.halted_reason, now_ist)
            elif net < 0:
                self._halt_for_short(pos.symbol, net, now_ist)
            elif net == 0:
                self._drop_flat_position(broker, pos, now_ist)
            else:
                if net != pos.qty:
                    self.log_event("WARN", f"Position qty mismatch {pos.symbol}: bot {pos.qty}, broker {net}; adopting broker.", now_ist)
                    with self._lock:
                        if net < pos.qty:
                            self.strategy.reduce_position(pos.qty - net, pos.current_option_price)
                        else:
                            pos.original_qty += net - pos.qty
                            pos.qty = net
                        self._save_state()
                self.log_event("INFO", f"Reconciled restored position {pos.symbol}: broker net qty {net}.", now_ist)
        elif self._pending_entry is not None:
            self._resolve_pending_entry(now_ist, broker)
        else:
            rows = broker.list_open_option_positions()
            if rows is None:
                self.log_event("WARN", "Could not read broker positions to check for untracked NIFTY positions.", now_ist)
            elif rows:
                syms = ", ".join(f"{r.get('symbol')}:{r.get('net_qty')}" for r in rows)
                with self._lock:
                    self.strategy.halted_reason = f"Untracked broker NIFTY position(s) {syms}; entries halted."
                self.log_event("ERROR", self.strategy.halted_reason, now_ist)

    def _halt_for_short(self, symbol: str, net: int, now_ist: datetime) -> None:
        """The account is net short. The bot never sells to open, so it halts and leaves the fix to a person."""
        reason = f"Broker shows a SHORT position {symbol}:{net}. Entries halted. BUY IT BACK in the Sahi app now."
        with self._lock:
            if self.strategy.halted_reason == reason:
                return
            self.strategy.halted_reason = reason
            self._save_state()
        self.log_event("ERROR", reason, now_ist)
        # Cancels the bot's SELL stops and clears its position; the exit sees the short and sells nothing.
        self._request_exit("Broker is net short", now_ist)

    def _drop_flat_position(self, broker: SahiBrokerAdapter, pos: ActivePosition, now_ist: datetime) -> None:
        """The broker is flat in a position the bot still holds: book it approximately and clear it."""
        px = pos.current_option_price
        for order in pos.sl_orders:
            sl = broker.cancel_and_confirm(order["id"])
            if sl.get("filled_qty") and sl.get("avg_price"):
                px = sl["avg_price"]
        opened_on = pos.context.get("date_ist")
        with self._lock:
            if opened_on and opened_on != now_ist.strftime("%Y-%m-%d"):
                # Closed on an earlier day: booking it now would distort today's P&L and loss limits.
                self.strategy.position = None
                note = f"not booked; take the {opened_on} result from the contract note"
            else:
                self._close_with_costs(px, "Reconciled: broker shows flat", now_ist, {}, "RECONCILED_APPROX")
                note = f"booked at ₹{px:.2f} (approximate)"
            self._clear_pending_exit()
            self._save_state()
        self.log_event("WARN", f"Restored position {pos.symbol} is flat at broker; {note}.", now_ist)

    def _clear_pending_entry(self) -> None:
        with self._lock:
            self._pending_entry = None
            if (self.strategy.halted_reason or "").startswith("Unreconciled BUY"):
                self.strategy.halted_reason = None  # the outcome is known now
            self._save_state()

    def _resolve_pending_entry(
        self, now_ist: datetime, broker: Optional[SahiBrokerAdapter] = None, give_up_after_sec: float = 60.0
    ) -> None:
        """
        LIVE: settles a BUY whose result was lost (timeout or crash). Adopts the position when the broker
        shows one; treats it as unfilled only after `give_up_after_sec` of readable, flat positions.
        """
        with self._lock:
            entry = self._pending_entry
            broker = broker or self.broker
            if entry is None or broker is None or self._order_in_flight or self.strategy.position is not None:
                return
        net = broker.get_net_qty(entry["symbol"])
        if net is None:
            return
        if net < 0:
            self._halt_for_short(entry["symbol"], net, now_ist)
            return
        if net == 0:
            if time.time() - float(entry["sent_at"]) >= give_up_after_sec:
                self.log_event("WARN", f"BUY {entry['symbol']} did not fill (broker flat).", now_ist)
                self._clear_pending_entry()
                self._stop_if_halted_and_flat()
            return
        price = broker.get_net_avg_price(entry["symbol"]) or float(entry["ltp"])
        contract = entry["contract"]
        with self._lock:
            if self._pending_entry is not entry or self.strategy.position is not None:
                return
            self._active_contract = contract
            self._entry_features = entry.get("features") or {}
            pos = self.strategy.open_position(
                option_type=entry["option_type"], symbol=entry["symbol"], instrument_id=int(contract["id"]),
                strike=int(entry["strike"]), qty=net, lots=max(1, net // max(1, int(entry["lot_size"]))),
                entry_option_price=price, signal_candle=Candle(**entry["signal_candle"]),
                quality_score=int(entry["quality_score"]), now_ist=now_ist, sl_level=entry.get("sl_level"),
            )
            self._stamp_entry(pos, {"ltp": entry["ltp"]}, Candle(**entry["signal_candle"]), now_ist,
                              fill_source="BROKER_NET_AVG", contract=contract)
            self._entry_features = {}
            self._clear_pending_entry()
        self.log_event("WARN", f"Adopted {pos.symbol} {net} qty @ ₹{price:.2f} from a BUY whose result was lost.", now_ist)
        try:
            broker.subscribe_extra([pos.instrument_id])
        except Exception as exc:
            self.log_event("WARN", f"Live price subscription failed for {pos.symbol}: {exc}", now_ist)
        self._ensure_broker_sl(now_ist)

    @staticmethod
    def _seconds_open(pos: ActivePosition) -> float:
        return time.time() - float(pos.context.get("opened_at") or 0)

    def _sold_outside(self, broker: SahiBrokerAdapter, pos: ActivePosition) -> bool:
        """
        Before a SELL: if the broker holds less than the bot thinks (the user closed it by hand), books the
        difference so the bot cannot sell into a short. Two reads must agree; a position younger than 20 s
        is trusted because the broker's position list may lag its fill.
        """
        net = broker.get_net_qty(pos.symbol)
        if net is None or net >= pos.qty or (net >= 0 and self._seconds_open(pos) < 20):
            return False
        time.sleep(1.0)
        if broker.get_net_qty(pos.symbol) != net:
            return False
        with self._lock:
            self.strategy.reduce_position(pos.qty - max(0, net), pos.current_option_price)
            self._save_state()
        return True

    def _audit_position(self, now_ist: datetime, min_interval_sec: float = 30.0) -> None:
        """LIVE: compares the bot's quantity with the broker's. Acts only when two reads in a row disagree."""
        with self._lock:
            pos = self.strategy.position
            broker = self.broker
            symbol = pos.symbol if pos else self._last_live_symbol
            if (
                self.config.mode != "LIVE" or broker is None or symbol is None or self._order_in_flight
                or self._pending_entry is not None or time.monotonic() - self._last_audit < min_interval_sec
                or (pos is not None and (pos.sell_uncertain or self._seconds_open(pos) < 20))
            ):
                return
            self._last_audit = time.monotonic()
            expected = pos.qty if pos else 0
        net = broker.get_net_qty(symbol)
        with self._lock:
            if net is None or self._order_in_flight or self.strategy.position is not pos or (pos and pos.qty != expected):
                return
            if net == expected:
                self._position_mismatches = 0
                if (self.strategy.halted_reason or "").startswith("Cannot verify restored position"):
                    self.strategy.halted_reason = None
                    self.log_event("INFO", f"Position {symbol} verified at the broker; halt lifted.", now_ist)
                return
            self._position_mismatches += 1
            if self._position_mismatches < 2:
                self._last_audit = float("-inf")  # confirm on the next watchdog pass
                return
            self._position_mismatches = 0
        if net < 0:
            self._halt_for_short(symbol, net, now_ist)
        elif pos is None:
            reason = f"Broker still holds {symbol}:{net} but the bot is flat; entries halted. Close it in the Sahi app."
            if self.strategy.halted_reason != reason:
                self.strategy.halted_reason = reason
                self.log_event("ERROR", reason, now_ist)
        elif net == 0:
            self._request_exit("Position closed at the broker", now_ist)
            self._stop_if_halted_and_flat()
        elif net < pos.qty:
            self.log_event("WARN", f"{symbol} reduced outside the bot: {pos.qty} to {net} qty.", now_ist)
            with self._lock:
                self.strategy.reduce_position(pos.qty - net, pos.current_option_price)
                self._save_state()
        else:
            self.log_event("ERROR", f"Broker holds {net} {symbol} but the bot manages only {pos.qty}. Check the extra quantity.", now_ist)

    def _journal(self) -> Journal:
        path = Path(os.getenv("EMA_BOT_JOURNAL_DIR") or self.config.journal_dir)
        if not path.is_absolute():
            path = BASE_DIR / path
        if self._journal_obj is None or self._journal_obj.directory != path:
            self._journal_obj = Journal(path)
        return self._journal_obj

    def _journal_trade(self, trade: ClosedTrade) -> None:
        record = trade.to_dict()
        record.update({"mode": self.config.mode, "feed": self.config.feed_source})
        record["context"] = dict(self._last_closed_context)
        self._journal().record_trade(record)

    def _journal_decision(self, decision: Any, candle: Any, now_ist: datetime, outcome: str) -> None:
        record = {
            "date_ist": now_ist.strftime("%Y-%m-%d"),
            "decided_at_ist": now_ist.strftime("%H:%M:%S"),
            "mode": self.config.mode,
            "feed": self.config.feed_source,
            "bar_ts_ms": candle.timestamp_ms,
            "bar": candle.to_dict(),
            "outcome": outcome,
        }
        record.update(decision.to_dict())
        record["features"] = decision.features
        self._journal().record_decision(record)

    def _journal_bars(self, candles: list, source: str) -> None:
        """Bars from the real feed only; simulator bars are worthless for analysis."""
        if self.config.feed_source != "SAHI":
            return
        self._journal().record_bars([
            {"ts_ms": c.timestamp_ms, "source": source, "feed": self.config.feed_source,
             "partial": bool(getattr(c, "partial", False)), "open": c.open, "high": c.high,
             "low": c.low, "close": c.close, "volume": c.volume}
            for c in candles
        ])

    def _handle_spot_tick(self, spot: float, ts_ms: int, now_ist: datetime) -> None:
        with self._lock:
            if self.config.feed_source == "SAHI":
                today_ist = datetime.now(IST).strftime("%Y-%m-%d")
                tick_day = now_ist.strftime("%Y-%m-%d")
                tick_hhmm = now_ist.strftime("%H:%M")
                # Ignore stale warm-start ticks from prior days and NSE pre-open/post-close ticks
                if tick_day != today_ist or not ("09:15" <= tick_hhmm < "15:30"):
                    self.last_spot = spot
                    self.last_tick_time = now_ist.strftime("%H:%M:%S")
                    return

            self._rollover_session_if_needed(now_ist)
            self.last_spot = spot
            self.last_tick_time = now_ist.strftime("%H:%M:%S")

            if self.strategy.position is not None and self._pending_exit_reason:
                self._maybe_retry_pending_exit(now_ist)
            if self.strategy.position is not None and now_ist.strftime("%H:%M") >= self.config.square_off_ist:
                if not self._order_in_flight and not self._pending_exit_reason:
                    self._execute_exit(f"Auto Square-Off ({self.config.square_off_ist} IST)", now_ist)
                return

            if self.strategy.position is not None:
                shadow_before = len(self.strategy.position.shadow_exits)
                target_reason = self.strategy.on_spot_price(spot)
                if len(self.strategy.position.shadow_exits) != shadow_before:
                    self._save_state()
                if target_reason and not self._pending_exit_reason:
                    self._request_exit(target_reason, now_ist)

            if self.config.feed_source == "SIMULATOR" and self.strategy.position is not None:
                pos = self.strategy.position
                sim_opt = MarketSimulator.simulate_option_price(pos.entry_spot, spot, pos.option_type)
                self._handle_option_tick(sim_opt, now_ist)

            closed = self.aggregator.on_tick(spot, ts_ms)
            if closed is None:
                return
            self._process_closed_candle(closed, now_ist)

    def _process_missed_bars(self, bars: list, now_ist: datetime) -> None:
        """
        Runs bars that closed during a disconnect through the exit rules. A missed stop or reversal exits
        now, at the current price; a missed entry signal is journaled but never entered late.
        """
        with self._lock:
            exit_reason: Optional[str] = None
            for bar in bars:
                outcome = self.strategy.on_candle_close(bar)
                exit_reason = exit_reason or outcome["exit_reason"]
                decision = outcome["entry_decision"]
                if decision.direction is not None:
                    self._journal_decision(decision, bar, now_ist, "SKIPPED: bar closed while disconnected")
            if bars:
                self._last_bar_ts_ms = bars[-1].timestamp_ms
                self._save_state()
                self.log_event("WARN", f"Checked {len(bars)} bar(s) that closed while disconnected.", now_ist)
            if exit_reason and self.strategy.position is not None:
                self._request_exit(f"{exit_reason} [seen late, after a disconnect]", now_ist)
                self._stop_if_halted_and_flat()

    def _fetch_gap_before(self, closed: Any) -> list:
        """Bars missing between the last processed bar and `closed` in the same session."""
        bar_ms = self.config.timeframe_min * 60_000
        candles = self.strategy.candles
        broker = self.broker
        if self.config.feed_source != "SAHI" or not candles or broker is None or not broker.nifty_instrument_id:
            return []
        last = candles[-1].timestamp_ms
        if closed.timestamp_ms - last <= bar_ms or _ist_date(last) != _ist_date(closed.timestamp_ms):
            return []
        return broker.fetch_bars_between(
            broker.nifty_instrument_id, last + bar_ms, closed.timestamp_ms - 1, self.config.timeframe_min
        )

    def _process_closed_candle(self, closed: Any, now_ist: datetime) -> None:
        gap = self._fetch_gap_before(closed)
        if gap:
            self._journal_bars(gap, "history")
            self._process_missed_bars(gap, now_ist)
        if getattr(closed, "partial", False) and self.broker is not None and self.broker.nifty_instrument_id:
            repaired = self.broker.fetch_bar(self.broker.nifty_instrument_id, closed.timestamp_ms, self.config.timeframe_min)
            if repaired is not None:
                self.log_event("INFO", f"Partial bar {closed.to_dict()['time_ist']} repaired from history.", now_ist)
                closed = repaired
        self._journal_bars([closed], "live")
        outcome = self.strategy.on_candle_close(closed)
        self._last_bar_ts_ms = closed.timestamp_ms
        self._save_state()
        exit_reason = outcome["exit_reason"]
        decision = outcome["entry_decision"]

        if exit_reason and self.strategy.position is not None:
            self._request_exit(exit_reason, now_ist)
            self._stop_if_halted_and_flat()

        if decision.action == "REJECTED":
            self.log_event("WARN", decision.reason, now_ist)
            self._journal_decision(decision, closed, now_ist, "REJECTED")
        elif decision.action == "WAIT" and decision.entry_rule == "window":
            # Follow-up window bar with no enabled rule triggering: shadow record only
            self._journal_decision(decision, closed, now_ist, "WINDOW")
        elif decision.action in ("BUY_CE", "BUY_PE"):
            if self.strategy.position is not None or self._order_in_flight:
                self._journal_decision(decision, closed, now_ist, "SKIPPED: position already open")
                return
            if getattr(closed, "partial", False):
                why = "partial bar (bot started or reconnected mid-bar; high/low unreliable)"
                self.log_event("WARN", f"Signal skipped ({decision.action}): {why}", now_ist)
                self._journal_decision(decision, closed, now_ist, f"SKIPPED: {why}")
                return
            allowed, why = self.strategy.can_enter_new_trade(now_ist)
            if self._manage_only:
                allowed, why = False, "resumed after a restart: managing the open position only"
            if not allowed:
                self.log_event("WARN", f"Signal skipped ({decision.action}): {why}", now_ist)
                self._journal_decision(decision, closed, now_ist, f"SKIPPED: {why}")
                return
            before = self.strategy.trade_counter
            marker = self.events[0] if self.events else None
            self._entry_features = {"decision_features": decision.features, "entry_rule": decision.entry_rule,
                                    "checks": [c.__dict__ for c in decision.checks]}
            if decision.entry_rule != "cross":
                self.log_event("INFO", decision.reason, now_ist)
            self._execute_entry(decision.direction, closed, decision.quality_score, now_ist,
                                sl_level=decision.sl_level)
            self._entry_features = {}
            if self.strategy.trade_counter > before and self.strategy.position is not None:
                self._journal_decision(decision, closed, now_ist, f"TAKEN: trade {self.strategy.position.trade_id}")
            else:
                latest = self.events[0] if self.events else None
                why_not = latest["message"] if latest is not None and latest is not marker else "entry not completed"
                self._journal_decision(decision, closed, now_ist, f"SKIPPED: {why_not}")

    def _check_option_price_age(self, now_ist: datetime, silent_after_sec: float = 15.0) -> None:
        """
        The option stream can die while spot ticks keep arriving, which would freeze P&L and disable the
        max-loss check and trailing stops. Polls quotes while it is silent; LIVE exits when those fail too.
        """
        with self._lock:
            pos = self.strategy.position
            broker = self.broker
            if self.config.feed_source != "SAHI" or pos is None or broker is None:
                return
            age = time.monotonic() - self._last_option_price_mono
            if age < silent_after_sec and not self._option_feed_silent:
                return
            first = not self._option_feed_silent
            self._option_feed_silent = True
        if first:
            self.log_event("ERROR", f"No live price for {pos.symbol} for {age:.0f}s; polling quotes instead.", now_ist)
            try:
                broker.subscribe_extra([pos.instrument_id])
            except Exception as exc:
                self.log_event("WARN", f"Resubscribing {pos.symbol} failed: {exc}", now_ist)
        ltp = (broker.get_quote_safe(pos.instrument_id) or {}).get("ltp")
        if ltp:
            if self.strategy.position is pos:
                self._handle_option_tick(float(ltp), now_ist)
            return
        limit = self.config.option_stale_exit_sec
        if self.config.mode == "LIVE" and 0 < limit <= age and not self._pending_exit_reason:
            self._request_exit(f"No option price for {age:.0f}s", now_ist)
            self._stop_if_halted_and_flat()

    def _handle_option_tick(self, option_price: float, now_ist: datetime) -> None:
        with self._lock:
            self._last_option_price_mono = time.monotonic()
            pos = self.strategy.position
            floor_before = pos.locked_profit_rs if pos else None
            exit_reason = self.strategy.on_option_tick(option_price)
            if pos is not None and pos.locked_profit_rs != floor_before:
                self._save_state()  # the locked profit floor must survive a crash
            if exit_reason and not self._order_in_flight and not self._pending_exit_reason:
                self._execute_exit(exit_reason, now_ist)
                self._stop_if_halted_and_flat()
            else:
                self._maybe_retry_pending_exit(now_ist)

    def _execute_entry(
        self, option_type: str, signal_candle: Any, quality_score: int, now_ist: datetime,
        sl_level: Optional[float] = None,
    ) -> None:
        spot = signal_candle.close
        atm_strike = self.strategy.compute_atm_strike(spot)

        with self._lock:
            if self._order_in_flight or self.strategy.position is not None:
                return
            if self._pending_entry is not None:
                self.log_event("WARN", f"Signal skipped ({option_type}): an earlier BUY is still unresolved.", now_ist)
                return
            if self.config.feed_source != "SAHI" or self.broker is None:
                lot_size = self.config.default_lot_size
                sim_ltp = 165.0
                opt_ltp = sim_ltp + self.config.paper_slippage_pts
                lots = self.strategy.compute_lots(
                    opt_ltp, lot_size, self.strategy.planned_sl_pts(option_type, signal_candle, sl_level)
                )
                if lots < 1:
                    self.log_event("WARN", f"Signal skipped ({option_type}): sizing gives 0 lots ({self.config.sizing_mode}).", now_ist)
                    return
                qty = lots * lot_size
                symbol = f"NIFTY_WK_{atm_strike}{option_type}"
                self._active_contract = {"symbol": symbol, "freeze_quantity": DEFAULT_NIFTY_FREEZE_QTY, "lot_size": lot_size}
                pos = self.strategy.open_position(
                    option_type=option_type,
                    symbol=symbol,
                    instrument_id=999000 + atm_strike,
                    strike=atm_strike,
                    qty=qty,
                    lots=lots,
                    entry_option_price=opt_ltp,
                    signal_candle=signal_candle,
                    quality_score=quality_score,
                    now_ist=now_ist,
                    sl_level=sl_level,
                )
                self._stamp_entry(pos, {"ltp": sim_ltp, "bid": None, "ask": None, "spread_pct": None},
                                  signal_candle, now_ist, fill_source="SIM_LTP+slippage")
                self._save_state()
                self.log_event(
                    "TRADE",
                    f"[{self.config.mode}] BUY {pos.symbol} | Qty={pos.qty} ({pos.lots}L) @ ₹{pos.entry_option_price:.2f} | "
                    f"5m Close SL={pos.sl_spot_level:.1f} | Quality={pos.quality_score}/100",
                    now_ist,
                )
                return

            self._order_in_flight = True
            broker = self.broker
            is_live = self.config.mode == "LIVE"

        try:
            contract = broker.find_atm_option(spot, option_type, now_ist)
            quote = broker.get_quote_snapshot(contract["id"], rate_limit_retries=ENTRY_QUOTE_RETRIES)
            opt_ltp = float(quote["ltp"])
            spread_pct = quote.get("spread_pct")
            ask = quote.get("ask")
            if self.config.max_spread_pct > 0 and spread_pct is None and is_live:
                self.log_event(
                    "WARN",
                    f"Signal skipped ({contract['symbol']}): bid-ask spread unknown (no depth in quote); LIVE fails closed.",
                    now_ist,
                )
                return
            if self.config.max_spread_pct > 0 and spread_pct is not None and spread_pct > self.config.max_spread_pct:
                self.log_event(
                    "WARN",
                    f"Signal skipped ({contract['symbol']}): bid-ask spread {spread_pct:.2f}% > max {self.config.max_spread_pct:.2f}%.",
                    now_ist,
                )
                return
            lot_size = contract["lot_size"]
            sl_pts = self.strategy.planned_sl_pts(option_type, signal_candle, sl_level)
            lots = self.strategy.compute_lots(opt_ltp, lot_size, sl_pts)
            if lots < 1:
                self.log_event(
                    "WARN",
                    f"Signal skipped ({contract['symbol']}): {self.config.sizing_mode} sizing gives 0 lots "
                    f"(SL {sl_pts:.1f} pts, premium ₹{opt_ltp:.2f}).",
                    now_ist,
                )
                return
            qty = lots * lot_size
            order_id = None
            # PAPER: pay the ask (or LTP + slippage) like a real market buy would
            fill_price = float(ask) if ask else opt_ltp + self.config.paper_slippage_pts
            fill_source = "PAPER_ASK" if ask else "PAPER_LTP+slippage"

            if is_live:
                margin = broker.get_buy_margin(contract["symbol"], qty)
                if margin is None:
                    self.log_event("WARN", "Funds check unavailable; the broker will reject the BUY if funds are short.", now_ist)
                elif margin["required"] > margin["available"]:
                    self.log_event(
                        "ERROR", f"Signal skipped ({contract['symbol']}): needs ₹{margin['required']:,.0f}, "
                        f"available ₹{margin['available']:,.0f}.", now_ist)
                    return
                with self._lock:
                    self._pending_entry = {
                        "symbol": contract["symbol"], "contract": contract, "option_type": option_type,
                        "strike": atm_strike, "lot_size": lot_size, "ltp": opt_ltp, "quality_score": quality_score,
                        "sl_level": sl_level, "signal_candle": asdict(signal_candle), "sent_at": time.time(),
                        "features": self._entry_features,
                    }
                    self._save_state()
                try:
                    fill = broker.place_market_order(
                        symbol=contract["symbol"],
                        side="BUY",
                        qty=qty,
                        freeze_qty=contract["freeze_quantity"],
                        lot_size=lot_size,
                    )
                except RuntimeError as exc:
                    # Known outcome: every order is terminal with zero fill.
                    self.log_event("WARN", f"Entry BUY not filled ({contract['symbol']}): {exc}", now_ist)
                    self._clear_pending_entry()
                    return
                except Exception as exc:
                    self.log_event("ERROR", f"Entry BUY raised ({contract['symbol']}); reconciling: {exc}", now_ist)
                    fill = {"order_ids": [], "filled_qty": 0, "avg_price": 0.0, "partial_fill": True, "uncertain": True}
                order_id = fill["order_ids"][0] if fill["order_ids"] else None
                qty = fill["filled_qty"]
                fill_price = fill["avg_price"] or opt_ltp
                fill_source = "BROKER_AVG" if fill["avg_price"] else "LTP_FALLBACK"
                if fill.get("uncertain"):
                    net = broker.get_net_qty(contract["symbol"])
                    if net is None:
                        with self._lock:
                            self.strategy.halted_reason = (
                                f"Unreconciled BUY on {contract['symbol']}: order outcome and broker positions "
                                "unknown. New entries halted; check the broker terminal."
                            )
                        self.log_event("ERROR", self.strategy.halted_reason, now_ist)
                        self._save_state()
                        return
                    if net != qty:
                        self.log_event(
                            "WARN",
                            f"Reconciled {contract['symbol']}: broker net qty {net} vs confirmed fills {qty}; adopting broker qty.",
                            now_ist,
                        )
                    qty = max(0, net)
                    if qty == 0:
                        # Keep watching: an order that timed out can still fill a moment later.
                        self.log_event("WARN", f"Entry BUY on {contract['symbol']} shows no fill yet; watching the broker.", now_ist)
                        return
                if fill.get("partial_fill"):
                    self.log_event("WARN", f"Partial BUY fill on {contract['symbol']}: holding {qty} qty.", now_ist)
                lots = max(1, qty // max(1, lot_size))

            with self._lock:
                self._active_contract = contract
                self._pending_entry = None
                pos = self.strategy.open_position(
                    option_type=option_type,
                    symbol=contract["symbol"],
                    instrument_id=contract["id"],
                    strike=atm_strike,
                    qty=qty,
                    lots=lots,
                    entry_option_price=fill_price,
                    signal_candle=signal_candle,
                    quality_score=quality_score,
                    now_ist=now_ist,
                    broker_order_id=order_id,
                    sl_level=sl_level,
                )
                self._stamp_entry(pos, quote, signal_candle, now_ist, fill_source=fill_source,
                                  contract=contract, order_id=order_id)
                self._save_state()

            try:
                broker.subscribe_extra([contract["id"]])
            except Exception as sub_exc:  # the stale-price check falls back to polled quotes
                self.log_event("ERROR", f"Live price subscription failed for {contract['symbol']}: {sub_exc}", now_ist)
            self.log_event(
                "TRADE",
                f"[{self.config.mode}] BUY {pos.symbol} | Qty={pos.qty} ({pos.lots}L) @ ₹{pos.entry_option_price:.2f} | "
                f"5m Close SL={pos.sl_spot_level:.1f} | Quality={pos.quality_score}/100",
                now_ist,
            )
        except Exception as exc:
            self.log_event("ERROR", f"Entry failed for {option_type}: {exc}", now_ist)
        finally:
            with self._lock:
                self._order_in_flight = False
        self._sl_failures = 0
        self._sl_next_try = 0.0
        self._ensure_broker_sl(now_ist)

    def _request_exit(self, reason: str, now_ist: datetime) -> None:
        """Exits now, or queues the exit when another order is in flight so the signal is never dropped."""
        with self._lock:
            if self.strategy.position is None:
                return
            if not self._order_in_flight:
                self._execute_exit(reason, now_ist)
            elif not self._pending_exit_reason:
                self._pending_exit_reason = reason
                self._pending_exit_next_try = 0.0

    def _ensure_broker_sl(self, now_ist: datetime) -> None:
        """
        LIVE: keeps working broker stops covering exactly the open quantity. Replaces rejected or
        cancelled stops, and exits the position when none can be placed after three attempts.
        """
        with self._lock:
            pos = self.strategy.position
            broker = self.broker
            if (
                self.config.mode != "LIVE" or pos is None or broker is None or self._order_in_flight
                or pos.sell_uncertain or pos.qty <= 0
            ):
                return
            if pos.sl_covered_qty == pos.qty:
                self._sl_failures = 0
                return
            if time.monotonic() < self._sl_next_try:
                return
            self._order_in_flight = True
            contract = self._active_contract or {}
            tick = float(contract.get("tick_size") or 0.05)
            trigger = SahiBrokerAdapter.catastrophe_trigger(
                pos.entry_option_price, self.config.broker_catastrophe_sl_pct, tick
            )
        exit_reason: Optional[str] = None
        try:
            # An earlier attempt may have reached the exchange although its reply was lost: use the order book.
            working = broker.list_open_sl_orders(pos.symbol)
            if working is None:
                raise RuntimeError("order book unreadable, cannot rule out a duplicate stop")
            with self._lock:
                known = {o["id"] for o in pos.sl_orders}
                pos.sl_orders.extend(o for o in working if o["id"] not in known)
            if pos.sl_covered_qty > pos.qty:
                self._cancel_broker_sls(broker, pos)
            missing = pos.qty - pos.sl_covered_qty
            if missing > 0:
                ltp = (broker.get_quote_safe(pos.instrument_id) or {}).get("ltp")
                if ltp and float(ltp) <= trigger:
                    exit_reason = f"Option at ₹{float(ltp):.2f}, already at or below the broker SL level ₹{trigger:.2f}"
                else:
                    placed = broker.place_catastrophe_sl(
                        symbol=pos.symbol, qty=missing, trigger_rs=trigger,
                        freeze_qty=int(contract.get("freeze_quantity") or DEFAULT_NIFTY_FREEZE_QTY),
                        lot_size=int(contract.get("lot_size") or self.config.default_lot_size),
                    )
                    with self._lock:
                        pos.sl_orders.extend(placed)
                    self.log_event("INFO", f"Broker SL working for {pos.symbol}: {missing} qty, trigger ₹{trigger:.2f}.", now_ist)
            self._sl_failures = 0
        except Exception as exc:
            if isinstance(exc, SLPlacementError):
                with self._lock:
                    pos.sl_orders.extend(exc.placed)
            self._sl_failures += 1
            self._sl_next_try = time.monotonic() + 5.0
            self.log_event(
                "ERROR",
                f"Catastrophe SL placement failed for {pos.symbol} (attempt {self._sl_failures} of 3, position open "
                f"without full broker SL): {exc}",
                now_ist,
            )
            if self._sl_failures >= 3:
                exit_reason = "No broker SL could be placed after 3 attempts"
        finally:
            with self._lock:
                self._order_in_flight = False
                self._save_state()
        if pos.qty <= 0:
            exit_reason = "Catastrophe SL filled at broker"
        if exit_reason and not self._pending_exit_reason:
            self._request_exit(exit_reason, now_ist)
            self._stop_if_halted_and_flat()

    def _cancel_broker_sls(self, broker: SahiBrokerAdapter, pos: ActivePosition) -> int:
        """
        Cancels every broker stop and books whatever they had already filled. Returns the filled
        quantity. Raises ExitDeferred while any stop may still be working.
        """
        filled = 0
        # Include a stop whose placement reply was lost: left working, it could sell into a short later.
        working = broker.list_open_sl_orders(pos.symbol) or []
        with self._lock:
            known = {o["id"] for o in pos.sl_orders}
            pos.sl_orders.extend(o for o in working if o["id"] not in known)
        for order in list(pos.sl_orders):
            sl = broker.cancel_and_confirm(order["id"])
            if not sl["confirmed"]:
                raise ExitDeferred(
                    f"catastrophe SL {order['id']} not confirmed cancelled "
                    f"(status {sl['status']}); SELL withheld to avoid a double sell"
                )
            with self._lock:
                if sl["filled_qty"] > 0:
                    self.strategy.reduce_position(sl["filled_qty"], sl["avg_price"] or pos.current_option_price)
                    filled += sl["filled_qty"]
                pos.sl_orders.remove(order)
                self._save_state()
        return filled

    def _execute_exit(self, reason: str, now_ist: datetime) -> Any:
        """
        Exits the open position. In LIVE mode the exit is only considered done when the
        broker quantity is fully sold; otherwise the exit stays pending and is retried
        (see _maybe_retry_pending_exit) instead of being silently dropped.
        """
        with self._lock:
            pos = self.strategy.position
            if pos is None or self._order_in_flight:
                return None
            if self.config.feed_source != "SAHI" or self.broker is None:
                ltp = pos.current_option_price
                trade = self._close_with_costs(
                    max(0.05, ltp - self.config.paper_slippage_pts), reason, now_ist,
                    {"ltp": ltp, "bid": None, "ask": None}, "SIM_LTP-slippage",
                )
                self._clear_pending_exit()
                self._save_state()
                if trade:
                    self._log_trade_exit(trade, reason, now_ist)
                return trade

            self._order_in_flight = True
            broker = self.broker
            is_live = self.config.mode == "LIVE"
            freeze_qty = int((self._active_contract or {}).get("freeze_quantity") or DEFAULT_NIFTY_FREEZE_QTY)
            lot_size = int((self._active_contract or {}).get("lot_size") or self.config.default_lot_size)

        trade = None
        try:
            if is_live:
                sl_filled = self._cancel_broker_sls(broker, pos)
                if sl_filled:
                    reason = f"{reason} (Catastrophe SL filled {sl_filled} qty)"
                if pos.qty > 0 and pos.sell_uncertain:
                    net = broker.get_net_qty(pos.symbol)
                    if net is None:
                        raise ExitDeferred("earlier SELL outcome still unknown; not selling again until positions are readable")
                    with self._lock:
                        pos.sell_uncertain = False
                        self.strategy.reduce_position(pos.qty - max(0, net), pos.current_option_price)
                        self._save_state()
                elif pos.qty > 0 and self._sold_outside(broker, pos):
                    reason = f"{reason} (closed or reduced outside the bot)"

                if pos.qty > 0:
                    fill = broker.place_market_order(
                        symbol=pos.symbol, side="SELL", qty=pos.qty, freeze_qty=freeze_qty, lot_size=lot_size
                    )
                    with self._lock:
                        if fill["filled_qty"] > 0:
                            self.strategy.reduce_position(fill["filled_qty"], fill["avg_price"] or pos.current_option_price)
                            self._save_state()
                    if fill.get("uncertain"):
                        net = broker.get_net_qty(pos.symbol)
                        if net is None:
                            with self._lock:
                                pos.sell_uncertain = True
                                self._save_state()
                            raise ExitDeferred("SELL outcome unknown and broker positions unreadable")
                        with self._lock:
                            if net < pos.qty:
                                # Broker sold more than we saw confirmed; book the rest at last LTP.
                                self.strategy.reduce_position(pos.qty - max(0, net), pos.current_option_price)
                            self._save_state()

                if pos.qty > 0:
                    raise ExitDeferred(f"{pos.qty} qty still open after SELL (partial fill)")
            exit_quote = broker.get_quote_safe(pos.instrument_id) if hasattr(broker, "get_quote_safe") else {}
            if not isinstance(exit_quote, dict):
                exit_quote = {}
            if is_live:
                exit_px, exit_source = pos.current_option_price, "BROKER_AVG"
            else:
                bid = exit_quote.get("bid")
                ltp = exit_quote.get("ltp") or pos.current_option_price
                exit_px = float(bid) if bid else max(0.05, float(ltp) - self.config.paper_slippage_pts)
                exit_source = "PAPER_BID" if bid else "PAPER_LTP-slippage"

            broker.unsubscribe_extra([pos.instrument_id])
            with self._lock:
                trade = self._close_with_costs(exit_px, reason, now_ist, exit_quote, exit_source)
                self._clear_pending_exit()
                self._save_state()
            if trade:
                self._log_trade_exit(trade, reason, now_ist)
            return trade
        except Exception as exc:
            with self._lock:
                self._mark_pending_exit(reason)
            self.log_event("ERROR", f"EXIT NOT COMPLETE ({pos.symbol}): {exc}. Will retry.", now_ist)
        finally:
            with self._lock:
                self._order_in_flight = False
        # The exit failed after its stops were cancelled: protect the position until the retry.
        self._sl_next_try = 0.0
        self._ensure_broker_sl(now_ist)
        return None

    def _stamp_entry(
        self,
        pos: ActivePosition,
        quote: dict,
        signal_candle: Any,
        now_ist: datetime,
        *,
        fill_source: str,
        contract: Optional[dict] = None,
        order_id: Optional[str] = None,
    ) -> None:
        """Records quotes vs fill (for slippage measurement) and the estimated round-trip cost."""
        self._last_option_price_mono = time.monotonic()
        self._option_feed_silent = False
        ltp = quote.get("ltp")
        pos.context.update(self._entry_features)
        pos.context.update({
            "date_ist": now_ist.strftime("%Y-%m-%d"),
            "mode": self.config.mode,
            "feed": self.config.feed_source,
            "signal_bar_ts_ms": signal_candle.timestamp_ms,
            "signal_close": signal_candle.close,
            "entry_ltp": ltp,
            "entry_bid": quote.get("bid"),
            "entry_ask": quote.get("ask"),
            "entry_spread_pct": quote.get("spread_pct"),
            "entry_fill": pos.entry_option_price,
            "entry_fill_source": fill_source,
            "entry_slippage_vs_ltp": round(pos.entry_option_price - ltp, 2) if ltp else None,
            "expiry_date": (contract or {}).get("expiry_date"),
            "order_id": order_id,
            "opened_at": time.time(),
        })
        if self.config.mode == "LIVE":
            self._last_live_symbol = pos.symbol
        est = round_trip_charges(pos.entry_option_price, pos.entry_option_price, pos.qty, rates_from_config(self.config))
        pos.est_cost_rs = est["total_rs"]

    def _close_with_costs(
        self, exit_px: float, reason: str, now_ist: datetime, exit_quote: dict, exit_source: str
    ) -> Optional[ClosedTrade]:
        """Closes the remaining quantity at exit_px and deducts itemised round-trip charges."""
        pos = self.strategy.position
        if pos is None:
            return None
        total_qty = max(1, pos.original_qty)
        avg_exit = (pos.partial_exit_value_rs + exit_px * pos.qty) / total_qty
        charges = round_trip_charges(pos.entry_option_price, avg_exit, total_qty, rates_from_config(self.config))
        ltp = exit_quote.get("ltp")
        pos.context.update({
            "exit_ltp": ltp,
            "exit_bid": exit_quote.get("bid"),
            "exit_ask": exit_quote.get("ask"),
            "exit_fill": round(avg_exit, 2),
            "exit_fill_source": exit_source,
            "exit_slippage_vs_ltp": round(ltp - avg_exit, 2) if ltp else None,
            "charges": charges,
            "sl_spot_level": pos.sl_spot_level,
            "target_spot_level": pos.target_spot_level,
            "target_r_mult": self.config.target_r_mult,
            "target_touched": pos.target_touched,
            "mfe_spot_pts": round(pos.mfe_spot_pts, 2),
            "mae_spot_pts": round(pos.mae_spot_pts, 2),
            "shadow_exits": dict(pos.shadow_exits),
        })
        pos.est_cost_rs = 0.0  # replaced by the actual charges below
        self._last_closed_context = dict(pos.context)
        trade = self.strategy.close_position(exit_px, reason, now_ist, extra_cost_rs=charges["total_rs"])
        if trade:
            self._journal_trade(trade)
        return trade

    def _log_trade_exit(self, trade: ClosedTrade, reason: str, now_ist: datetime) -> None:
        self.log_event(
            "TRADE",
            f"[{self.config.mode}] EXIT {trade.symbol} @ ₹{trade.exit_price:.2f} | "
            f"P&L=₹{trade.pnl_rs:+,.2f} | {reason}",
            now_ist,
        )

    def _mark_pending_exit(self, reason: str) -> None:
        self._pending_exit_reason = reason
        self._pending_exit_attempts += 1
        delay = min(30.0, 2.0 * (2 ** min(self._pending_exit_attempts - 1, 4)))
        self._pending_exit_next_try = time.monotonic() + delay

    def _clear_pending_exit(self) -> None:
        self._pending_exit_reason = None
        self._pending_exit_attempts = 0
        self._pending_exit_next_try = 0.0

    def _maybe_retry_pending_exit(self, now_ist: datetime) -> None:
        """Retries a failed/partial exit with backoff. Called from ticks and the watchdog."""
        with self._lock:
            if self.strategy.position is None:
                self._clear_pending_exit()
                return
            if not self._pending_exit_reason or self._order_in_flight:
                return
            if time.monotonic() < self._pending_exit_next_try:
                return
            reason = self._pending_exit_reason
            self.log_event("WARN", f"Retrying pending exit (attempt {self._pending_exit_attempts + 1}): {reason}", now_ist)
            self._execute_exit(reason, now_ist)
            self._stop_if_halted_and_flat()

    def _stop_if_halted_and_flat(self) -> None:
        """A halt only stops the bot once flat; with a position open it keeps managing the exit."""
        if self.strategy.position is not None or self._pending_entry is not None or not self.running:
            return
        if self.strategy.halted_reason:
            self.stop(self.strategy.halted_reason)
        elif self._manage_only:
            self.stop("Resumed LIVE trade is closed; start LIVE or PAPER again from the dashboard")

    def snapshot(self) -> dict:
        with self._lock:
            candles = self.strategy.candles[-70:]
            ema22 = self.strategy.ema22_series[-70:]
            ema44 = self.strategy.ema44_series[-70:]
            chart_bars = []
            for c, e22, e44 in zip(candles, ema22, ema44):
                row = c.to_dict()
                row["ema22"] = round(e22, 2) if e22 is not None else None
                row["ema44"] = round(e44, 2) if e44 is not None else None
                chart_bars.append(row)

            c22 = self.strategy.latest_ema22
            c44 = self.strategy.latest_ema44
            spread = (c22 - c44) if (c22 is not None and c44 is not None) else None

            return {
                "running": self.running,
                "status_text": self.status_text,
                "halted_reason": self.strategy.halted_reason,
                "last_spot": round(self.last_spot, 2),
                "last_tick_time": self.last_tick_time,
                "ema22": round(c22, 2) if c22 is not None else None,
                "ema44": round(c44, 2) if c44 is not None else None,
                "ema_spread": round(spread, 2) if spread is not None else None,
                "realized_pnl_rs": round(self.strategy.realized_pnl_rs, 2),
                "total_daily_pnl_rs": round(self.strategy.total_daily_pnl_rs, 2),
                "max_daily_loss_rs": self.config.max_daily_loss_rs,
                "trade_count": len(self.strategy.closed_trades),
                "position": self.strategy.position.to_dict() if self.strategy.position else None,
                "last_decision": self.strategy.last_decision.to_dict() if self.strategy.last_decision else None,
                "closed_trades": [t.to_dict() for t in reversed(self.strategy.closed_trades[-30:])],
                "events": list(self.events)[:40],
                "chart_bars": chart_bars,
                "config": self.config.to_public_dict(),
            }


runtime = BotRuntime()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    auto_start = os.getenv("AUTO_START_PAPER", "true").strip().lower() not in ("0", "false", "no", "off")
    try:
        runtime.resume_or_autostart(auto_start)
    except Exception as exc:
        runtime.log_event("ERROR", f"Auto-start in PAPER mode failed: {exc}")
    heartbeat_stop = threading.Event()
    heartbeat_url = os.getenv("HEARTBEAT_URL", "").strip()
    if heartbeat_url:
        threading.Thread(
            target=run_heartbeat, args=(heartbeat_url, runtime.healthy, heartbeat_stop), daemon=True, name="heartbeat"
        ).start()
    try:
        yield
    finally:
        heartbeat_stop.set()
        if runtime.running:
            runtime.stop("Server shutdown", server_shutdown=True)


app = FastAPI(title="Sahi EMA 22/44 Intraday Sniper Bot", lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url=None)
app.add_middleware(DashboardAuthMiddleware)


class ConfigUpdate(BaseModel):
    data: dict[str, Any]


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "index.html")


# Endpoints that touch the bot lock are plain `def`: FastAPI runs them in a worker thread,
# so a lock held during order placement cannot block the asyncio event loop.
@app.get("/api/state")
def get_state() -> dict:
    return runtime.snapshot()


@app.post("/api/config")
def post_config(payload: ConfigUpdate) -> dict:
    try:
        cfg = runtime.update_config(payload.data)
        return {"ok": True, "config": cfg.to_public_dict()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/start")
def post_start(payload: Optional[ConfigUpdate] = None) -> dict:
    try:
        if payload and payload.data:
            runtime.update_config(payload.data)
        runtime.start()
        return {"ok": True, "status": runtime.status_text}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/stop")
def post_stop() -> dict:
    ok, msg = runtime.stop_flat("Stopped from dashboard")
    if not ok:
        raise HTTPException(status_code=409, detail=msg)
    return {"ok": True, "status": msg}


@app.post("/api/square-off")
def post_square_off() -> dict:
    closed = runtime.manual_square_off()
    return {"ok": True, "closed_trade": closed}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    try:
        while True:
            # snapshot() takes the bot lock; run it off the event loop so an in-flight order
            # never freezes the server (dashboard, Stop and Square-off stay responsive).
            await ws.send_json(await asyncio.to_thread(runtime.snapshot))
            await asyncio.sleep(0.5)
    except WebSocketDisconnect:
        pass


if __name__ == "__main__":
    import uvicorn

    bind_host = os.getenv("HOST", "127.0.0.1")
    check_bind_allowed(bind_host)
    uvicorn.run(
        app,
        host=bind_host,
        port=int(os.getenv("PORT", "8000")),
        reload=False,
    )
