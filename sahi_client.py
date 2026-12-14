from __future__ import annotations

import logging
import math
import random
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from config import BotConfig
from strategy import Candle, IST

logger = logging.getLogger("sahi_sniper.broker")


class SahiBrokerAdapter:
    """
    Production adapter for Sahi Broker APIs (official `sahiapi` Python SDK).
    Handles:
      - Regular & TOTP key authentication (tokens valid until 06:00 IST)
      - Scrip master lookup for NIFTY 50 spot & nearest weekly ATM CE/PE contracts
      - Historical 5-min OHLC warmup
      - Live tick streaming via SahiFeed with a single unified callback
      - Order execution (integer paise, integer units, freeze-qty slicing, fill verification)
    """

    def __init__(self, config: BotConfig):
        self.config = config
        self.api: Any = None
        self.feed: Any = None
        self.nifty_instrument_id: Optional[int] = None
        self._instruments_cache: list[dict] = []
        self._unified_cb: Optional[Callable[[dict, dict], None]] = None
        self._subscribed_ids: set[int] = set()

    def connect(self) -> dict:
        try:
            from sahiapi import SahiAPI
        except ImportError as exc:
            raise RuntimeError(
                "sahiapi is not installed. Run: pip install sahiapi pyotp"
            ) from exc

        kwargs: dict[str, Any] = {
            "key_id": self.config.sahi_key_id.strip(),
            "secret": self.config.sahi_secret.strip(),
        }
        if self.config.sahi_totp_secret.strip():
            import pyotp
            kwargs["totp"] = pyotp.TOTP(self.config.sahi_totp_secret.strip()).now()

        self.api = SahiAPI.from_credentials(**kwargs)
        profile = self.api.get_profile()
        self._instruments_cache = self.api.get_instruments()
        self.nifty_instrument_id = self._find_nifty_index_id()
        logger.info("Connected to Sahi API. NIFTY 50 instrument_id=%s", self.nifty_instrument_id)
        return profile

    def _find_nifty_index_id(self) -> int:
        for row in self._instruments_cache:
            if row.get("company_name") == "Nifty 50" or (
                row.get("symbol") == "NIFTY 50" and row.get("instrument_type") == "INDEX"
            ):
                return int(row["id"])
        raise RuntimeError("Could not locate 'Nifty 50' index in Sahi scrip master.")

    def find_atm_option(self, spot: float, option_type: str, now_ist: datetime) -> dict:
        """
        Finds the nearest weekly NIFTY ATM CE/PE contract from Sahi's daily scrip master.
        Returns dict with: id, symbol, strike, expiry_date, lot_size, tick_size, freeze_quantity.
        """
        atm_strike = int(round(spot / 50.0) * 50)
        today = now_ist.date()
        candidates: list[tuple[datetime, dict]] = []

        for row in self._instruments_cache:
            if (
                row.get("underlying_symbol") == "NIFTY"
                and row.get("segment") == "NFO"
                and row.get("option_type") == option_type
                and row.get("strike_price")
            ):
                try:
                    if int(round(float(row["strike_price"]))) != atm_strike:
                        continue
                    exp_dt = datetime.strptime(row["expiry_date"], "%d-%m-%Y").date()
                except (ValueError, TypeError):
                    continue
                if exp_dt < today:
                    continue
                if (
                    exp_dt == today
                    and self.config.use_next_expiry_after_1300
                    and now_ist.strftime("%H:%M") >= "13:00"
                ):
                    continue
                candidates.append((datetime.combine(exp_dt, datetime.min.time()), row))

        if not candidates:
            raise RuntimeError(f"No NIFTY {atm_strike} {option_type} contract found in Sahi scrip master.")

        candidates.sort(key=lambda item: item[0])
        chosen = candidates[0][1]
        return {
            "id": int(chosen["id"]),
            "symbol": chosen["symbol"],
            "strike": atm_strike,
            "expiry_date": chosen["expiry_date"],
            "lot_size": int(chosen.get("lot_size") or self.config.default_lot_size),
            "tick_size": float(chosen.get("tick_size") or 0.05),
            "freeze_quantity": int(chosen.get("freeze_quantity") or 1800),
        }

    def fetch_historical_candles(self, instrument_id: int, days: int = 5, is_paise: bool = True) -> list[Candle]:
        """Fetches recent 5-min OHLC candles to warm up EMA 22 & EMA 44."""
        if self.api is None:
            return []
        now_ms = int(time.time() * 1000)
        from_ms = now_ms - days * 24 * 60 * 60 * 1000

        raw: Any = None
        if hasattr(self.api, "get_candle_history"):
            raw = self.api.get_candle_history(instrument_id, "5m", from_ms, now_ms)
        else:
            for method_name in ("get_candles", "get_historical_candles", "get_ohlc"):
                fn = getattr(self.api, method_name, None)
                if callable(fn):
                    for call_kwargs in (
                        {"instrument_id": instrument_id, "size": "5m", "from_ms": from_ms, "to_ms": now_ms},
                        {"instrument_id": instrument_id, "interval": "5m", "from_ms": from_ms, "to_ms": now_ms},
                        {"instrument_id": instrument_id, "candle_size": "5m", "from_ms": from_ms, "to_ms": now_ms},
                    ):
                        try:
                            raw = fn(**call_kwargs)
                            break
                        except TypeError:
                            continue
                    if raw is not None:
                        break

        rows = raw.get("candles", raw.get("data", [])) if isinstance(raw, dict) else (raw or [])
        scale = 100.0 if is_paise else 1.0
        by_ts: dict[int, Candle] = {}
        for r in rows:
            if isinstance(r, (list, tuple)) and len(r) >= 5:
                ts_ms = int(r[0])
                o, h, l, c = float(r[1]), float(r[2]), float(r[3]), float(r[4])
                vol = float(r[5]) if len(r) >= 6 and r[5] is not None else 0.0
            elif isinstance(r, dict):
                ts_ms = int(r.get("timestamp", r.get("ts", 0)))
                o = float(r.get("open", 0))
                h = float(r.get("high", 0))
                l = float(r.get("low", 0))
                c = float(r.get("close", 0))
                vol = float(r.get("volume", 0))
            else:
                continue

            if ts_ms <= 0 or min(o, h, l, c) <= 0:
                continue
            by_ts[ts_ms] = Candle(
                timestamp_ms=ts_ms,
                open=o / scale,
                high=h / scale,
                low=l / scale,
                close=c / scale,
                volume=vol,
            )
        return [by_ts[ts] for ts in sorted(by_ts)]

    def get_quote_snapshot(self, instrument_id: int) -> dict[str, Optional[float]]:
        """Fetches LTP and optional bid/ask spread% for an instrument."""
        if self.api is None:
            raise RuntimeError("Sahi API is not connected.")
        resp = self.api.get_quotes(instrument_id) or {}
        quote = (resp.get("data") or {}).get(str(instrument_id))
        if not isinstance(quote, dict):
            raise RuntimeError(f"Missing quote data for instrument {instrument_id}")
        raw_ltp = quote.get("last_trade_price")
        ltp = float(raw_ltp) / 100.0 if raw_ltp is not None else 0.0
        if ltp <= 0:
            raise RuntimeError(f"Invalid LTP ({raw_ltp}) for instrument {instrument_id}")

        spread_pct: Optional[float] = None
        best_buys = quote.get("best_buys") or []
        best_sells = quote.get("best_sells") or []
        depth = quote.get("depth") or {}
        buys = best_buys or (depth.get("buy") or [])
        sells = best_sells or (depth.get("sell") or [])
        bid_raw = quote.get("best_bid_price") or (buys[0].get("price") if buys and isinstance(buys[0], dict) else None)
        ask_raw = quote.get("best_ask_price") or (sells[0].get("price") if sells and isinstance(sells[0], dict) else None)
        if bid_raw and ask_raw:
            bid = float(bid_raw) / 100.0
            ask = float(ask_raw) / 100.0
            if bid > 0 and ask >= bid:
                mid = (bid + ask) / 2.0
                spread_pct = ((ask - bid) / mid) * 100.0 if mid > 0 else None

        return {"ltp": ltp, "spread_pct": spread_pct}

    def get_ltp(self, instrument_id: int) -> float:
        ltp = self.get_quote_snapshot(instrument_id)["ltp"]
        assert ltp is not None
        return ltp

    def start_tick_stream(self, instrument_ids: list[int], on_tick: Callable[[int, float, int], None]) -> None:
        from sahiapi import SahiFeed

        self.feed = SahiFeed(self.api)
        self._subscribed_ids = set(instrument_ids)

        def _cb(data: dict, meta: dict) -> None:
            if meta.get("type") in ("ltp_tick", "quote_tick"):
                iid_raw = data.get("instrument_id")
                ltp_raw = data.get("last_trade_price")
                if iid_raw is None or ltp_raw is None:
                    return
                ltp = float(ltp_raw) / 100.0
                if ltp <= 0:
                    return
                raw_ts = data.get("last_trade_time") or data.get("timestamp")
                ts_ms = int(raw_ts) if raw_ts else int(time.time() * 1000)
                on_tick(int(iid_raw), ltp, ts_ms)

        self._unified_cb = _cb
        self.feed.subscribe_ltp(list(self._subscribed_ids), on_data_received=_cb)
        self.feed.consume()

    def subscribe_extra(self, instrument_ids: list[int]) -> None:
        """Adds instruments to the active tick stream without overwriting the unified callback."""
        if not instrument_ids:
            return
        self._subscribed_ids.update(instrument_ids)
        if self.feed is None:
            return
        self.feed.subscribe_ltp(instrument_ids, on_data_received=self._unified_cb)

    def unsubscribe_extra(self, instrument_ids: list[int]) -> None:
        if not instrument_ids:
            return
        for iid in instrument_ids:
            self._subscribed_ids.discard(iid)
        if self.feed is None:
            return
        try:
            self.feed.unsubscribe(instrument_ids)
        except Exception as exc:
            logger.warning("Unsubscribe %s skipped: %s", instrument_ids, exc)

    def stop_stream(self) -> None:
        if self.feed is not None:
            try:
                self.feed.stop()
            except Exception as exc:
                logger.warning("stop_stream error: %s", exc)
            self.feed = None

    def get_order_detail_safe(self, order_id: Optional[str]) -> Optional[dict]:
        if not order_id or self.api is None:
            return None
        try:
            return self.api.get_order_detail(order_id)
        except Exception as exc:
            logger.warning("get_order_detail(%s) failed: %s", order_id, exc)
            return None

    def get_positions_safe(self) -> list[dict]:
        if self.api is None or not hasattr(self.api, "get_positions"):
            return []
        try:
            res = self.api.get_positions()
            if isinstance(res, dict):
                return list(res.get("data", res.get("positions", [])) or [])
            return list(res or [])
        except Exception as exc:
            logger.warning("get_positions failed: %s", exc)
            return []

    def place_market_order(
        self,
        *,
        symbol: str,
        side: str,  # "BUY" or "SELL"
        qty: int,
        freeze_qty: int = 1800,
    ) -> dict:
        """
        Places live NFO intraday order(s), auto-slicing if qty > freeze_qty,
        cancels timed-out non-terminal orders, and verifies terminal fill status.
        """
        from sahiapi import SahiAPI

        txn = SahiAPI.TXN_TYPE_BUY if side == "BUY" else SahiAPI.TXN_TYPE_SELL
        remaining = qty
        order_ids: list[str] = []
        cap = max(1, freeze_qty)

        while remaining > 0:
            slice_qty = min(remaining, cap)
            res = self.api.place_order(
                exchange_segment=SahiAPI.EXCHANGE_SEGMENT_NFO,
                symbol=symbol,
                txn_type=txn,
                qty=slice_qty,
                order_type=SahiAPI.ORDER_TYPE_MARKET,
                product=SahiAPI.PRODUCT_INTRADAY,
                validity=SahiAPI.VALIDITY_DAY,
                price=0,
                market_protection=-1,
            )
            order_ids.extend(res.get("order_ids", []))
            remaining -= slice_qty

        # Verify fills per Sahi docs ("Accepted is not placed: check status")
        terminal_statuses = ("Completed", "Rejected", "Cancelled")
        filled_qty = 0
        weighted_px_sum = 0.0
        rejections: list[str] = []
        for oid in order_ids:
            detail = self._wait_for_terminal_status(oid)
            status = detail.get("status", "")
            if status not in terminal_statuses:
                logger.warning("Order %s still non-terminal (%s); cancelling remainder.", oid, status or "unknown")
                self.cancel_order_safe(oid)
                detail = self._wait_for_terminal_status(oid, timeout_sec=2.0) or detail
                status = detail.get("status", status)
            fq = int(detail.get("filled_qty") or 0)
            avg_px = float(detail.get("avg_price") or 0) / 100.0
            if fq > 0:
                filled_qty += fq
                weighted_px_sum += avg_px * fq
            if status in ("Rejected", "Cancelled"):
                rejections.append(f"{oid}: {status} ({detail.get('rejection_reason') or 'no reason'})")
            elif status not in terminal_statuses:
                rejections.append(f"{oid}: stuck in {status or 'unknown'}")

        if filled_qty == 0:
            raise RuntimeError(f"Order {side} {symbol} did not fill: {'; '.join(rejections) or 'unknown status'}")

        return {
            "order_ids": order_ids,
            "filled_qty": filled_qty,
            "avg_price": round(weighted_px_sum / filled_qty, 2),
            "rejections": rejections,
            "partial_fill": filled_qty < qty,
        }

    def _wait_for_terminal_status(self, order_id: str, timeout_sec: float = 4.0) -> dict:
        deadline = time.time() + timeout_sec
        last_detail: dict = {}
        while time.time() < deadline:
            time.sleep(0.4)
            try:
                last_detail = self.api.get_order_detail(order_id)
                if last_detail.get("status") in ("Completed", "Rejected", "Cancelled"):
                    return last_detail
            except Exception as exc:
                logger.warning("Polling order %s: %s", order_id, exc)
        return last_detail

    def place_catastrophe_sl(
        self,
        *,
        symbol: str,
        qty: int,
        entry_price_rs: float,
        sl_pct: float,
        tick_size: float = 0.05,
    ) -> Optional[str]:
        """Places a broker-side SL-LMT safety net order in LIVE mode."""
        from sahiapi import SahiAPI

        if sl_pct <= 0:
            return None
        raw_trigger = max(tick_size * 2, entry_price_rs * (1.0 - sl_pct / 100.0))
        trigger_rs = round(round(raw_trigger / tick_size) * tick_size, 2)
        limit_rs = max(tick_size, round(round((trigger_rs * 0.98) / tick_size) * tick_size, 2))
        res = self.api.place_order(
            exchange_segment=SahiAPI.EXCHANGE_SEGMENT_NFO,
            symbol=symbol,
            txn_type=SahiAPI.TXN_TYPE_SELL,
            qty=qty,
            order_type=SahiAPI.ORDER_TYPE_SL_LIMIT,
            product=SahiAPI.PRODUCT_INTRADAY,
            validity=SahiAPI.VALIDITY_DAY,
            trigger_price=int(round(trigger_rs * 100)),
            price=int(round(limit_rs * 100)),
        )
        ids = res.get("order_ids", [])
        sl_id = ids[0] if ids else None
        if sl_id:
            detail = self.get_order_detail_safe(sl_id) or {}
            status = detail.get("status", "")
            if status in ("Rejected", "Cancelled"):
                raise RuntimeError(
                    f"Catastrophe SL order {sl_id} {status}: {detail.get('rejection_reason') or 'unknown'}"
                )
        return sl_id

    def cancel_order_safe(self, order_id: Optional[str]) -> None:
        if not order_id or self.api is None:
            return
        try:
            self.api.cancel_order(order_id)
        except Exception as exc:
            logger.warning("Cancel order %s skipped: %s", order_id, exc)


