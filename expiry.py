"""NIFTY weekly expiry calendar (approximation for filters and backtests; live trading uses the scrip master)."""
from __future__ import annotations

from datetime import date, timedelta
from typing import Iterable

# NSE moved NIFTY weekly expiry from Thursday to Tuesday from 1 Sep 2025.
TUESDAY_EXPIRY_FROM = date(2025, 9, 1)


def nifty_weekly_expiry(d: date, holidays: Iterable[str] = ()) -> date:
    """Weekly expiry date for the week containing `d` (moved to the previous trading day on a holiday)."""
    hol = set(holidays)
    weekday = 1 if d >= TUESDAY_EXPIRY_FROM else 3
    exp = d + timedelta(days=(weekday - d.weekday()) % 7)
    while exp.strftime("%Y-%m-%d") in hol or exp.weekday() >= 5:
        exp -= timedelta(days=1)
    if exp < d:  # holiday shift moved expiry before today: use next week's
        return nifty_weekly_expiry(d + timedelta(days=7 - d.weekday()), holidays)
    return exp


def is_expiry_day(d: date, holidays: Iterable[str] = ()) -> bool:
    return nifty_weekly_expiry(d, holidays) == d


def days_to_expiry(d: date, holidays: Iterable[str] = ()) -> int:
    return (nifty_weekly_expiry(d, holidays) - d).days
