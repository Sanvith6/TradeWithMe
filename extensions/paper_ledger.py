"""PostgreSQL-backed paper trade ledger gated by RiskCage."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional

import psycopg
from psycopg.types.json import Jsonb

from extensions.risk_cage import (
    DEFAULT_DB_DSN,
    DEFAULT_SLIPPAGE_BPS,
    RiskCage,
    RiskDecision,
    estimate_nse_charges,
)

TWO_DP = Decimal("0.01")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class OpenPositionResult:
    decision: RiskDecision
    position_id: Optional[int]


class PaperLedger:
    """Paper-only ledger ensuring every position passes RiskCage first."""

    def __init__(self, db_dsn: Optional[str] = None) -> None:
        self._db_dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
        self._risk_cage = RiskCage(db_dsn=self._db_dsn)

    def open_position(
        self,
        *,
        symbol: str,
        side: str,
        entry_price: Decimal,
        stop_loss: Decimal,
        target_price: Decimal,
        thesis_snapshot: dict[str, Any],
        slippage_bps: Decimal = DEFAULT_SLIPPAGE_BPS,
    ) -> OpenPositionResult:
        """Gate trade through RiskCage; open paper_positions row only if approved."""
        decision = self._risk_cage.evaluate(
            symbol=symbol,
            side=side,
            entry_price=entry_price,
            stop_loss=stop_loss,
            target_price=target_price,
            slippage_bps=slippage_bps,
        )
        if not decision.approved or decision.estimated_charges is None:
            return OpenPositionResult(decision=decision, position_id=None)

        entry_fees = decision.estimated_charges.total_charges
        notional = _q2(entry_price * Decimal(decision.qty))
        cash_delta = -(notional + entry_fees) if decision.side == "LONG" else -entry_fees
        opened_at = datetime.now(timezone.utc)
        enriched_thesis = {
            **thesis_snapshot,
            "sector": decision.sector,
            "vix_regime": decision.vix_regime,
            "vix_value": (
                str(decision.vix_value) if decision.vix_value is not None else None
            ),
        }

        with psycopg.connect(self._db_dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO paper_positions (
                        symbol, sector, side, qty, entry_price, stop_loss, target_price,
                        status, opened_at, entry_fees, thesis_snapshot
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 'OPEN', %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        decision.symbol,
                        decision.sector,
                        decision.side,
                        decision.qty,
                        _q2(entry_price),
                        _q2(stop_loss),
                        _q2(target_price),
                        opened_at,
                        entry_fees,
                        Jsonb(enriched_thesis),
                    ),
                )
                position_id = int(cur.fetchone()[0])

                cur.execute(
                    """
                    UPDATE paper_portfolio_state
                    SET cash_balance = cash_balance + %s
                    WHERE id = 1
                    """,
                    (cash_delta,),
                )
            conn.commit()

        return OpenPositionResult(decision=decision, position_id=position_id)

    def close_position(
        self,
        *,
        position_id: int,
        exit_price: Decimal,
        exit_reason: str,
        slippage_bps: Decimal = DEFAULT_SLIPPAGE_BPS,
    ) -> Decimal:
        """Close an OPEN paper position and return realized net PnL."""
        closed_at = datetime.now(timezone.utc)
        with psycopg.connect(self._db_dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT side, qty, entry_price, entry_fees, status
                    FROM paper_positions
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (position_id,),
                )
                row = cur.fetchone()
                if row is None:
                    raise ValueError(f"Position id={position_id} not found")
                side, qty, entry_price, entry_fees, status = row
                if status != "OPEN":
                    raise ValueError(f"Position id={position_id} is already {status}")

                qty_dec = Decimal(int(qty))
                exit_notional = _q2(exit_price * qty_dec)
                exit_side = "SELL" if side == "LONG" else "BUY"
                exit_charges = estimate_nse_charges(
                    turnover=exit_notional,
                    side=exit_side,
                    slippage_bps=slippage_bps,
                )
                exit_fees = exit_charges.total_charges

                if side == "LONG":
                    gross_pnl = _q2((exit_price - entry_price) * qty_dec)
                    cash_credit = _q2(exit_notional - exit_fees)
                else:
                    gross_pnl = _q2((entry_price - exit_price) * qty_dec)
                    cash_credit = _q2(gross_pnl - exit_fees)

                net_pnl = _q2(gross_pnl - entry_fees - exit_fees)

                cur.execute(
                    """
                    UPDATE paper_positions
                    SET status = 'CLOSED',
                        closed_at = %s,
                        exit_price = %s,
                        exit_reason = %s,
                        exit_fees = %s,
                        net_pnl = %s
                    WHERE id = %s
                    """,
                    (closed_at, _q2(exit_price), exit_reason, exit_fees, net_pnl, position_id),
                )
                cur.execute(
                    """
                    UPDATE paper_portfolio_state
                    SET cash_balance = cash_balance + %s
                    WHERE id = 1
                    """,
                    (cash_credit,),
                )
            conn.commit()

        return net_pnl
