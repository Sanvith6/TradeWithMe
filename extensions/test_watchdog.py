"""Unit & integration tests for watchdog: missed jobs, stale XBRL, holiday bypass."""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import psycopg
import pytest

from extensions.risk_cage import DEFAULT_DB_DSN
from extensions.watchdog import check_missed_schedules, check_xbrl_freshness, main

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture()
def isolated_watchdog_db() -> str:
    dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM job_heartbeats WHERE job_name IN ('premarket', 'postmarket')")
            cur.execute(
                "DELETE FROM quarterly_financials WHERE symbol LIKE 'TSTWD%'"
            )
        conn.commit()
    try:
        yield dsn
    finally:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM job_heartbeats WHERE job_name IN ('premarket', 'postmarket')"
                )
                cur.execute(
                    "DELETE FROM quarterly_financials WHERE symbol LIKE 'TSTWD%'"
                )
            conn.commit()


def test_missed_job_detected_on_trading_day(isolated_watchdog_db: str) -> None:
    # Mon 2027-01-04 09:15 IST -> premarket is due (> 09:00) and never ran
    now = datetime(2027, 1, 4, 9, 15, tzinfo=IST)
    res = check_missed_schedules(db_dsn=isolated_watchdog_db, now_ist=now)
    assert res.passed is False
    assert "premarket" in res.detail


def test_holiday_bypass_passes_cleanly(isolated_watchdog_db: str) -> None:
    # Republic Day 2027-01-26 10:00 IST -> must bypass cleanly
    now = datetime(2027, 1, 26, 10, 0, tzinfo=IST)
    res = check_missed_schedules(db_dsn=isolated_watchdog_db, now_ist=now)
    assert res.passed is True
    assert "non-trading day" in res.detail.lower()


def test_stale_xbrl_detection_over_120_days(isolated_watchdog_db: str) -> None:
    stale_date = date(2026, 1, 1)
    with psycopg.connect(isolated_watchdog_db) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO quarterly_financials (
                    symbol, period_end, is_consolidated, revenue, pat,
                    raw_facts, source_file
                )
                VALUES ('TSTWD1', %s, TRUE, %s, %s, '{}'::jsonb, 'TSTWD1.xml')
                """,
                (stale_date, Decimal("1000.00"), Decimal("100.00")),
            )
        conn.commit()

    now = datetime.now(IST) + timedelta(days=1)
    res = check_xbrl_freshness(
        db_dsn=isolated_watchdog_db,
        now_ist=now,
        watchlist=["TSTWD1", "TSTWD_MISSING"],
    )
    assert res.passed is False
    assert "TSTWD1(stale:" in res.detail
    assert "TSTWD_MISSING(MISSING)" in res.detail


def test_watchdog_dry_run_suppresses_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    import extensions.watchdog as wd

    alert_called = False

    def _fail_if_called(*_args, **_kwargs) -> str:
        nonlocal alert_called
        alert_called = True
        return "should-not-run"

    monkeypatch.setattr(wd, "send_error_alert", _fail_if_called)
    monkeypatch.setattr(
        wd,
        "run_watchdog",
        lambda notify_on_failure=True: (
            _fail_if_called() if notify_on_failure else None,
            [wd.WatchdogCheck("Mock Check", False, "Simulated failure")],
        )[1],
    )
    rc = main(["--dry-run"])
    assert rc == 1
    assert alert_called is False
