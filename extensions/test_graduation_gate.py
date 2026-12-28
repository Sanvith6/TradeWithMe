"""Tests for the 7-criteria Graduation Gate (immature FAIL vs seeded 7/7 PASS)."""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest

from extensions.graduation_gate import evaluate_graduation, main
from extensions.risk_cage import DEFAULT_DB_DSN

IST = ZoneInfo("Asia/Kolkata")
WATCHLIST = ("TSTGR1", "TSTGR2")


@pytest.fixture()
def isolated_grad_db() -> str:
    dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)

    def _cleanup() -> None:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM paper_positions WHERE symbol LIKE 'TSTGR%'")
                cur.execute("DELETE FROM quarterly_financials WHERE symbol LIKE 'TSTGR%'")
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


def test_immature_portfolio_fails_nonzero(
    isolated_grad_db: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DB_DSN", isolated_grad_db)
    monkeypatch.setenv("LIVE_EXECUTION_ENABLED", "false")
    all_ok, results = evaluate_graduation(
        db_dsn=isolated_grad_db,
        wfa_path=tmp_path / "missing_wfa.json",
        token_path=tmp_path / "missing_token.json",
        env_override={"WHITELISTED_STATIC_IP": "", "LIVE_CAPITAL_CAP_INR": ""},
        watchlist=WATCHLIST,
    )
    assert all_ok is False
    assert any(not r.passed for r in results)
    assert main([]) == 1


def test_seeded_passing_portfolio_passes_all_7(
    isolated_grad_db: str,
    tmp_path: Path,
) -> None:
    now_utc = datetime.now(timezone.utc)
    with psycopg.connect(isolated_grad_db) as conn:
        with conn.cursor() as cur:
            # Seed 25 closed trades spanning 25 distinct days: 18 wins (+1000), 7 losses (-400)
            # Net PnL = +15,200; PF = 18000 / 2800 = 6.43; Max DD << 8%
            for i in range(25):
                closed_ts = now_utc - timedelta(days=i + 1)
                pnl = Decimal("1000.00") if i < 18 else Decimal("-400.00")
                cur.execute(
                    """
                    INSERT INTO paper_positions (
                        symbol, sector, side, qty, entry_price, stop_loss, target_price,
                        status, opened_at, closed_at, exit_price, exit_reason,
                        entry_fees, exit_fees, net_pnl, thesis_snapshot
                    )
                    VALUES (
                        'TSTGR1', 'IT', 'LONG', 10, 1000, 950, 1100,
                        'CLOSED', %s, %s, 1100, 'TARGET_HIT', 10, 10, %s, '{}'::jsonb
                    )
                    """,
                    (closed_ts - timedelta(hours=6), closed_ts, pnl),
                )
            # Seed XBRL rows for all watchlist symbols
            for sym in WATCHLIST:
                cur.execute(
                    """
                    INSERT INTO quarterly_financials (
                        symbol, period_end, is_consolidated, revenue, pat,
                        raw_facts, source_file
                    )
                    VALUES (%s, %s, TRUE, 10000.00, 1500.00, '{}'::jsonb, 'test.xml')
                    """,
                    (sym, date(2026, 9, 30)),
                )
        conn.commit()

    wfa_file = tmp_path / "wfa_latest.json"
    wfa_file.write_text(
        json.dumps({"stitched_oos": {"wfe": "0.68", "total_net_return_pct": "12.50"}}),
        encoding="utf-8",
    )

    token_file = tmp_path / "token.json"
    token_file.write_text(
        json.dumps(
            {
                "access_token": "valid-today-token",
                "issued_at": datetime.now(IST).isoformat(),
                "expires_at": (now_utc + timedelta(hours=8)).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    all_ok, results = evaluate_graduation(
        db_dsn=isolated_grad_db,
        wfa_path=wfa_file,
        token_path=token_file,
        env_override={
            "WHITELISTED_STATIC_IP": "203.0.113.10",
            "MOCK_EGRESS_IP": "203.0.113.10",
            "SKOPAQ_ALGO_TAG": "SKOPAQ_SHADOW_SWING_V1",
            "LIVE_CAPITAL_CAP_INR": "100000.00",  # exactly 20% of 500,000
            "SKOPAQ_REQUIRE_APPROVAL": "true",
        },
        watchlist=WATCHLIST,
    )
    assert all_ok is True, f"Failed criteria: {[r for r in results if not r.passed]}"
    assert sum(1 for r in results if r.passed) == 7
