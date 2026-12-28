"""Tests for EOD reconciliation, trade reflections, and get_past_lessons MCP tool."""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from fastmcp import Client

from extensions.data_mcp_server import mcp
from extensions.eod_reconcile import EODCandle, reconcile_open_positions
from extensions.paper_ledger import PaperLedger
from extensions.reflection_memory import generate_missing_reflections
from extensions.risk_cage import DEFAULT_DB_DSN, estimate_nse_charges

TEST_PREFIX = "TSTEOD"


def _extract_payload(result: Any) -> dict[str, Any]:
    data = getattr(result, "data", None)
    if isinstance(data, dict):
        return data
    content = getattr(result, "content", None) or []
    if content and hasattr(content[0], "text"):
        return json.loads(content[0].text)
    raise AssertionError(f"Unexpected MCP call_tool result: {result!r}")


@pytest.fixture()
def isolated_eod_db(monkeypatch: pytest.MonkeyPatch) -> str:
    dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    monkeypatch.setenv("DB_DSN", dsn)

    def _cleanup() -> None:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM trade_reflections WHERE symbol LIKE %s",
                    (f"{TEST_PREFIX}%",),
                )
                cur.execute(
                    "DELETE FROM paper_positions WHERE symbol LIKE %s",
                    (f"{TEST_PREFIX}%",),
                )
                cur.execute(
                    "DELETE FROM risk_events WHERE symbol LIKE %s",
                    (f"{TEST_PREFIX}%",),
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


async def test_eod_stop_loss_reflection_and_past_lessons_mcp(isolated_eod_db: str) -> None:
    sym = f"{TEST_PREFIX}REL"
    ledger = PaperLedger(db_dsn=isolated_eod_db)

    opened = ledger.open_position(
        symbol=sym,
        side="LONG",
        entry_price=Decimal("1000.00"),
        stop_loss=Decimal("950.00"),
        target_price=Decimal("1100.00"),
        thesis_snapshot={"bull_case": "Strong Q3 revenue", "bear_case": "Margin risk"},
    )
    assert opened.decision.approved is True
    assert opened.position_id is not None
    qty = opened.decision.qty
    assert qty == 100

    # Mock EOD candle breaching stop-loss (940 <= 950)
    def mock_candle(_symbol: str) -> EODCandle:
        return EODCandle(
            symbol=sym,
            trade_date=date(2026, 12, 28),
            open=Decimal("990.00"),
            high=Decimal("995.00"),
            low=Decimal("940.00"),
            close=Decimal("945.00"),
            volume=1500000,
        )

    actions, _ks = reconcile_open_positions(
        db_dsn=isolated_eod_db,
        candle_fetcher=mock_candle,
    )
    assert len(actions) == 1
    act = actions[0]
    assert act.exit_reason == "STOP_LOSS"
    assert act.exit_price == Decimal("950.00")

    # Independent Decimal net PnL verification
    entry_charges = estimate_nse_charges(Decimal("100000.00"), "BUY").total_charges
    exit_charges = estimate_nse_charges(Decimal("95000.00"), "SELL").total_charges
    gross_pnl = (Decimal("950.00") - Decimal("1000.00")) * Decimal(qty)
    expected_net_pnl = gross_pnl - entry_charges - exit_charges
    assert act.net_pnl == expected_net_pnl
    assert act.net_pnl < Decimal("0")

    # Mock LLM reflection generator
    def mock_reflect(_prompt: str) -> dict[str, Any]:
        return {
            "what_worked": "Stop-loss limited downside cleanly.",
            "what_failed": "Entered ahead of margin compression breakdown.",
            "lesson_rule": "Wait for post-earnings range confirmation before entering longs.",
            "regime_tag": "high_volatility",
        }

    reflections = generate_missing_reflections(
        db_dsn=isolated_eod_db,
        reflect_fn=mock_reflect,
    )
    assert len(reflections) == 1
    ref = reflections[0]
    assert ref.symbol == sym
    assert ref.outcome == "LOSS"
    assert ref.net_pnl == expected_net_pnl
    assert ref.regime_tag == "high_volatility"

    # Re-running reflection generation should be idempotent (0 new rows)
    assert generate_missing_reflections(db_dsn=isolated_eod_db, reflect_fn=mock_reflect) == []

    # Verify get_past_lessons via FastMCP in-memory Client
    async with Client(mcp) as client:
        res = await client.call_tool("get_past_lessons", {"symbol": sym.lower(), "limit": 5})
        payload = _extract_payload(res)

    assert payload["symbol"] == sym
    assert payload["limit"] == 5
    assert len(payload["symbol_lessons"]) == 1
    assert payload["symbol_lessons"][0]["outcome"] == "LOSS"
    assert payload["symbol_lessons"][0]["lesson_rule"].startswith("Wait for post-earnings")
    assert any(item["symbol"] == sym for item in payload["global_loss_lessons"])

    # Verify timestamp sanity in DB
    with psycopg.connect(isolated_eod_db) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT closed_at FROM paper_positions WHERE id = %s",
                (opened.position_id,),
            )
            closed_at = cur.fetchone()[0]
    assert closed_at is not None
    assert closed_at <= datetime.now(timezone.utc)