class MarketSimulator:
    """
    Built-in NIFTY50 5-min market simulator for instant PAPER MODE testing.
    """

    def __init__(self, start_spot: float = 25850.0, seed: int = 42):
        self.rng = random.Random(seed)
        self.spot = start_spot
        self.phase_tick = 0
        self.sim_time = datetime.now(IST).replace(hour=9, minute=25, second=0, microsecond=0)

    def build_warmup_candles(self, count: int = 60) -> list[Candle]:
        candles: list[Candle] = []
        price = self.spot - 40.0
        t = self.sim_time - timedelta(minutes=5 * count)
        for i in range(count):
            drift = -0.8 if i > count - 15 else math.sin(i / 5.0) * 3.5
            o = price
            c = o + drift + self.rng.uniform(-6.0, 6.0)
            h = max(o, c) + self.rng.uniform(2.0, 7.0)
            l = min(o, c) - self.rng.uniform(2.0, 7.0)
            candles.append(Candle(int(t.timestamp() * 1000), o, h, l, c, self.rng.randint(800, 3500)))
            price = c
            t += timedelta(minutes=5)
        self.spot = price
        return candles

    def next_tick(self) -> tuple[float, int, datetime]:
        self.phase_tick += 1
        self.sim_time += timedelta(minutes=1)
        cycle = self.phase_tick % 90
        if cycle < 32:
            drift = 4.2
        elif cycle < 50:
            drift = -1.5
        elif cycle < 80:
            drift = -4.0
        else:
            drift = 0.2
        self.spot += drift + self.rng.uniform(-4.5, 4.5)
        return round(self.spot, 2), int(self.sim_time.timestamp() * 1000), self.sim_time

    @staticmethod
    def simulate_option_price(entry_spot: float, current_spot: float, option_type: str, base_premium: float = 165.0) -> float:
        delta = 0.52 if option_type == "CE" else -0.52
        move = (current_spot - entry_spot) * delta
        gamma_boost = 0.0008 * ((current_spot - entry_spot) ** 2)
        return max(5.0, round(base_premium + move + gamma_boost, 2))
