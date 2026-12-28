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

# NSE NIFTY index-option freeze limit: 1,755 units (27 lots of 65) as of Dec 2026.
DEFAULT_NIFTY_FREEZE_QTY = 1755

# Order statuses after which nothing more can fill. PartialFilled = partly filled, remainder cancelled.
TERMINAL_STATUSES = ("Completed", "PartialFilled", "Rejected", "Cancelled")


# Sahi allows 100 logins per key per trading day, so every reconnect in this process shares one login.
# Held in memory only: (key_id, secret) -> {"api", "instruments", "expires_at"}.
_LOGINS: dict[tuple[str, str], dict[str, Any]] = {}
_LAST_LOGIN: dict[tuple[str, str], float] = {}
# If Sahi rejects a login this soon after granting it, a new one would not help and only uses up the limit.
MIN_RELOGIN_SEC = 300.0


def is_network_error(exc: Exception) -> bool:
    """True for an outage (no connection, timeout, HTTP 5xx), as opposed to a refused login."""
    try:
        from sahiapi import SahiConnectionException, SahiServerException, SahiTimeoutException
    except ImportError:
        return False
    return isinstance(exc, (SahiConnectionException, SahiServerException, SahiTimeoutException))


def _next_token_expiry(now_ist: datetime) -> datetime:
    """Sahi tokens end at 06:00 IST."""
    six = now_ist.replace(hour=6, minute=0, second=0, microsecond=0)
    return six if now_ist < six else six + timedelta(days=1)


class SLPlacementError(RuntimeError):
    """A broker stop could not be fully placed. `placed` lists the slices that are working."""

    def __init__(self, message: str, placed: list[dict]):
        super().__init__(message)
        self.placed = placed


