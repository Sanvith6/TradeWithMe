"""Tests for Weekly Attribution & Calibration engine (Decimal math & counterfactuals)."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

import psycopg
import pytest
from psycopg.types.json import Jsonb

from extensions.risk_cage import DEFAULT_DB_DSN
from extensions.weekly_attribution import classify_conviction, compute_weekly_attribution

TEST_PREFIX = "TSTWA"


@pytest.fixture()
def isolated_attr_db() -> str:
    dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)

    def _cleanup() -> None:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM paper_proposals WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",)
                )
                cur.execute(
                    "DELETE FROM paper_positions WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",)
                )
            conn.commit()

    _cleanup()
    try:
        yield dsn
    finally:
        _cleanup()


def test_classify_conviction_bands() -> None:
    assert classify_conviction({"conviction": "high"}) == "HIGH"
    assert classify_conviction({"conviction": "medium"}) == "MEDIUM"
    assert classify_conviction({"confidence": 82}) == "HIGH"
    assert classify_conviction({"confidence": "60%"}) == "MEDIUM"
    assert classify_conviction({"confidence": 35}) == "LOW"
    assert classify_conviction({}) == "UNKNOWN"


def test_empty_low_sample_na_safety(isolated_attr_db: str) -> None:
    report = compute_weekly_attribution(db_dsn=isolated_attr_db, close_fetcher=lambda _s: None)
    cs = report["core_stats"]
    assert cs["sharpe_annualized"] == "N/A"
    assert cs["sortino_annualized"] == "N/A"


def test_expectancy_conviction_and_counterfactual(isolated_attr_db: str) -> None:
    old_ts = datetime.now(timezone.utc) - timedelta(days=20)
    with psycopg.connect(isolated_attr_db) as conn:
        with conn.cursor() as cur:
            # Two closed trades: +1500 (HIGH, CALM, IT) and -500 (LOW, ELEVATED, ENERGY)
            cur.execute(
                """
                INSERT INTO paper_positions (
                    symbol, sector, side, qty, entry_price, stop_loss, target_price,
                    status, opened_at, closed_at, exit_price, exit_reason,
                    entry_fees, exit_fees, net_pnl, thesis_snapshot
                ) VALUES
                (%s, 'IT', 'LONG', 10, 1000, 950, 1150, 'CLOSED', %s, %s, 1150, 'TARGET_HIT',
                 10.00, 10.00, 1500.00, %s),
                (%s, 'ENERGY', 'LONG', 10, 1000, 950, 1150, 'CLOSED', %s, %s, 950, 'STOP_LOSS',
                 10.00, 10.00, -500.00, %s)
                """,
                (
                    f"{TEST_PREFIX}W1",
                    old_ts,
                    old_ts + timedelta(days=2),
                    Jsonb({"conviction": "HIGH", "vix_regime": "CALM"}),
                    f"{TEST_PREFIX}L1",
                    old_ts,
                    old_ts + timedelta(days=2),
                    Jsonb({"conviction": "LOW", "vix_regime": "ELEVATED"}),
                ),
            )
            # One rejected proposal >= 5 trading days old at entry 1000 (mock close 920 -> AVOIDED)
            cur.execute(
                """
                INSERT INTO paper_proposals (
                    symbol, sector, side, proposed_entry, stop_loss, target_price,
                    qty, risk_inr, vix_regime, status, expires_at, thesis_snapshot, created_at
                )
                VALUES (
                    %s, 'IT', 'LONG', 1000.00, 950.00, 1150.00,
                    10, 500.00, 'CALM', 'REJECTED', %s, '{}'::jsonb, %s
                )
                """,
                (f"{TEST_PREFIX}CF", old_ts + timedelta(hours=5), old_ts),
            )
        conn.commit()

    def _mock_close(sym: str) -> Optional[Decimal]:
        return Decimal("920.00") if sym == f"{TEST_PREFIX}CF" else None

    report = compute_weekly_attribution(db_dsn=isolated_attr_db, close_fetcher=_mock_close)
    cs = report["core_stats"]
    assert cs["total_closed_trades"] == 2
    assert cs["total_net_pnl_inr"] == "1000.00"
    assert cs["expectancy_inr"] == "500.00"
    assert cs["win_rate_pct"] == "50.00"
    assert cs["profit_factor"] == "3.00"
    # < 5 closed trades -> N/A safety
    assert cs["sharpe_annualized"] == "N/A"
    assert cs["sortino_annualized"] == "N/A"

    conv = {b["bucket"]: b for b in report["conviction_calibration"]}
    assert conv["HIGH"]["avg_net_pnl"] == "1500.00"
    assert conv["LOW"]["avg_net_pnl"] == "-500.00"

    cf = report["hitl_counterfactual"]
    assert cf["evaluated_count"] == 1
    assert cf["avoided_losses"] == 1
    assert cf["items"][0]["verdict"] == "AVOIDED_LOSS"
    assert cf["items"][0]["hypothetical_pnl"] == "-800.00"
