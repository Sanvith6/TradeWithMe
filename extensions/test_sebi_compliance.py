"""Tests for SEBI 2026 compliance guard, rate limiting, IP check, and SHA-256 audit chain."""

from __future__ import annotations

import os
from decimal import Decimal

import psycopg
import pytest

from extensions.risk_cage import DEFAULT_DB_DSN
from extensions.sebi_compliance_guard import SebiComplianceGuard
from extensions.shadow_broker import ShadowBroker, verify_audit_chain

TEST_PREFIX = "TSTSEBI"


@pytest.fixture()
def clean_audit_db() -> str:
    dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM execution_audit_log WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",)
            )
        conn.commit()
    try:
        yield dsn
    finally:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM execution_audit_log WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",)
                )
            conn.commit()


def test_naked_market_order_rejected_and_limit_passes() -> None:
    guard = SebiComplianceGuard(algo_tag="SKOPAQ_TEST_V1")

    naked = guard.validate(
        symbol=f"{TEST_PREFIX}MKT",
        side="BUY",
        qty=10,
        reference_ltp=Decimal("1000.00"),
        order_type="MARKET",
        market_protection_pct=None,
    )
    assert naked.passed is False
    assert "Naked MARKET" in (naked.block_reason or "")

    lim = guard.validate(
        symbol=f"{TEST_PREFIX}LIM",
        side="BUY",
        qty=10,
        reference_ltp=Decimal("1000.00"),
        order_type="LIMIT",
    )
    assert lim.passed is True
    assert lim.limit_price == Decimal("1005.00")  # +50 bps default collar


def test_burst_rate_limit_blocks_over_2_per_second() -> None:
    guard = SebiComplianceGuard(algo_tag="SKOPAQ_TEST_V1", max_orders_per_second=2)
    r1 = guard.validate(
        symbol=f"{TEST_PREFIX}R1",
        side="BUY",
        qty=1,
        reference_ltp=Decimal("100.00"),
        now_mono=100.0,
    )
    r2 = guard.validate(
        symbol=f"{TEST_PREFIX}R2",
        side="BUY",
        qty=1,
        reference_ltp=Decimal("100.00"),
        now_mono=100.2,
    )
    r3 = guard.validate(
        symbol=f"{TEST_PREFIX}R3",
        side="BUY",
        qty=1,
        reference_ltp=Decimal("100.00"),
        now_mono=100.4,
    )
    assert r1.passed is True
    assert r2.passed is True
    assert r3.passed is False
    assert "Rate limit exceeded" in (r3.block_reason or "")


def test_strict_ip_mismatch_rejected() -> None:
    guard = SebiComplianceGuard(
        algo_tag="SKOPAQ_TEST_V1",
        whitelisted_ip="203.0.113.10",
        strict_ip=True,
    )
    bad = guard.validate(
        symbol=f"{TEST_PREFIX}IP",
        side="BUY",
        qty=1,
        reference_ltp=Decimal("100.00"),
        egress_ip="198.51.100.99",
    )
    assert bad.passed is False
    assert "Egress IP mismatch" in (bad.block_reason or "")


def test_sha256_audit_chain_tamper_detection(clean_audit_db: str) -> None:
    broker = ShadowBroker(db_dsn=clean_audit_db)
    res, audit_id = broker.record_shadow_order(
        proposal_id=None,
        symbol=f"{TEST_PREFIX}CHAIN",
        side="LONG",
        qty=5,
        reference_ltp=Decimal("500.00"),
        order_type="LIMIT",
    )
    assert res.passed is True
    ok, _detail = verify_audit_chain(clean_audit_db)
    assert ok is True

    # Tamper with qty in DB -> verify_audit_chain() MUST fail!
    with psycopg.connect(clean_audit_db) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE execution_audit_log SET qty = 999 WHERE id = %s", (audit_id,))
        conn.commit()

    ok_after, detail_after = verify_audit_chain(clean_audit_db)
    assert ok_after is False
    assert "Tamper detected" in detail_after
