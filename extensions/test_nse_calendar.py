"""Unit tests for the official NSE 2027 trading holiday calendar."""

from __future__ import annotations

from datetime import date

from extensions.nse_calendar import (
    count_trading_days,
    get_holiday_info,
    is_nse_trading_day,
    next_trading_day,
)


def test_jan_1_2027_is_open() -> None:
    assert is_nse_trading_day(date(2027, 1, 1)) is True


def test_republic_day_and_diwali_are_closed() -> None:
    assert is_nse_trading_day(date(2027, 1, 26)) is False
    diwali = date(2027, 10, 29)
    assert is_nse_trading_day(diwali) is False
    info = get_holiday_info(diwali)
    assert info is not None
    assert info.muhurat_session is True


def test_weekends_are_closed() -> None:
    assert is_nse_trading_day(date(2027, 1, 2)) is False  # Saturday
    assert is_nse_trading_day(date(2027, 1, 3)) is False  # Sunday


def test_count_trading_days_skips_weekends_and_holidays() -> None:
    # Mon 2027-01-25 to Wed 2027-01-27: Tue 2027-01-26 is Republic Day -> 1 session
    assert count_trading_days(date(2027, 1, 25), date(2027, 1, 27)) == 1
    # Fri 2027-01-22 to Wed 2027-01-27: Sat/Sun + Republic Day -> Mon & Wed = 2 sessions
    assert count_trading_days(date(2027, 1, 22), date(2027, 1, 27)) == 2
    # Next trading day after Fri 2027-03-19 -> skips Sat/Sun AND Mon 2027-03-22 (Holi) -> Tue 23
    assert next_trading_day(date(2027, 3, 19)) == date(2027, 3, 23)
