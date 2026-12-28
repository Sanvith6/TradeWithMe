"""Tests for HITL approval queue: atomic approve, double-approve, expiry, Telegram auth."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg
import pytest

from extensions.approval_cli import (
    approve_proposal,
    enqueue_proposal,
    expire_stale_proposals,
)
from extensions.notifier import handle_telegram_callback
from extensions.regime_guard import classify_vix_regime
from extensions.risk_cage import DEFAULT_DB_DSN

TEST_PREFIX = "TSTAP"


@pytest.fixture()
def isolated_approval_db() -> str:
    dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)

    def _cleanup() -> None:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM execution_audit_log WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",)
                )
                cur.execute(
                    "DELETE FROM paper_proposals WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",)
                )
                cur.execute(
                    "DELETE FROM paper_positions WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",)
                )
                cur.execute(
                    "DELETE FROM risk_events WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",)
                )
                cur.execute(
                    """
                    UPDATE paper_portfolio_state
                    SET starting_capital = 500000.00,
                        cash_balance = 500000.00,
                        daily_peak_equity = 500000.00,
                        kill_switch_active = FALSE,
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


def test_atomic_approve_and_double_approve_prevention(isolated_approval_db: str) -> None:
    calm = classify_vix_regime(Decimal("12.00"))
    sym = f"{TEST_PREFIX}OK"
    ok, prop_id, _msg = enqueue_proposal(
        symbol=sym,
        side="LONG",
        entry_price=Decimal("1000.00"),
        stop_loss=Decimal("950.00"),
        target_price=Decimal("1100.00"),
        thesis_snapshot={"bull_case": "Strong Q3", "bear_case": "FX risk"},
        db_dsn=isolated_approval_db,
        regime_override=calm,
    )
    assert ok is True
    assert prop_id is not None

    # First approve opens position atomically
    ok1, pos_id, _msg1 = approve_proposal(
        prop_id, note="Looks clean", db_dsn=isolated_approval_db, regime_override=calm
    )
    assert ok1 is True
    assert pos_id is not None

    with psycopg.connect(isolated_approval_db) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM paper_proposals WHERE id = %s", (prop_id,))
            assert cur.fetchone()[0] == "APPROVED"
            cur.execute("SELECT symbol, status FROM paper_positions WHERE id = %s", (pos_id,))
            assert cur.fetchone() == (sym, "OPEN")

    # Second approve MUST fail cleanly without creating a second position
    ok2, pos_id2, msg2 = approve_proposal(
        prop_id, note="Retry", db_dsn=isolated_approval_db, regime_override=calm
    )
    assert ok2 is False
    assert pos_id2 is None
    assert "APPROVED" in msg2


def test_expiry_handling(isolated_approval_db: str) -> None:
    calm = classify_vix_regime(Decimal("12.00"))
    past_ts = datetime.now(timezone.utc) - timedelta(minutes=10)
    ok, prop_id, _msg = enqueue_proposal(
        symbol=f"{TEST_PREFIX}EXP",
        side="LONG",
        entry_price=Decimal("1000.00"),
        stop_loss=Decimal("950.00"),
        target_price=Decimal("1100.00"),
        thesis_snapshot={},
        db_dsn=isolated_approval_db,
        expires_at=past_ts,
        regime_override=calm,
    )
    assert ok is True
    assert prop_id is not None

    expired_count = expire_stale_proposals(db_dsn=isolated_approval_db)
    assert expired_count >= 1

    ok_app, _pos_id, msg = approve_proposal(
        prop_id, db_dsn=isolated_approval_db, regime_override=calm
    )
    assert ok_app is False
    assert "EXPIRED" in msg


def test_unauthorized_telegram_chat_id_rejected(isolated_approval_db: str) -> None:
    calm = classify_vix_regime(Decimal("12.00"))
    ok, prop_id, _msg = enqueue_proposal(
        symbol=f"{TEST_PREFIX}TG",
        side="LONG",
        entry_price=Decimal("1000.00"),
        stop_loss=Decimal("950.00"),
        target_price=Decimal("1100.00"),
        thesis_snapshot={},
        db_dsn=isolated_approval_db,
        regime_override=calm,
    )
    assert ok is True
    assert prop_id is not None

    # Wrong chat_id must be rejected and proposal must remain PENDING
    ok_cb, msg_cb = handle_telegram_callback(
        chat_id="999999999",
        callback_data=f"approve:{prop_id}",
        allowed_chat_id="123456789",
        db_dsn=isolated_approval_db,
    )
    assert ok_cb is False
    assert "Unauthorized" in msg_cb

    with psycopg.connect(isolated_approval_db) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM paper_proposals WHERE id = %s", (prop_id,))
            assert cur.fetchone()[0] == "PENDING"
