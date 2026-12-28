"""Automated pre-market and post-market job scheduler."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import psycopg

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extensions.approval_cli import expire_stale_proposals  # noqa: E402
from extensions.heartbeats import record_heartbeat_finish, record_heartbeat_start  # noqa: E402
from extensions.notifier import (  # noqa: E402
    send_eod_scorecard,
    send_error_alert,
    send_premarket_card,
)
from extensions.nse_calendar import get_holiday_info, is_nse_trading_day  # noqa: E402
from extensions.risk_cage import DEFAULT_DB_DSN  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
TWO_DP = Decimal("0.01")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _db_dsn() -> str:
    return os.environ.get("DB_DSN", DEFAULT_DB_DSN)


def _is_nse_weekend(now_ist: datetime) -> bool:
    return now_ist.weekday() >= 5  # Saturday=5, Sunday=6


def _run_step(name: str, cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    print(f"[SCHEDULER] Running step '{name}': {' '.join(cmd)}")
    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.stdout:
        print(proc.stdout.rstrip())
    if proc.stderr:
        print(proc.stderr.rstrip(), file=sys.stderr)
    return proc


def _load_kill_switch_state(db_dsn: str) -> dict[str, Any]:
    with psycopg.connect(db_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cash_balance, daily_peak_equity, kill_switch_active,
                       kill_switch_reason, kill_switch_at
                FROM paper_portfolio_state
                WHERE id = 1
                """
            )
            row = cur.fetchone()
    if row is None:
        return {"kill_switch_active": False}
    return {
        "cash_balance": str(row[0]),
        "daily_peak_equity": str(row[1]),
        "kill_switch_active": bool(row[2]),
        "kill_switch_reason": row[3],
        "kill_switch_at": row[4].isoformat() if row[4] else None,
    }


def _load_recent_risk_decisions(db_dsn: str) -> list[dict[str, Any]]:
    with psycopg.connect(db_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT symbol, decision, reason, details
                FROM risk_events
                WHERE created_at >= NOW() - INTERVAL '15 minutes'
                  AND symbol IS DISTINCT FROM 'SYSTEM'
                  AND action IN ('LONG', 'SHORT', 'BUY', 'SELL')
                ORDER BY id DESC
                LIMIT 20
                """
            )
            rows = cur.fetchall()
    decisions: list[dict[str, Any]] = []
    for sym, decision, reason, details in rows:
        det = details if isinstance(details, dict) else {}
        decisions.append(
            {
                "symbol": sym,
                "approved": decision == "APPROVED",
                "reason": reason,
                "entry": det.get("entry_price", "N/A"),
                "stop": det.get("stop_loss", "N/A"),
                "target": det.get("target_price", "N/A"),
                "qty": det.get("qty", 0),
                "risk_inr": det.get("risk_budget", "N/A"),
                "citation": det.get("citation", "XBRL/Catalysts"),
            }
        )
    return decisions


def _load_eod_snapshot(
    db_dsn: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    with psycopg.connect(db_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT symbol, side, exit_reason, exit_price, net_pnl
                FROM paper_positions
                WHERE status = 'CLOSED'
                  AND closed_at >= CURRENT_DATE
                ORDER BY closed_at DESC
                """
            )
            closed_rows = cur.fetchall()

            cur.execute(
                """
                SELECT symbol, qty, entry_price
                FROM paper_positions
                WHERE status = 'OPEN'
                """
            )
            open_rows = cur.fetchall()

            cur.execute(
                """
                SELECT cash_balance, daily_peak_equity
                FROM paper_portfolio_state
                WHERE id = 1
                """
            )
            state_row = cur.fetchone()

            cur.execute(
                """
                SELECT symbol, outcome, lesson_rule
                FROM trade_reflections
                WHERE created_at >= CURRENT_DATE
                ORDER BY id DESC
                """
            )
            lesson_rows = cur.fetchall()

    closed_trades = [
        {
            "symbol": r[0],
            "side": r[1],
            "exit_reason": r[2],
            "exit_price": str(r[3]),
            "net_pnl": str(r[4]),
        }
        for r in closed_rows
    ]
    open_positions = [
        {"symbol": r[0], "qty": int(r[1]), "entry_price": str(r[2])} for r in open_rows
    ]
    closed_pnl = sum((r[4] or Decimal("0.00") for r in closed_rows), Decimal("0.00"))
    cash_balance = state_row[0] if state_row else Decimal("0.00")
    peak_equity = state_row[1] if state_row else Decimal("0.00")
    open_val = sum((r[2] * Decimal(int(r[1])) for r in open_rows), Decimal("0.00"))
    total_equity = _q2(cash_balance + open_val)
    if peak_equity > Decimal("0"):
        dd_pct = _q2(((peak_equity - total_equity) / peak_equity) * Decimal("100"))
    else:
        dd_pct = Decimal("0.00")

    metrics = {
        "total_equity": str(total_equity),
        "cash_balance": str(_q2(cash_balance)),
        "drawdown_pct": str(max(Decimal("0.00"), dd_pct)),
        "closed_pnl_net": str(_q2(closed_pnl)),
    }
    new_lessons = [
        {"symbol": r[0], "outcome": r[1], "lesson_rule": r[2]} for r in lesson_rows
    ]
    return closed_trades, open_positions, metrics, new_lessons


