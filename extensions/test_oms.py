"""Tests for OMS idempotency, state machine, partial fills, session check, & live lock."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest

from extensions.broker_adapter import (
    LiveBrokerAdapter,
    ShadowBrokerAdapter,
    reconcile_positions,
)
from extensions.broker_session import BrokerSessionManager
from extensions.oms import OrderManagementSystem
from extensions.risk_cage import DEFAULT_DB_DSN

IST = ZoneInfo("Asia/Kolkata")
TEST_PREFIX = "TSTOMS"


@pytest.fixture()
def isolated_oms_db() -> str:
    dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)

    def _cleanup() -> None:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM oms_orders WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",))
                cur.execute(
                    "DELETE FROM execution_audit_log WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",)
                )
                cur.execute(
                    "DELETE FROM paper_positions WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",)
                )
                cur.execute(
                    """
                    UPDATE paper_portfolio_state
                    SET kill_switch_active = FALSE,
                        kill_switch_reason = NULL,
                        kill_switch_at = NULL
                    WHERE id = 1
                    """
                )
            conn.commit()

    _cleanup()
    try:
        yield dsn
    finally:
        _cleanup()


def test_duplicate_client_order_id_idempotency(isolated_oms_db: str) -> None:
    oms = OrderManagementSystem(db_dsn=isolated_oms_db)
    cid = f"{TEST_PREFIX}-IDEMP-1"

    ord1, created1 = oms.submit_order(
        proposal_id=None,
        symbol=f"{TEST_PREFIX}REL",
        side="BUY",
        qty=10,
        reference_ltp=Decimal("1000.00"),
        client_order_id=cid,
    )
    ord2, created2 = oms.submit_order(
        proposal_id=None,
        symbol=f"{TEST_PREFIX}REL",
        side="BUY",
        qty=10,
        reference_ltp=Decimal("1000.00"),
        client_order_id=cid,
    )
    assert created1 is True
    assert created2 is False
    assert ord1.client_order_id == ord2.client_order_id
    assert ord1.broker_order_id == ord2.broker_order_id


def test_illegal_state_transition_and_partial_fill_decimal(isolated_oms_db: str) -> None:
    oms = OrderManagementSystem(db_dsn=isolated_oms_db)
    cid = f"{TEST_PREFIX}-PARTIAL-1"
    oms.submit_order(
        proposal_id=None,
        symbol=f"{TEST_PREFIX}TCS",
        side="BUY",
        qty=10,
        reference_ltp=Decimal("1000.00"),
        client_order_id=cid,
    )

    o_open = oms.transition_state(client_order_id=cid, new_state="OPEN")
    assert o_open.state == "OPEN"

    # Partial fill: 4 @ 1000.00, then 6 @ 1010.00 -> weighted avg = 1006.00
    o_p1 = oms.transition_state(
        client_order_id=cid,
        new_state="PARTIAL",
        fill_qty_delta=4,
        fill_price=Decimal("1000.00"),
    )
    assert o_p1.filled_qty == 4
    assert o_p1.avg_fill_price == Decimal("1000.00")

    o_fill = oms.transition_state(
        client_order_id=cid,
        new_state="FILLED",
        fill_qty_delta=6,
        fill_price=Decimal("1010.00"),
    )
    assert o_fill.state == "FILLED"
    assert o_fill.filled_qty == 10
    assert o_fill.avg_fill_price == Decimal("1006.00")

    # Terminal state cannot transition back to OPEN
    with pytest.raises(ValueError, match="Illegal OMS state transition"):
        oms.transition_state(client_order_id=cid, new_state="OPEN")


def test_stale_yesterday_oauth_token_rejected(tmp_path: Path) -> None:
    token_file = tmp_path / "token.json"
    yesterday = (datetime.now(IST) - timedelta(days=1)).isoformat()
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    token_file.write_text(
        json.dumps(
            {
                "access_token": "stale-token-xyz",
                "issued_at": yesterday,
                "expires_at": tomorrow,
            }
        ),
        encoding="utf-8",
    )
    status = BrokerSessionManager(token_path=token_file).validate_session()
    assert status.valid is False
    assert "Stale token" in status.reason


def test_position_mismatch_triggers_kill_switch_and_panic_cancel(isolated_oms_db: str) -> None:
    with psycopg.connect(isolated_oms_db) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO paper_positions (
                    symbol, sector, side, qty, entry_price, stop_loss, target_price,
                    status, opened_at, entry_fees, thesis_snapshot
                )
                VALUES (
                    %s, 'IT', 'LONG', 10, 1000.00, 950.00, 1100.00,
                    'OPEN', %s, 20.00, '{}'::jsonb
                )
                """,
                (f"{TEST_PREFIX}INFY", datetime.now(timezone.utc)),
            )
        conn.commit()

    adapter = ShadowBrokerAdapter(simulated_positions={f"{TEST_PREFIX}INFY": 99})
    ok, msg = reconcile_positions(adapter, db_dsn=isolated_oms_db)
    assert ok is False
    assert "POSITION_MISMATCH" in msg
    assert adapter.cancel_all_called is True

    with psycopg.connect(isolated_oms_db) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT kill_switch_active FROM paper_portfolio_state WHERE id = 1")
            assert cur.fetchone()[0] is True


def test_live_broker_adapter_hard_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LIVE_EXECUTION_ENABLED", "false")
    with pytest.raises(RuntimeError, match="LiveBrokerAdapter blocked"):
        LiveBrokerAdapter()
