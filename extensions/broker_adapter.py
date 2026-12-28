"""BrokerAdapter protocol, ShadowBrokerAdapter, LiveBrokerAdapter stub, and reconciliation."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Optional, Protocol
from zoneinfo import ZoneInfo

import psycopg

from extensions.risk_cage import DEFAULT_DB_DSN

IST = ZoneInfo("Asia/Kolkata")
TWO_DP = Decimal("0.01")
REPO_ROOT = Path(__file__).resolve().parent.parent
GRADUATION_TOKEN_PATH = REPO_ROOT / "reports" / "graduation_token.json"


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class AdapterOrderResult:
    broker_order_id: str
    state: str  # SUBMITTED | OPEN | PARTIAL | FILLED | CANCELLED | REJECTED
    filled_qty: int = 0
    avg_fill_price: Optional[Decimal] = None
    error: Optional[str] = None


class BrokerAdapter(Protocol):
    name: str

    def place_limit_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: str,
        qty: int,
        limit_price: Decimal,
    ) -> AdapterOrderResult: ...

    def get_order_status(self, broker_order_id: str) -> AdapterOrderResult: ...

    def cancel_order(self, broker_order_id: str) -> AdapterOrderResult: ...

    def cancel_all_open_orders(self) -> int: ...

    def get_positions(self) -> dict[str, int]: ...


class ShadowBrokerAdapter:
    """In-memory shadow adapter simulating realistic order states for testing."""

    name = "SHADOW"

    def __init__(
        self,
        *,
        simulated_positions: Optional[dict[str, int]] = None,
        initial_state: str = "SUBMITTED",
    ) -> None:
        self._counter = 0
        self._orders: dict[str, AdapterOrderResult] = {}
        self._positions: dict[str, int] = dict(simulated_positions or {})
        self._initial_state = initial_state
        self.cancel_all_called = False

    def place_limit_order(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: str,
        qty: int,
        limit_price: Decimal,
    ) -> AdapterOrderResult:
        self._counter += 1
        oid = f"SHD-{self._counter:06d}"
        res = AdapterOrderResult(
            broker_order_id=oid,
            state=self._initial_state,
            filled_qty=qty if self._initial_state == "FILLED" else 0,
            avg_fill_price=_q2(limit_price) if self._initial_state == "FILLED" else None,
        )
        self._orders[oid] = res
        return res

    def get_order_status(self, broker_order_id: str) -> AdapterOrderResult:
        if broker_order_id not in self._orders:
            raise KeyError(f"Unknown shadow broker_order_id={broker_order_id!r}")
        return self._orders[broker_order_id]

    def cancel_order(self, broker_order_id: str) -> AdapterOrderResult:
        if broker_order_id not in self._orders:
            raise KeyError(f"Unknown shadow broker_order_id={broker_order_id!r}")
        prev = self._orders[broker_order_id]
        cancelled = AdapterOrderResult(
            broker_order_id=broker_order_id,
            state="CANCELLED",
            filled_qty=prev.filled_qty,
            avg_fill_price=prev.avg_fill_price,
        )
        self._orders[broker_order_id] = cancelled
        return cancelled

    def cancel_all_open_orders(self) -> int:
        self.cancel_all_called = True
        cancelled_count = 0
        for oid, ord_res in list(self._orders.items()):
            if ord_res.state in ("SUBMITTED", "OPEN", "PARTIAL"):
                self.cancel_order(oid)
                cancelled_count += 1
        return cancelled_count

    def get_positions(self) -> dict[str, int]:
        return dict(self._positions)


class LiveBrokerAdapter:
    """Scaffolded live broker stub that HARD-RAISES unless formally graduated."""

    name = "INDSTOCKS"

    def __init__(self, graduation_token_path: Optional[Path] = None) -> None:
        self._token_path = graduation_token_path or GRADUATION_TOKEN_PATH
        self._assert_live_allowed()

    def _assert_live_allowed(self) -> None:
        live_enabled = os.environ.get("LIVE_EXECUTION_ENABLED", "false").strip().lower()
        if live_enabled != "true":
            raise RuntimeError(
                "LiveBrokerAdapter blocked: LIVE_EXECUTION_ENABLED must be 'true' "
                "for live execution."
            )
        if not self._token_path.exists():
            raise RuntimeError(
                f"LiveBrokerAdapter blocked: missing signed graduation token at {self._token_path}"
            )
        raise RuntimeError(
            "LiveBrokerAdapter blocked: formal signed graduation verification is required."
        )

    def place_limit_order(self, **kwargs: Any) -> AdapterOrderResult:
        self._assert_live_allowed()
        raise AssertionError("unreachable")

    def get_order_status(self, broker_order_id: str) -> AdapterOrderResult:
        self._assert_live_allowed()
        raise AssertionError("unreachable")

    def cancel_order(self, broker_order_id: str) -> AdapterOrderResult:
        self._assert_live_allowed()
        raise AssertionError("unreachable")

    def cancel_all_open_orders(self) -> int:
        self._assert_live_allowed()
        raise AssertionError("unreachable")

    def get_positions(self) -> dict[str, int]:
        self._assert_live_allowed()
        raise AssertionError("unreachable")


def reconcile_positions(
    adapter: BrokerAdapter,
    *,
    db_dsn: Optional[str] = None,
) -> tuple[bool, str]:
    """Compare local OPEN paper_positions vs broker positions; panic-halt on mismatch."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT symbol, side, qty
                FROM paper_positions
                WHERE status = 'OPEN'
                """
            )
            local_pos: dict[str, int] = {}
            for sym, side, qty in cur.fetchall():
                signed_qty = int(qty) if str(side).upper() == "LONG" else -int(qty)
                key = str(sym).upper()
                local_pos[key] = local_pos.get(key, 0) + signed_qty

    broker_pos = {k.upper(): int(v) for k, v in adapter.get_positions().items() if int(v) != 0}
    if local_pos == broker_pos:
        return True, f"Positions reconciled cleanly ({len(local_pos)} symbol(s))."

    cancelled = adapter.cancel_all_open_orders()
    reason = (
        f"POSITION_MISMATCH: local={local_pos}, broker={broker_pos} "
        f"(panic-cancelled {cancelled} open order(s))"
    )
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE paper_portfolio_state
                SET kill_switch_active = TRUE,
                    kill_switch_reason = %s,
                    kill_switch_at = %s
                WHERE id = 1
                """,
                (reason, datetime.now(IST)),
            )
        conn.commit()
    return False, reason
