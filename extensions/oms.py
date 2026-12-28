"""Production-grade OMS order state machine strictly locked to SHADOW mode."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

import psycopg

from extensions.broker_adapter import BrokerAdapter, ShadowBrokerAdapter
from extensions.risk_cage import DEFAULT_DB_DSN
from extensions.sebi_compliance_guard import SebiComplianceGuard, assert_live_execution_disabled
from extensions.shadow_broker import ShadowBroker

TWO_DP = Decimal("0.01")

LEGAL_TRANSITIONS: dict[str, set[str]] = {
    "INTENT": {"COMPLIANCE_BLOCKED", "SUBMITTED", "REJECTED"},
    "COMPLIANCE_BLOCKED": set(),
    "SUBMITTED": {"OPEN", "PARTIAL", "FILLED", "CANCELLED", "REJECTED"},
    "OPEN": {"PARTIAL", "FILLED", "CANCELLED", "REJECTED"},
    "PARTIAL": {"PARTIAL", "FILLED", "CANCELLED"},
    "FILLED": set(),
    "CANCELLED": set(),
    "REJECTED": set(),
}


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def build_client_order_id(proposal_id: Optional[int], leg_type: str = "ENTRY") -> str:
    """Build deterministic idempotency key from proposal_id + leg_type."""
    pid = str(proposal_id) if proposal_id is not None else "MANUAL"
    return f"PROP-{pid}-{leg_type.strip().upper()}"


@dataclass(frozen=True)
class OMSOrder:
    client_order_id: str
    proposal_id: Optional[int]
    broker_name: str
    broker_order_id: Optional[str]
    symbol: str
    side: str
    order_type: str
    qty: int
    filled_qty: int
    limit_price: Decimal
    avg_fill_price: Optional[Decimal]
    state: str
    last_error: Optional[str]


class OrderManagementSystem:
    """Idempotent OMS routing every order through SebiComplianceGuard + hash chain."""

    def __init__(
        self,
        *,
        db_dsn: Optional[str] = None,
        guard: Optional[SebiComplianceGuard] = None,
        adapter: Optional[BrokerAdapter] = None,
    ) -> None:
        self._db_dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
        self._guard = guard or SebiComplianceGuard()
        self._adapter: BrokerAdapter = adapter or ShadowBrokerAdapter()
        self._shadow_logger = ShadowBroker(db_dsn=self._db_dsn, guard=self._guard)

    def _fetch_order(self, client_order_id: str) -> Optional[OMSOrder]:
        with psycopg.connect(self._db_dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT client_order_id, proposal_id, broker_name, broker_order_id,
                           symbol, side, order_type, qty, filled_qty,
                           limit_price, avg_fill_price, state, last_error
                    FROM oms_orders
                    WHERE client_order_id = %s
                    """,
                    (client_order_id,),
                )
                row = cur.fetchone()
        if row is None:
            return None
        return OMSOrder(
            client_order_id=row[0],
            proposal_id=row[1],
            broker_name=row[2],
            broker_order_id=row[3],
            symbol=row[4],
            side=row[5],
            order_type=row[6],
            qty=int(row[7]),
            filled_qty=int(row[8]),
            limit_price=row[9],
            avg_fill_price=row[10],
            state=row[11],
            last_error=row[12],
        )

    def submit_order(
        self,
        *,
        proposal_id: Optional[int],
        symbol: str,
        side: str,
        qty: int,
        reference_ltp: Decimal,
        limit_price: Optional[Decimal] = None,
        order_type: str = "LIMIT",
        market_protection_pct: Optional[Decimal] = None,
        leg_type: str = "ENTRY",
        client_order_id: Optional[str] = None,
    ) -> tuple[OMSOrder, bool]:
        """Submit order idempotently. Returns (order, created_new)."""
        assert_live_execution_disabled()
        cid = client_order_id or build_client_order_id(proposal_id, leg_type)

        # Idempotency check: never re-submit existing client_order_id
        existing = self._fetch_order(cid)
        if existing is not None:
            return existing, False

        sym = symbol.strip().upper()
        norm_side = side.strip().upper()
        norm_otype = order_type.strip().upper()
        effective_limit = _q2(limit_price if limit_price is not None else reference_ltp)

        with psycopg.connect(self._db_dsn) as conn:
            # 1. Compliance validation + SHA-256 hash-chained audit row FIRST
            comp_res, _audit_id = self._shadow_logger.record_shadow_order_in_tx(
                conn,
                proposal_id=proposal_id,
                symbol=sym,
                side=norm_side,
                qty=qty,
                reference_ltp=reference_ltp,
                order_type=norm_otype,
                limit_price=limit_price,
                market_protection_pct=market_protection_pct,
            )

            init_state = "INTENT" if comp_res.passed else "COMPLIANCE_BLOCKED"
            resolved_limit = _q2(comp_res.limit_price or effective_limit)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO oms_orders (
                        client_order_id, proposal_id, broker_name, symbol, side,
                        order_type, qty, filled_qty, limit_price, state, last_error
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 0, %s, %s, %s)
                    """,
                    (
                        cid,
                        proposal_id,
                        self._adapter.name,
                        sym,
                        norm_side,
                        norm_otype,
                        qty,
                        resolved_limit,
                        init_state,
                        comp_res.block_reason,
                    ),
                )
            conn.commit()

        if not comp_res.passed:
            order = self._fetch_order(cid)
            assert order is not None
            return order, True

        # 2. Submit to BrokerAdapter (strictly ShadowBrokerAdapter in shadow mode)
        ad_res = self._adapter.place_limit_order(
            client_order_id=cid,
            symbol=sym,
            side=norm_side,
            qty=qty,
            limit_price=resolved_limit,
        )
        updated = self.transition_state(
            client_order_id=cid,
            new_state=ad_res.state,
            broker_order_id=ad_res.broker_order_id,
            fill_qty_delta=ad_res.filled_qty,
            fill_price=ad_res.avg_fill_price,
            error=ad_res.error,
        )
        return updated, True

    def transition_state(
        self,
        *,
        client_order_id: str,
        new_state: str,
        broker_order_id: Optional[str] = None,
        fill_qty_delta: int = 0,
        fill_price: Optional[Decimal] = None,
        error: Optional[str] = None,
    ) -> OMSOrder:
        """Strictly enforce legal transitions and compute Decimal weighted avg fill price."""
        target = new_state.strip().upper()
        with psycopg.connect(self._db_dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT state, qty, filled_qty, avg_fill_price, broker_order_id
                    FROM oms_orders
                    WHERE client_order_id = %s
                    FOR UPDATE
                    """,
                    (client_order_id,),
                )
                row = cur.fetchone()
                if row is None:
                    raise KeyError(f"Unknown client_order_id={client_order_id!r}")
                cur_state, total_qty, prev_filled, prev_avg, prev_boid = row

                allowed = LEGAL_TRANSITIONS.get(cur_state, set())
                if target not in allowed:
                    raise ValueError(
                        f"Illegal OMS state transition: {cur_state} -> {target} "
                        f"for {client_order_id}"
                    )

                new_filled = int(prev_filled) + int(fill_qty_delta)
                if new_filled > int(total_qty):
                    raise ValueError(
                        f"Overfill rejected for {client_order_id}: {new_filled} > {total_qty}"
                    )

                new_avg = prev_avg
                if fill_qty_delta > 0 and fill_price is not None:
                    prev_cost = (
                        (prev_avg or Decimal("0.00")) * Decimal(int(prev_filled))
                    )
                    add_cost = fill_price * Decimal(int(fill_qty_delta))
                    new_avg = _q2((prev_cost + add_cost) / Decimal(new_filled))

                cur.execute(
                    """
                    UPDATE oms_orders
                    SET state = %s,
                        broker_order_id = COALESCE(%s, broker_order_id),
                        filled_qty = %s,
                        avg_fill_price = %s,
                        last_error = COALESCE(%s, last_error),
                        updated_at = %s
                    WHERE client_order_id = %s
                    """,
                    (
                        target,
                        broker_order_id or prev_boid,
                        new_filled,
                        new_avg,
                        error,
                        datetime.now(timezone.utc),
                        client_order_id,
                    ),
                )
            conn.commit()

        order = self._fetch_order(client_order_id)
        assert order is not None
        return order
