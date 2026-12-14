"""
Itemised NSE index-option (NFO) transaction costs for one round trip (buy then sell).

Rates are config values because they change (e.g. STT on sold option premium rose from
0.10% to 0.15% on 1 Apr 2026). Verify them against a recent broker contract note.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ChargeRates:
    brokerage_per_order_rs: float = 20.0
    stt_sell_pct: float = 0.15          # % of sell-side premium turnover
    exchange_txn_pct: float = 0.03503   # % of premium turnover, both sides (NSE options)
    sebi_fee_pct: float = 0.0001        # ₹10 per crore
    stamp_duty_buy_pct: float = 0.003   # % of buy-side premium turnover
    gst_pct: float = 18.0               # on brokerage + exchange + SEBI charges


def round_trip_charges(entry_px: float, exit_px: float, qty: int, rates: ChargeRates, orders: int = 2) -> dict:
    """Returns each component and `total_rs` for buying `qty` at entry_px and selling at exit_px."""
    buy_tv = max(0.0, entry_px) * qty
    sell_tv = max(0.0, exit_px) * qty
    turnover = buy_tv + sell_tv
    brokerage = rates.brokerage_per_order_rs * max(0, orders)
    stt = sell_tv * rates.stt_sell_pct / 100.0
    exch = turnover * rates.exchange_txn_pct / 100.0
    sebi = turnover * rates.sebi_fee_pct / 100.0
    stamp = buy_tv * rates.stamp_duty_buy_pct / 100.0
    gst = (brokerage + exch + sebi) * rates.gst_pct / 100.0
    total = brokerage + stt + exch + sebi + stamp + gst
    return {
        "brokerage_rs": round(brokerage, 2),
        "stt_rs": round(stt, 2),
        "exchange_rs": round(exch, 2),
        "sebi_rs": round(sebi, 2),
        "stamp_rs": round(stamp, 2),
        "gst_rs": round(gst, 2),
        "total_rs": round(total, 2),
    }


def rates_from_config(cfg) -> ChargeRates:
    return ChargeRates(
        brokerage_per_order_rs=cfg.brokerage_per_order_rs,
        stt_sell_pct=cfg.stt_sell_pct,
        exchange_txn_pct=cfg.exchange_txn_pct,
        sebi_fee_pct=cfg.sebi_fee_pct,
        stamp_duty_buy_pct=cfg.stamp_duty_buy_pct,
        gst_pct=cfg.gst_pct,
    )