# A longer Retry-After comes from a minute or day limit; a signal is stale by then.
MAX_QUOTE_WAIT_SEC = 2
ENTRY_QUOTE_RETRIES = 4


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
        """Uses the day's existing Sahi login if it still works; otherwise logs in."""
        try:
            from sahiapi import SahiAPI, SahiAuthenticationException
        except ImportError as exc:
            raise RuntimeError(
                "sahiapi is not installed. Run: pip install sahiapi pyotp"
            ) from exc

        key = (self.config.sahi_key_id.strip(), self.config.sahi_secret.strip())
        login = _LOGINS.get(key)
        if login and login["expires_at"] - datetime.now(IST) > timedelta(minutes=1):
            try:
                profile = login["api"].get_profile()
            except SahiAuthenticationException:
                _LOGINS.pop(key, None)
                logger.warning("Sahi no longer accepts the existing login; logging in again.")
            else:
                self.api = login["api"]
                self._instruments_cache = login["instruments"] or self.api.get_instruments()
                self.nifty_instrument_id = self._find_nifty_index_id()
                login["instruments"] = self._instruments_cache
                return profile

        since = time.monotonic() - _LAST_LOGIN.get(key, -math.inf)
        if since < MIN_RELOGIN_SEC:
            raise RuntimeError(f"Sahi rejected a login granted {since:.0f}s ago; not logging in again yet.")

        kwargs: dict[str, Any] = {
            "key_id": self.config.sahi_key_id.strip(),
            "secret": self.config.sahi_secret.strip(),
        }
        if self.config.sahi_totp_secret.strip():
            import pyotp
            kwargs["totp"] = pyotp.TOTP(self.config.sahi_totp_secret.strip()).now()

        self.api = SahiAPI.from_credentials(**kwargs)
        _LAST_LOGIN[key] = time.monotonic()
        # Kept before the calls below, so a network error in them does not cost another login.
        login = _LOGINS[key] = {
            "api": self.api, "instruments": None,
            "expires_at": self.api.token_expires_at or _next_token_expiry(datetime.now(IST)),
        }
        profile = self.api.get_profile()
        self._instruments_cache = self.api.get_instruments()
        self.nifty_instrument_id = self._find_nifty_index_id()
        login["instruments"] = self._instruments_cache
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
            "freeze_quantity": int(chosen.get("freeze_quantity") or DEFAULT_NIFTY_FREEZE_QTY),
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
        return self._parse_candle_rows(rows, is_paise)

    @staticmethod
    def _parse_candle_rows(rows: Any, is_paise: bool = True) -> list[Candle]:
        scale = 100.0 if is_paise else 1.0
        by_ts: dict[int, Candle] = {}
        for r in rows or []:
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

            if ts_ms <= 0 or min(o, h, l, c) <= 0 or h < max(o, c) or l > min(o, c):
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

    def fetch_bar(self, instrument_id: int, bar_start_ms: int, timeframe_min: int = 5) -> Optional[Candle]:
        """Completed historical bar starting at `bar_start_ms`, used to repair a partial live bar."""
        if self.api is None or not hasattr(self.api, "get_candles"):
            return None
        try:
            raw = self.api.get_candles(
                instrument_id, f"{timeframe_min}m", bar_start_ms, bar_start_ms + timeframe_min * 60_000 - 1
            )
        except Exception as exc:
            logger.warning("Backfill of bar %s failed: %s", bar_start_ms, exc)
            return None
        rows = raw.get("candles", []) if isinstance(raw, dict) else (raw or [])
        for c in self._parse_candle_rows(rows):
            if c.timestamp_ms == bar_start_ms:
                return c
        return None

    def fetch_bars_between(self, instrument_id: int, from_ms: int, to_ms: int, timeframe_min: int = 5) -> list[Candle]:
        """Completed bars starting in [from_ms, to_ms]; empty when they cannot be read."""
        if self.api is None or to_ms < from_ms:
            return []
        try:
            raw = self.api.get_candles(instrument_id, f"{timeframe_min}m", from_ms, to_ms)
        except Exception as exc:
            logger.warning("Fetching missed bars failed: %s", exc)
            return []
        rows = raw.get("candles", []) if isinstance(raw, dict) else (raw or [])
        return [c for c in self._parse_candle_rows(rows) if from_ms <= c.timestamp_ms <= to_ms]

    def get_quote_snapshot(self, instrument_id: int, rate_limit_retries: int = 0) -> dict[str, Optional[float]]:
        """
        Fetches LTP and optional bid/ask spread% for an instrument. Sahi allows one quote call per second
        for the whole account, so when several bots signal on the same bar the SDK's single retry is not
        enough: `rate_limit_retries` adds further waits of the length Sahi asks for.
        """
        if self.api is None:
            raise RuntimeError("Sahi API is not connected.")
        for attempts_left in range(rate_limit_retries, -1, -1):
            try:
                resp = self.api.get_quotes(instrument_id) or {}
                break
            except Exception as exc:
                wait = getattr(exc, "retry_after", None)
                if not attempts_left or wait is None or wait > MAX_QUOTE_WAIT_SEC:
                    raise
                time.sleep(wait)
        quote = (resp.get("data") or {}).get(str(instrument_id))
        if not isinstance(quote, dict):
            raise RuntimeError(f"Missing quote data for instrument {instrument_id}")
        raw_ltp = quote.get("last_trade_price")
        ltp = float(raw_ltp) / 100.0 if raw_ltp is not None else 0.0
        if ltp <= 0:
            raise RuntimeError(f"Invalid LTP ({raw_ltp}) for instrument {instrument_id}")

        spread_pct: Optional[float] = None
        bid: Optional[float] = None
        ask: Optional[float] = None
        best_buys = quote.get("best_buys") or []
        best_sells = quote.get("best_sells") or []
        depth = quote.get("depth") or {}
        buys = best_buys or (depth.get("buy") or [])
        sells = best_sells or (depth.get("sell") or [])
        bid_raw = quote.get("best_bid_price") or (buys[0].get("price") if buys and isinstance(buys[0], dict) else None)
        ask_raw = quote.get("best_ask_price") or (sells[0].get("price") if sells and isinstance(sells[0], dict) else None)
        if bid_raw and ask_raw:
            b = float(bid_raw) / 100.0
            a = float(ask_raw) / 100.0
            if b > 0 and a >= b:
                bid, ask = b, a
                mid = (bid + ask) / 2.0
                spread_pct = ((ask - bid) / mid) * 100.0 if mid > 0 else None

        return {"ltp": ltp, "spread_pct": spread_pct, "bid": bid, "ask": ask}

    def get_quote_safe(self, instrument_id: int) -> dict:
        """Quote snapshot that never raises (empty dict on failure); used for logging/paper fills."""
        try:
            return self.get_quote_snapshot(instrument_id)
        except Exception as exc:
            logger.warning("Quote for %s unavailable: %s", instrument_id, exc)
            return {}

    def get_ltp(self, instrument_id: int) -> float:
        ltp = self.get_quote_snapshot(instrument_id)["ltp"]
        if ltp is None:
            raise RuntimeError(f"No LTP for instrument {instrument_id}")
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

    def get_net_qty(self, symbol: str) -> Optional[int]:
        """
        Returns today's broker net quantity for `symbol` (0 when flat), or None when the
        positions endpoint cannot be read. None means "unknown" and must never be treated as flat.
        """
        if self.api is None or not hasattr(self.api, "get_positions"):
            return None
        try:
            res = self.api.get_positions()
        except Exception as exc:
            logger.warning("get_positions failed during reconciliation: %s", exc)
            return None
        rows = res.get("positions", res.get("data", [])) if isinstance(res, dict) else (res or [])
        net = 0
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            row_symbol = row.get("symbol") or row.get("trading_symbol") or row.get("tradingsymbol")
            if row_symbol != symbol:
                continue
            try:
                net += int(row.get("net_qty") or 0)
            except (TypeError, ValueError):
                return None
        return net

    def get_buy_margin(self, symbol: str, qty: int) -> Optional[dict]:
        """{"required", "available"} in rupees for a market BUY, or None when it cannot be read."""
        from sahiapi import SahiAPI

        try:
            res = self.api.get_order_margin(
                exchange_segment=SahiAPI.EXCHANGE_SEGMENT_NFO, symbol=symbol, txn_type=SahiAPI.TXN_TYPE_BUY, qty=qty,
                order_type=SahiAPI.ORDER_TYPE_MARKET, product=SahiAPI.PRODUCT_INTRADAY,
                validity=SahiAPI.VALIDITY_DAY, price=0,
            )
            return {"required": float(res["required_margin"]) / 100.0, "available": float(res["available_margin"]) / 100.0}
        except Exception as exc:
            logger.warning("Margin check for %s failed: %s", symbol, exc)
            return None

    def get_net_avg_price(self, symbol: str) -> Optional[float]:
        """Average price (rupees) of the broker's net position in `symbol`, or None when unavailable."""
        for row in self.get_positions_safe():
            if isinstance(row, dict) and row.get("symbol") == symbol and int(row.get("net_qty") or 0) != 0:
                return float(row.get("net_avg_price") or 0) / 100.0 or None
        return None

    def list_open_option_positions(self) -> Optional[list[dict]]:
        """Broker rows with non-zero net_qty in NFO NIFTY options, or None if unreadable."""
        if self.api is None or not hasattr(self.api, "get_positions"):
            return None
        try:
            res = self.api.get_positions()
        except Exception as exc:
            logger.warning("get_positions failed: %s", exc)
            return None
        rows = res.get("positions", res.get("data", [])) if isinstance(res, dict) else (res or [])
        out: list[dict] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or row.get("trading_symbol") or "")
            try:
                nq = int(row.get("net_qty") or 0)
            except (TypeError, ValueError):
                nq = 0
            if nq != 0 and sym.upper().startswith("NIFTY"):
                out.append(row)
        return out

    @staticmethod
    def lot_aligned_slice(freeze_qty: int, lot_size: int) -> int:
        """Largest slice that is both <= freeze quantity and a whole number of lots."""
        lot = max(1, int(lot_size))
        freeze = max(lot, int(freeze_qty))
        return max(lot, (freeze // lot) * lot)

    def place_market_order(
        self,
        *,
        symbol: str,
        side: str,  # "BUY" or "SELL"
        qty: int,
        freeze_qty: int = DEFAULT_NIFTY_FREEZE_QTY,
        lot_size: int = 1,
    ) -> dict:
        """
        Places live NFO intraday market order(s), slicing at a lot-aligned freeze quantity,
        cancels timed-out non-terminal orders, and verifies terminal fill status.

        Never loses track of an order: if a place_order call raises (e.g. a timeout after the
        exchange accepted it), slicing stops and the result is returned with `uncertain=True`
        so the caller reconciles against broker positions instead of assuming "not placed".
        Raises RuntimeError only when every order is known to have filled nothing.
        """
        from sahiapi import SahiAPI

        txn = SahiAPI.TXN_TYPE_BUY if side == "BUY" else SahiAPI.TXN_TYPE_SELL
        remaining = qty
        order_ids: list[str] = []
        cap = self.lot_aligned_slice(freeze_qty, lot_size)
        uncertain = False
        errors: list[str] = []

        while remaining > 0:
            slice_qty = min(remaining, cap)
            try:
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
            except Exception as exc:
                # Outcome unknown: the request may have reached the exchange. Stop slicing.
                uncertain = True
                errors.append(f"place_order raised for {slice_qty} qty: {exc}")
                logger.error("place_order %s %s %s raised; outcome unknown: %s", side, slice_qty, symbol, exc)
                break
            ids = (res or {}).get("order_ids", []) if isinstance(res, dict) else []
            if not ids:
                uncertain = True
                errors.append(f"place_order returned no order id for {slice_qty} qty")
                break
            order_ids.extend(ids)
            remaining -= slice_qty

        # Verify fills per Sahi docs ("Accepted is not placed: check status")
        filled_qty = 0
        weighted_px_sum = 0.0
        rejections: list[str] = list(errors)
        for oid in order_ids:
            detail = self._wait_for_terminal_status(oid)
            status = detail.get("status", "")
            if status not in TERMINAL_STATUSES:
                logger.warning("Order %s still non-terminal (%s); cancelling remainder.", oid, status or "unknown")
                self.cancel_order_safe(oid)
                detail = self._wait_for_terminal_status(oid, timeout_sec=2.0) or detail
                status = detail.get("status", status)
            fq = int(detail.get("filled_qty") or 0)
            avg_px = float(detail.get("avg_price") or 0) / 100.0
            if fq > 0:
                filled_qty += fq
                weighted_px_sum += avg_px * fq
            if status in ("Rejected", "Cancelled", "PartialFilled"):
                rejections.append(f"{oid}: {status} ({detail.get('rejection_reason') or 'no reason'})")
            elif status not in TERMINAL_STATUSES:
                uncertain = True
                rejections.append(f"{oid}: stuck in {status or 'unknown'}")

        if filled_qty == 0 and not uncertain:
            raise RuntimeError(f"Order {side} {symbol} did not fill: {'; '.join(rejections) or 'unknown status'}")

        return {
            "order_ids": order_ids,
            "filled_qty": filled_qty,
            "avg_price": round(weighted_px_sum / filled_qty, 2) if filled_qty else 0.0,
            "rejections": rejections,
            "partial_fill": filled_qty < qty,
            "uncertain": uncertain,
        }

    def cancel_and_confirm(self, order_id: Optional[str], timeout_sec: float = 4.0) -> dict:
        """
        Cancels an order and returns its confirmed terminal detail.
        Result keys: confirmed (bool), status, filled_qty, avg_price (rupees).
        `confirmed=False` means the order may still be live: callers must NOT place an
        offsetting order for the same quantity, or they risk a double fill.
        """
        if not order_id or self.api is None:
            return {"confirmed": True, "status": "None", "filled_qty": 0, "avg_price": 0.0}
        try:
            detail = self.api.get_order_detail(order_id) or {}
        except Exception as exc:
            logger.warning("get_order_detail(%s) failed before cancel: %s", order_id, exc)
            detail = {}
        status = detail.get("status", "")
        if status not in TERMINAL_STATUSES:
            try:
                self.api.cancel_order(order_id)
            except Exception as exc:
                logger.warning("Cancel order %s raised: %s", order_id, exc)
            detail = self._wait_for_terminal_status(order_id, timeout_sec=timeout_sec) or detail
            status = detail.get("status", "")
        confirmed = status in TERMINAL_STATUSES
        return {
            "confirmed": confirmed,
            "status": status or "unknown",
            "filled_qty": int(detail.get("filled_qty") or 0),
            "avg_price": float(detail.get("avg_price") or 0) / 100.0,
        }

    def _wait_for_terminal_status(self, order_id: str, timeout_sec: float = 4.0) -> dict:
        deadline = time.time() + timeout_sec
        last_detail: dict = {}
        while time.time() < deadline:
            time.sleep(0.4)
            try:
                last_detail = self.api.get_order_detail(order_id)
                if last_detail.get("status") in TERMINAL_STATUSES:
                    return last_detail
            except Exception as exc:
                logger.warning("Polling order %s: %s", order_id, exc)
        return last_detail

    @staticmethod
    def catastrophe_trigger(entry_price_rs: float, sl_pct: float, tick_size: float = 0.05) -> float:
        raw = max(tick_size * 2, entry_price_rs * (1.0 - sl_pct / 100.0))
        return round(round(raw / tick_size) * tick_size, 2)

    def place_catastrophe_sl(
        self,
        *,
        symbol: str,
        qty: int,
        trigger_rs: float,
        freeze_qty: int = DEFAULT_NIFTY_FREEZE_QTY,
        lot_size: int = 1,
        confirm_timeout_sec: float = 2.0,
    ) -> list[dict]:
        """
        Places the broker-side stop, one order per freeze-quantity slice, and returns the working
        orders as [{"id", "qty", "trigger"}]. Raises SLPlacementError if any slice failed.

        Sahi converts SL-MKT once into a limit order a small protection % below the trigger, so a fast
        fall can jump past it and leave it unfilled; the caller must watch for that.
        """
        from sahiapi import SahiAPI

        cap = self.lot_aligned_slice(freeze_qty, lot_size)
        placed: list[dict] = []
        remaining = qty
        while remaining > 0:
            slice_qty = min(remaining, cap)
            try:
                res = self.api.place_order(
                    exchange_segment=SahiAPI.EXCHANGE_SEGMENT_NFO,
                    symbol=symbol,
                    txn_type=SahiAPI.TXN_TYPE_SELL,
                    qty=slice_qty,
                    order_type=SahiAPI.ORDER_TYPE_SL_MARKET,
                    product=SahiAPI.PRODUCT_INTRADAY,
                    validity=SahiAPI.VALIDITY_DAY,
                    price=0,
                    trigger_price=int(round(trigger_rs * 100)),
                    market_protection=-1,
                )
            except Exception as exc:
                raise SLPlacementError(f"placing {slice_qty} qty raised: {exc}", placed) from exc
            ids = (res or {}).get("order_ids", [])
            if not ids:
                raise SLPlacementError("Catastrophe SL order returned no order id", placed)
            # Poll briefly: a rejection can arrive after the first status read.
            deadline = time.time() + confirm_timeout_sec
            while True:
                detail = self.get_order_detail_safe(ids[0]) or {}
                status = detail.get("status", "")
                if status in ("Rejected", "Cancelled"):
                    raise SLPlacementError(
                        f"order {ids[0]} {status}: {detail.get('rejection_reason') or 'unknown'}", placed
                    )
                if status or time.time() >= deadline:
                    break
                time.sleep(0.4)
            placed.append({"id": ids[0], "qty": slice_qty, "trigger": trigger_rs})
            remaining -= slice_qty
        return placed

    def list_open_sl_orders(self, symbol: str) -> Optional[list[dict]]:
        """Working SELL stop orders on `symbol` in today's order book, or None when it cannot be read."""
        if self.api is None:
            return None
        try:
            rows = (self.api.get_order_list() or {}).get("orders") or []
            return [
                {
                    "id": str(r["order_id"]),
                    "qty": int(r.get("qty") or 0) - int(r.get("filled_qty") or 0),
                    "trigger": float(r.get("trigger_price") or 0) / 100.0,
                }
                for r in rows
                if r.get("symbol") == symbol and r.get("txn_type") == "S"
                and str(r.get("order_type", "")).startswith("SL") and r.get("status") in ("Open", "OpenPartial")
            ]
        except Exception as exc:
            logger.warning("get_order_list failed: %s", exc)
            return None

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
