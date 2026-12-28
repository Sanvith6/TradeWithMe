"""Shadow Broker Adapter writing SHA-256 hash-chained rows to execution_audit_log."""

from __future__ import annotations

import hashlib
import json
import os
from decimal import Decimal
from typing import Any, Optional

import psycopg
from psycopg.types.json import Jsonb

from extensions.risk_cage import DEFAULT_DB_DSN
from extensions.sebi_compliance_guard import (
    ComplianceResult,
    SebiComplianceGuard,
    assert_live_execution_disabled,
)

GENESIS_HASH = "0" * 64


def _canonical_json(obj: dict[str, Any]) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def compute_entry_hash(prev_hash: str, record_payload: dict[str, Any]) -> str:
    """Compute SHA-256 hash linking prev_hash to canonical JSON payload + metadata."""
    digest_input = f"{prev_hash}{_canonical_json(record_payload)}".encode("utf-8")
    return hashlib.sha256(digest_input).hexdigest()


def _build_hash_payload(
    *,
    proposal_id: Optional[int],
    mode: str,
    symbol: str,
    side: str,
    order_type: str,
    qty: int,
    limit_price: Optional[Decimal],
    market_protection_pct: Optional[Decimal],
    algo_tag: str,
    egress_ip: str,
    compliance_status: str,
    block_reason: Optional[str],
    payload_json: dict[str, Any],
) -> dict[str, Any]:
    return {
        "proposal_id": proposal_id,
        "mode": mode,
        "symbol": symbol,
        "side": side,
        "order_type": order_type,
        "qty": int(qty),
        "limit_price": str(limit_price) if limit_price is not None else None,
        "market_protection_pct": (
            str(market_protection_pct) if market_protection_pct is not None else None
        ),
        "algo_tag": algo_tag,
        "egress_ip": egress_ip,
        "compliance_status": compliance_status,
        "block_reason": block_reason,
        "payload_json": payload_json,
    }


def verify_audit_chain(db_dsn: Optional[str] = None) -> tuple[bool, str]:
    """Verify full SHA-256 hash chain integrity of execution_audit_log."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, proposal_id, mode, symbol, side, order_type, qty,
                       limit_price, market_protection_pct, algo_tag, egress_ip,
                       compliance_status, block_reason, payload_json, prev_hash, entry_hash
                FROM execution_audit_log
                ORDER BY id ASC
                """
            )
            rows = cur.fetchall()

    expected_prev = GENESIS_HASH
    for row in rows:
        (
            row_id,
            proposal_id,
            mode,
            symbol,
            side,
            order_type,
            qty,
            limit_price,
            market_protection_pct,
            algo_tag,
            egress_ip,
            compliance_status,
            block_reason,
            payload_json,
            prev_hash,
            entry_hash,
        ) = row
        if prev_hash != expected_prev:
            return False, f"Chain break at row id={row_id}: prev_hash mismatch."
        canonical_payload = _build_hash_payload(
            proposal_id=proposal_id,
            mode=mode,
            symbol=symbol,
            side=side,
            order_type=order_type,
            qty=qty,
            limit_price=limit_price,
            market_protection_pct=market_protection_pct,
            algo_tag=algo_tag,
            egress_ip=egress_ip,
            compliance_status=compliance_status,
            block_reason=block_reason,
            payload_json=payload_json if isinstance(payload_json, dict) else {},
        )
        recomputed = compute_entry_hash(prev_hash, canonical_payload)
        if entry_hash != recomputed:
            return False, f"Tamper detected at row id={row_id}: entry_hash mismatch."
        expected_prev = entry_hash

    return True, f"Verified {len(rows)} audit row(s) with intact SHA-256 chain."


class ShadowBroker:
    """Strictly SHADOW-only broker adapter (never transmits live orders)."""

    def __init__(
        self,
        *,
        db_dsn: Optional[str] = None,
        guard: Optional[SebiComplianceGuard] = None,
    ) -> None:
        self._db_dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
        self._guard = guard or SebiComplianceGuard()

    def record_shadow_order_in_tx(
        self,
        conn: psycopg.Connection[Any],
        *,
        proposal_id: Optional[int],
        symbol: str,
        side: str,
        qty: int,
        reference_ltp: Decimal,
        order_type: str = "LIMIT",
        limit_price: Optional[Decimal] = None,
        market_protection_pct: Optional[Decimal] = None,
        egress_ip: Optional[str] = None,
        strict_ip: Optional[bool] = None,
    ) -> tuple[ComplianceResult, int]:
        """Validate via SebiComplianceGuard and append hash-chained SHADOW row."""
        assert_live_execution_disabled()
        res = self._guard.validate(
            symbol=symbol,
            side=side,
            qty=qty,
            reference_ltp=reference_ltp,
            order_type=order_type,
            limit_price=limit_price,
            market_protection_pct=market_protection_pct,
            egress_ip=egress_ip,
            strict_ip=strict_ip,
        )
        status = "PASSED" if res.passed else "BLOCKED"
        broker_payload: dict[str, Any] = {
            "exchange": "NSE",
            "product": "CNC",
            "symbol": res.symbol,
            "transaction_type": "BUY" if res.side in ("BUY", "LONG") else "SELL",
            "order_type": res.order_type,
            "qty": res.qty,
            "limit_price": str(res.limit_price) if res.limit_price is not None else None,
            "market_protection_pct": (
                str(res.market_protection_pct)
                if res.market_protection_pct is not None
                else None
            ),
            "algo_tag": res.algo_tag,
            "mode": "SHADOW",
            "warnings": res.warnings,
        }

        with conn.cursor() as cur:
            cur.execute(
                "SELECT entry_hash FROM execution_audit_log ORDER BY id DESC LIMIT 1 FOR UPDATE"
            )
            last_row = cur.fetchone()
            prev_hash = last_row[0] if last_row else GENESIS_HASH

            canonical_payload = _build_hash_payload(
                proposal_id=proposal_id,
                mode="SHADOW",
                symbol=res.symbol,
                side=res.side,
                order_type=res.order_type,
                qty=res.qty,
                limit_price=res.limit_price,
                market_protection_pct=res.market_protection_pct,
                algo_tag=res.algo_tag,
                egress_ip=res.egress_ip,
                compliance_status=status,
                block_reason=res.block_reason,
                payload_json=broker_payload,
            )
            entry_hash = compute_entry_hash(prev_hash, canonical_payload)

            cur.execute(
                """
                INSERT INTO execution_audit_log (
                    proposal_id, mode, symbol, side, order_type, qty,
                    limit_price, market_protection_pct, algo_tag, egress_ip,
                    compliance_status, block_reason, payload_json, prev_hash, entry_hash
                )
                VALUES (
                    %s, 'SHADOW', %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s, %s
                )
                RETURNING id
                """,
                (
                    proposal_id,
                    res.symbol,
                    res.side,
                    res.order_type,
                    res.qty,
                    res.limit_price,
                    res.market_protection_pct,
                    res.algo_tag,
                    res.egress_ip,
                    status,
                    res.block_reason,
                    Jsonb(broker_payload),
                    prev_hash,
                    entry_hash,
                ),
            )
            audit_id = int(cur.fetchone()[0])
        return res, audit_id

    def record_shadow_order(self, **kwargs: Any) -> tuple[ComplianceResult, int]:
        with psycopg.connect(self._db_dsn) as conn:
            res, audit_id = self.record_shadow_order_in_tx(conn, **kwargs)
            conn.commit()
            return res, audit_id