def run_premarket(symbols: str, skip_crawl: bool, require_approval: bool = True) -> int:
    dsn = _db_dsn()
    env = os.environ.copy()
    env["DB_DSN"] = dsn
    env["PYTHONPATH"] = str(REPO_ROOT)

    # 1. verify_all.py gate — abort immediately on failure
    verify_proc = _run_step("verify_all", [sys.executable, "extensions/verify_all.py"], env)
    if verify_proc.returncode != 0:
        send_error_alert("premarket", "verify_all.py pre-flight gate failed.")
        return 1

    # 2. catalyst_worker.py (unless --skip-crawl)
    if not skip_crawl:
        cat_proc = _run_step(
            "catalyst_worker",
            [sys.executable, "extensions/catalyst_worker.py", "--symbols", symbols],
            env,
        )
        if cat_proc.returncode != 0:
            send_error_alert("premarket", "catalyst_worker.py exited with non-zero status.")
            return 1

    # 3. run_daily_brief.py --record-paper --skip-crawl (HITL --require-approval by default)
    brief_cmd = [
        sys.executable,
        "extensions/run_daily_brief.py",
        "--symbols",
        symbols,
        "--skip-crawl",
        "--record-paper",
    ]
    if require_approval:
        brief_cmd.append("--require-approval")
    brief_proc = _run_step("run_daily_brief", brief_cmd, env)
    if brief_proc.returncode != 0:
        send_error_alert("premarket", "run_daily_brief.py exited with non-zero status.")
        return 1

    # 4. send_premarket_card
    trade_date = datetime.now(IST).strftime("%Y-%m-%d")
    report_path = REPO_ROOT / "reports" / f"brief_{trade_date}.md"
    summary = f"Daily brief generated for {symbols} ({report_path.name})."
    ks_state = _load_kill_switch_state(dsn)
    decisions = _load_recent_risk_decisions(dsn)
    send_premarket_card(summary, decisions, ks_state)
    return 0


def run_postmarket() -> int:
    dsn = _db_dsn()
    env = os.environ.copy()
    env["DB_DSN"] = dsn
    env["PYTHONPATH"] = str(REPO_ROOT)

    # 1. eod_reconcile.py
    eod_proc = _run_step("eod_reconcile", [sys.executable, "extensions/eod_reconcile.py"], env)
    if eod_proc.returncode != 0:
        send_error_alert("postmarket", "eod_reconcile.py exited with non-zero status.")
        return 1

    # 2. reflection_memory.py (best-effort if no LLM API key is configured)
    refl_proc = _run_step(
        "reflection_memory",
        [sys.executable, "extensions/reflection_memory.py"],
        env,
    )
    if refl_proc.returncode != 0:
        print("[WARN] reflection_memory.py exited non-zero; continuing to scorecard.")

    # 3. send_eod_scorecard
    closed_trades, open_positions, metrics, new_lessons = _load_eod_snapshot(dsn)
    send_eod_scorecard(closed_trades, open_positions, metrics, new_lessons)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Skopaq extensions daily scheduler.")
    parser.add_argument(
        "--job",
        required=True,
        choices=("premarket", "expire", "postmarket"),
        help="Scheduled job to run.",
    )
    parser.add_argument(
        "--symbols",
        type=str,
        default="RELIANCE",
        help="Comma-separated symbols for premarket job (default: RELIANCE).",
    )
    parser.add_argument(
        "--skip-crawl",
        action="store_true",
        help="Skip catalyst_worker step during premarket.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Run even on NSE weekends (Saturday/Sunday IST).",
    )
    parser.add_argument(
        "--require-approval",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Queue premarket setups in paper_proposals PENDING (default: True).",
    )
    args = parser.parse_args(argv)

    now_ist = datetime.now(IST)
    today_ist = now_ist.date()
    if not is_nse_trading_day(today_ist) and not args.force:
        hol = get_holiday_info(today_ist)
        if hol is not None:
            note = f"NSE holiday: {hol.name}"
            if hol.muhurat_session:
                note += " (regular session closed; Muhurat session only)"
            print(f"Skipping {args.job} job on {today_ist.isoformat()} — {note}.")
        else:
            note = f"{now_ist.strftime('%A')} is an NSE weekend (IST)"
            print(f"Skipping {args.job} job: {note}.")
        record_heartbeat_finish(
            args.job, "SKIPPED_HOLIDAY", db_dsn=_db_dsn(), details={"reason": note}
        )
        return 0

    started = record_heartbeat_start(args.job, db_dsn=_db_dsn())
    try:
        if args.job == "premarket":
            rc = run_premarket(
                symbols=args.symbols,
                skip_crawl=args.skip_crawl,
                require_approval=args.require_approval,
            )
        elif args.job == "expire":
            count = expire_stale_proposals(db_dsn=_db_dsn())
            print(f"Expired {count} stale proposal(s).")
            rc = 0
        else:
            rc = run_postmarket()
    except Exception as exc:
        record_heartbeat_finish(
            args.job, "FAILED", started_at=started, db_dsn=_db_dsn(), details={"error": str(exc)}
        )
        raise
    record_heartbeat_finish(
        args.job, "OK" if rc == 0 else "FAILED", started_at=started, db_dsn=_db_dsn()
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
