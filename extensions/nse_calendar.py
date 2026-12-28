"""Official NSE Equity/F&O 2027 weekday trading holiday calendar."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional


@dataclass(frozen=True)
class TradingHoliday:
    holiday_date: date
    name: str
    muhurat_session: bool = False


NSE_HOLIDAYS_2027: dict[date, TradingHoliday] = {
    date(2027, 1, 26): TradingHoliday(date(2027, 1, 26), "Republic Day"),
    date(2027, 3, 10): TradingHoliday(date(2027, 3, 10), "Id-Ul-Fitr (Ramadan Eid)"),
    date(2027, 3, 22): TradingHoliday(date(2027, 3, 22), "Holi"),
    date(2027, 3, 26): TradingHoliday(date(2027, 3, 26), "Good Friday"),
    date(2027, 4, 14): TradingHoliday(date(2027, 4, 14), "Dr. Baba Saheb Ambedkar Jayanti"),
    date(2027, 4, 15): TradingHoliday(date(2027, 4, 15), "Shri Ram Navami"),
    date(2027, 4, 19): TradingHoliday(date(2027, 4, 19), "Shri Mahavir Jayanti"),
    date(2027, 5, 17): TradingHoliday(date(2027, 5, 17), "Bakri Id"),
    date(2027, 6, 16): TradingHoliday(date(2027, 6, 16), "Muharram"),
    date(2027, 10, 29): TradingHoliday(
        date(2027, 10, 29),
        "Diwali Laxmi Pujan",
        muhurat_session=True,
    ),
}


def get_holiday_info(d: date) -> Optional[TradingHoliday]:
    """Return holiday metadata if date is a listed NSE weekday holiday."""
    return NSE_HOLIDAYS_2027.get(d)


def is_nse_trading_day(d: date) -> bool:
    """Return True if d is a regular NSE Equity/F&O trading day."""
    if d.weekday() >= 5:
        return False
    return d not in NSE_HOLIDAYS_2027


def next_trading_day(d: date) -> date:
    """Return the next regular NSE trading day strictly after d."""
    cur = d + timedelta(days=1)
    while not is_nse_trading_day(cur):
        cur += timedelta(days=1)
    return cur


def count_trading_days(start_date: date, end_date: date) -> int:
    """Count regular NSE trading days strictly after start_date up to end_date."""
    if end_date <= start_date:
        return 0
    count = 0
    cur = start_date + timedelta(days=1)
    while cur <= end_date:
        if is_nse_trading_day(cur):
            count += 1
        cur += timedelta(days=1)
    return count
