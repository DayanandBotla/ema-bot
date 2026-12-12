from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

from config import BotConfig
from sahi_client import MarketSimulator, SahiBrokerAdapter
from strategy import CandleAggregator, EMASniperStrategy, IST

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("sahi_sniper.app")

BASE_DIR = Path(__file__).resolve().parent


class BotRuntime:
    def __init__(self) -> None:
        self.config = BotConfig(
            sahi_key_id=os.getenv("SAHI_KEY_ID", ""),
            sahi_secret=os.getenv("SAHI_SECRET", ""),
            sahi_totp_secret=os.getenv("SAHI_TOTP_SECRET", ""),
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

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._active_contract: Optional[dict] = None

    def log_event(self, level: str, message: str, ts: Optional[datetime] = None) -> None:
        t = (ts or datetime.now(IST)).strftime("%H:%M:%S")
        with self._lock:
            self.events.appendleft({"time": t, "level": level, "message": message})
        logger.info("[%s] %s", level, message)

    def update_config(self, payload: dict[str, Any]) -> BotConfig:
        with self._lock:
            if self.running:
                raise ValueError("Stop the bot before modifying settings.")
            for key, value in payload.items():
                if not hasattr(self.config, key):
                    continue
                if key in ("sahi_secret", "sahi_totp_secret") and isinstance(value, str) and "••" in value:
                    continue
                setattr(self.config, key, value)
            errors = self.config.validate()
            if errors:
                raise ValueError(" | ".join(errors))
            self.strategy.config = self.config
            return self.config

    def start(self) -> None:
        with self._lock:
            if self.running:
                return
            errors = self.config.validate()
            if errors:
                raise ValueError(" | ".join(errors))

            self.strategy = EMASniperStrategy(self.config)
            self.aggregator = CandleAggregator(self.config.timeframe_min)
            self._stop_event.clear()
            self.running = True
            self.status_text = f"RUNNING ({self.config.mode} / {self.config.feed_source})"

            target = self._run_simulator_loop if self.config.feed_source == "SIMULATOR" else self._run_sahi_loop
            self._thread = threading.Thread(target=target, daemon=True)
            self._thread.start()
            self.log_event(
                "INFO",
                f"Bot started | Mode={self.config.mode} | Feed={self.config.feed_source} | "
                f"MaxLoss=₹{self.config.max_daily_loss_rs:,.0f} | Sizing={self.config.sizing_mode}",
            )

    def stop(self, reason: str = "Stopped by user") -> None:
        with self._lock:
            if not self.running:
                return
            self._stop_event.set()
            if self.broker is not None:
                self.broker.stop_stream()
            self.running = False
            self.status_text = f"STOPPED ({reason})"
            self.log_event("WARN", f"Bot stopped: {reason}")

    def manual_square_off(self) -> Optional[dict]:
        with self._lock:
            if self.strategy.position is None:
                return None
            now_ist = datetime.now(IST)
            trade = self._execute_exit("Manual Emergency Square-Off", now_ist)
            return trade.to_dict() if trade else None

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
                if self.strategy.halted_reason:
                    self.stop(self.strategy.halted_reason)
                    break
                time.sleep(0.6)
        except Exception as exc:
            self.log_event("ERROR", f"Simulator error: {exc}")
            self.stop(f"Error: {exc}")

    def _run_sahi_loop(self) -> None:
        try:
            broker = SahiBrokerAdapter(self.config)
            self.broker = broker
            profile = broker.connect()
            self.log_event("INFO", f"Authenticated with Sahi API ({profile.get('name', 'Account')}).")

            assert broker.nifty_instrument_id is not None
            warmup = broker.fetch_historical_candles(broker.nifty_instrument_id, days=5)
            with self._lock:
                if warmup:
                    self.strategy.load_history(warmup)
                    self.last_spot = warmup[-1].close
                    self.log_event("INFO", f"Loaded {len(warmup)} historical 5-min NIFTY candles from Sahi.")
                else:
                    self.log_event(
                        "WARN",
                        "0 historical candles returned from Sahi; bot will warm up live (~46 five-min bars) before trading.",
                    )

            def on_tick(iid: int, ltp: float, ts_ms: int) -> None:
                if self._stop_event.is_set():
                    return
                now_ist = datetime.fromtimestamp(ts_ms / 1000.0, tz=IST)
                if iid == broker.nifty_instrument_id:
                    self._handle_spot_tick(ltp, ts_ms, now_ist)
                elif self.strategy.position and iid == self.strategy.position.instrument_id:
                    self._handle_option_tick(ltp, now_ist)

            broker.start_tick_stream([broker.nifty_instrument_id], on_tick)
        except Exception as exc:
            self.log_event("ERROR", f"Sahi feed error: {exc}")
            self.stop(f"Feed error: {exc}")

    def _handle_spot_tick(self, spot: float, ts_ms: int, now_ist: datetime) -> None:
        with self._lock:
            self.last_spot = spot
            self.last_tick_time = now_ist.strftime("%H:%M:%S")

            if self.strategy.position is not None and now_ist.strftime("%H:%M") >= self.config.square_off_ist:
                self._execute_exit(f"Auto Square-Off ({self.config.square_off_ist} IST)", now_ist)
                return

            if self.config.feed_source == "SIMULATOR" and self.strategy.position is not None:
                pos = self.strategy.position
                sim_opt = MarketSimulator.simulate_option_price(pos.entry_spot, spot, pos.option_type)
                self._handle_option_tick(sim_opt, now_ist)

            closed = self.aggregator.on_tick(spot, ts_ms)
            if closed is None:
                return

            outcome = self.strategy.on_candle_close(closed)
            exit_reason = outcome["exit_reason"]
            decision = outcome["entry_decision"]

            if exit_reason and self.strategy.position is not None:
                self._execute_exit(exit_reason, now_ist)
                if self.strategy.halted_reason:
                    self.stop(self.strategy.halted_reason)

            if decision.action == "REJECTED":
                self.log_event("WARN", decision.reason, now_ist)
            elif decision.action in ("BUY_CE", "BUY_PE") and self.strategy.position is None:
                allowed, why = self.strategy.can_enter_new_trade(now_ist)
                if not allowed:
                    self.log_event("WARN", f"Signal skipped ({decision.action}): {why}", now_ist)
                else:
                    self._execute_entry(decision.direction, closed, decision.quality_score, now_ist)

    def _handle_option_tick(self, option_price: float, now_ist: datetime) -> None:
        with self._lock:
            exit_reason = self.strategy.on_option_tick(option_price)
            if exit_reason:
                self._execute_exit(exit_reason, now_ist)
                if self.strategy.halted_reason:
                    self.stop(self.strategy.halted_reason)

    def _execute_entry(self, option_type: str, signal_candle: Any, quality_score: int, now_ist: datetime) -> None:
        spot = signal_candle.close
        atm_strike = self.strategy.compute_atm_strike(spot)

        if self.config.feed_source == "SAHI" and self.broker is not None:
            try:
                contract = self.broker.find_atm_option(spot, option_type, now_ist)
                opt_ltp = self.broker.get_ltp(contract["id"])
                lot_size = contract["lot_size"]
                lots = self.strategy.compute_lots(opt_ltp, lot_size)
                qty = lots * lot_size
                order_id = None
                cat_sl_id = None
                fill_price = opt_ltp

                if self.config.mode == "LIVE":
                    fill = self.broker.place_market_order(
                        symbol=contract["symbol"],
                        side="BUY",
                        qty=qty,
                        freeze_qty=contract["freeze_quantity"],
                    )
                    order_id = fill["order_ids"][0] if fill["order_ids"] else None
                    qty = fill["filled_qty"]
                    fill_price = fill["avg_price"] or opt_ltp
                    cat_sl_id = self.broker.place_catastrophe_sl(
                        symbol=contract["symbol"],
                        qty=qty,
                        entry_price_rs=fill_price,
                        sl_pct=self.config.broker_catastrophe_sl_pct,
                        tick_size=contract["tick_size"],
                    )

                self._active_contract = contract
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
                )
                pos.catastrophe_sl_order_id = cat_sl_id
                self.broker.subscribe_extra([contract["id"]])
            except Exception as exc:
                self.log_event("ERROR", f"Entry failed for {option_type}: {exc}", now_ist)
                return
        else:
            lot_size = self.config.default_lot_size
            opt_ltp = 165.0
            lots = self.strategy.compute_lots(opt_ltp, lot_size)
            qty = lots * lot_size
            symbol = f"NIFTY_WK_{atm_strike}{option_type}"
            self._active_contract = {"symbol": symbol, "freeze_quantity": 1800}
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
            )

        self.log_event(
            "TRADE",
            f"[{self.config.mode}] BUY {pos.symbol} | Qty={pos.qty} ({pos.lots}L) @ ₹{pos.entry_option_price:.2f} | "
            f"5m Close SL={pos.sl_spot_level:.1f} | Quality={pos.quality_score}/100",
            now_ist,
        )

    def _execute_exit(self, reason: str, now_ist: datetime) -> Any:
        pos = self.strategy.position
        if pos is None:
            return None

        exit_price = pos.current_option_price
        if self.config.feed_source == "SAHI" and self.broker is not None:
            if self.config.mode == "LIVE":
                self.broker.cancel_order_safe(pos.catastrophe_sl_order_id)
                freeze_qty = (self._active_contract or {}).get("freeze_quantity", 1800)
                try:
                    fill = self.broker.place_market_order(
                        symbol=pos.symbol, side="SELL", qty=pos.qty, freeze_qty=freeze_qty
                    )
                    if fill["avg_price"] > 0:
                        exit_price = fill["avg_price"]
                except Exception as exc:
                    self.log_event("ERROR", f"LIVE EXIT ORDER FAILED ({pos.symbol}): {exc}", now_ist)
                    return None
            self.broker.unsubscribe_extra([pos.instrument_id])

        trade = self.strategy.close_position(exit_price, reason, now_ist)
        if trade:
            self.log_event(
                "TRADE",
                f"[{self.config.mode}] EXIT {trade.symbol} @ ₹{trade.exit_price:.2f} | "
                f"P&L=₹{trade.pnl_rs:+,.2f} | {reason}",
                now_ist,
            )
        return trade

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
app = FastAPI(title="Sahi EMA 22/44 Intraday Sniper Bot")


class ConfigUpdate(BaseModel):
    data: dict[str, Any]


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/api/state")
async def get_state() -> dict:
    return runtime.snapshot()


@app.post("/api/config")
async def post_config(payload: ConfigUpdate) -> dict:
    try:
        cfg = runtime.update_config(payload.data)
        return {"ok": True, "config": cfg.to_public_dict()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/start")
async def post_start(payload: Optional[ConfigUpdate] = None) -> dict:
    try:
        if payload and payload.data:
            runtime.update_config(payload.data)
        runtime.start()
        return {"ok": True, "status": runtime.status_text}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/stop")
async def post_stop() -> dict:
    runtime.stop("Stopped from dashboard")
    return {"ok": True, "status": runtime.status_text}


@app.post("/api/square-off")
async def post_square_off() -> dict:
    closed = runtime.manual_square_off()
    return {"ok": True, "closed_trade": closed}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    try:
        while True:
            await ws.send_json(runtime.snapshot())
            await asyncio.sleep(0.5)
    except WebSocketDisconnect:
        pass
