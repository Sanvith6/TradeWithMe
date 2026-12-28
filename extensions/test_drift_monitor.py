"""Tests for Drift & Strategy-Decay Monitor: low-sample, slippage critical, and decay alerts."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg
import pytest

from extensions.drift_monitor import evaluate_drift
from extensions.risk_cage import DEFAULT_DB_DSN

TEST_PREFIX = "TSTDRF"


@pytest.fixture()
def isolated_drift_db() -> str:
    dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)

    def _cleanup() -> None:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM oms_orders WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",))
                cur.execute(
                    "DELETE FROM paper_positions WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",)
                )
            conn.commit()

    _cleanup()
    try:
        yield dsn
    finally:
        _cleanup()


def test_insufficient_data_on_low_counts(isolated_drift_db: str) -> None:
    report = evaluate_drift(db_dsn=isolated_drift_db)
    assert report["overall_status"] == "INSUFFICIENT_DATA"
    assert report["slippage"]["status"] == "INSUFFICIENT_DATA"
    assert report["decay"]["status"] == "INSUFFICIENT_DATA"


def test_drift_critical_on_high_slippage(isolated_drift_db: str) -> None:
    with psycopg.connect(isolated_drift_db) as conn:
        with conn.cursor() as cur:
            # 5 BUY fills at 1004.00 vs limit 1000.00 -> 40 bps adverse slippage (> 25 bps critical)
            for i in range(5):
                cur.execute(
                    """
                    INSERT INTO oms_orders (
                        client_order_id, broker_name, symbol, side, order_type,
                        qty, filled_qty, limit_price, avg_fill_price, state
                    )
                    VALUES (%s, 'SHADOW', %s, 'BUY', 'LIMIT', 10, 10, 1000.00, 1004.00, 'FILLED')
                    """,
                    (f"{TEST_PREFIX}-SLIP-{i}", f"{TEST_PREFIX}REL"),
                )
        conn.commit()

    report = evaluate_drift(db_dsn=isolated_drift_db)
    assert report["slippage"]["status"] == "DRIFT_CRITICAL"
    assert report["overall_status"] == "DRIFT_CRITICAL"
    assert "DRIFT_CRITICAL" in report["flags"]


def test_decay_alert_on_losing_20_trade_streak(isolated_drift_db: str) -> None:
    now = datetime.now(timezone.utc)
    with psycopg.connect(isolated_drift_db) as conn:
        with conn.cursor() as cur:
            # 20 closed trades: 15 losses (-1000) and 5 wins (+500) -> PF = 0.17, Exp = -625
            for i in range(20):
                pnl = Decimal("500.00") if i < 5 else Decimal("-1000.00")
                ts = now - timedelta(days=i + 1)
                cur.execute(
                    """
                    INSERT INTO paper_positions (
                        symbol, sector, side, qty, entry_price, stop_loss, target_price,
                        status, opened_at, closed_at, exit_price, exit_reason,
                        entry_fees, exit_fees, net_pnl, thesis_snapshot
                    )
                    VALUES (
                        %s, 'IT', 'LONG', 10, 1000, 950, 1100,
                        'CLOSED', %s, %s, 950, 'STOP_LOSS', 10, 10, %s, '{}'::jsonb
                    )
                    """,
                    (f"{TEST_PREFIX}DEC", ts - timedelta(hours=4), ts, pnl),
                )
        conn.commit()

    report = evaluate_drift(db_dsn=isolated_drift_db)
    assert report["decay"]["status"] == "DECAY_ALERT"
    assert report["overall_status"] == "DECAY_ALERT"
    assert "DECAY_ALERT" in report["flags"]
