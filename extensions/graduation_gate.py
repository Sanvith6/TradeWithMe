"""Final Go/No-Go Graduation Gate (7 mandatory criteria, Decimal only)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Optional

import psycopg
from dotenv import dotenv_values

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extensions.broker_session import BrokerSessionManager  # noqa: E402
from extensions.risk_cage import DEFAULT_DB_DSN  # noqa: E402
from extensions.sebi_compliance_guard import assert_live_execution_disabled  # noqa: E402
from extensions.shadow_broker import verify_audit_chain  # noqa: E402

TWO_DP = Decimal("0.01")
WATCHLIST = ("RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK")
BLOCK_PHRASES = (
    "Just a moment",
    "Attention Required",
    "Access Denied",
    "cf-browser-verification",
)
WFA_JSON_PATH = REPO_ROOT / "reports" / "wfa_latest.json"

MIN_CLOSED_TRADES = 25
MIN_TRADING_DAYS = 20
MIN_PROFIT_FACTOR = Decimal("1.25")
MAX_DRAWDOWN_PCT = Decimal("8.00")
MIN_WFE = Decimal("0.50")
MAX_LIVE_RAMP_PCT = Decimal("0.20")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _d(value: Any) -> Decimal:
    if value is None:
        return Decimal("0.00")
    return value if isinstance(value, Decimal) else Decimal(str(value))


@dataclass(frozen=True)
class CriterionResult:
    number: int
    name: str
    passed: bool
    detail: str


def evaluate_graduation(
    *,
    db_dsn: Optional[str] = None,
    wfa_path: Optional[Path] = None,
    token_path: Optional[Path] = None,
    env_override: Optional[dict[str, str]] = None,
    watchlist: tuple[str, ...] = WATCHLIST,
) -> tuple[bool, list[CriterionResult]]:
    """Evaluate all 7 mandatory graduation criteria deterministically."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    wfa_file = wfa_path or WFA_JSON_PATH
    file_env = dotenv_values(REPO_ROOT / ".env") if (REPO_ROOT / ".env").exists() else {}
    env = {
        **{k: str(v) for k, v in file_env.items() if v is not None},
        **os.environ,
        **(env_override or {}),
    }

    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET default_transaction_read_only = on")
            cur.execute(
                """
                SELECT starting_capital, kill_switch_active
                FROM paper_portfolio_state
                WHERE id = 1
                """
            )
            st_row = cur.fetchone()
            starting_capital = _d(st_row[0]) if st_row else Decimal("500000.00")
            kill_switch_active = bool(st_row[1]) if st_row else False

            cur.execute(
                """
                SELECT net_pnl, closed_at
                FROM paper_positions
                WHERE status = 'CLOSED'
                ORDER BY closed_at ASC NULLS LAST, id ASC
                """
            )
            closed_rows = cur.fetchall()

            missing_xbrl: list[str] = []
            for sym in watchlist:
                cur.execute(
                    "SELECT COUNT(*) FROM quarterly_financials WHERE symbol = %s",
                    (sym.upper(),),
                )
                if int(cur.fetchone()[0]) == 0:
                    missing_xbrl.append(sym)

            patterns = [f"%{p}%" for p in BLOCK_PHRASES]
            cur.execute(
                "SELECT COUNT(*) FROM catalyst_events WHERE body_markdown ILIKE ANY(%s)",
                (patterns,),
            )
            blocked_catalysts = int(cur.fetchone()[0])

    # 1. Sample Size (>=25 closed trades across >=20 distinct trading days)
    total_trades = len(closed_rows)
    distinct_days = len({r[1].date() for r in closed_rows if r[1] is not None})
    c1_pass = total_trades >= MIN_CLOSED_TRADES and distinct_days >= MIN_TRADING_DAYS
    c1 = CriterionResult(
        1,
        "Sample Size",
        c1_pass,
        f"{total_trades}/{MIN_CLOSED_TRADES} trades, {distinct_days}/{MIN_TRADING_DAYS} days",
    )

    # 2. Post-Fee Edge (Net PnL > 0, PF >= 1.25, Expectancy > 0)
    pnls = [_d(r[0]) for r in closed_rows]
    total_net_pnl = _q2(sum(pnls, Decimal("0.00")))
    gross_wins = sum((p for p in pnls if p > 0), Decimal("0.00"))
    gross_losses = sum((abs(p) for p in pnls if p < 0), Decimal("0.00"))
    if gross_losses > 0:
        pf: Optional[Decimal] = _q2(gross_wins / gross_losses)
        pf_str = str(pf)
    elif gross_wins > 0:
        pf = Decimal("99.99")
        pf_str = "INF"
    else:
        pf = Decimal("0.00")
        pf_str = "0.00"
    expectancy = _q2(total_net_pnl / Decimal(total_trades)) if total_trades > 0 else Decimal("0.00")
    c2_pass = (
        total_net_pnl > 0
        and pf is not None
        and pf >= MIN_PROFIT_FACTOR
        and expectancy > 0
    )
    c2 = CriterionResult(
        2,
        "Post-Fee Edge",
        c2_pass,
        f"NetPnL={total_net_pnl}, PF={pf_str} (min {MIN_PROFIT_FACTOR}), Exp={expectancy}",
    )

    # 3. Drawdown Discipline (Max DD <= 8.0%, kill switch clear)
    equity = starting_capital
    peak = starting_capital
    max_dd = Decimal("0.00")
    for p in pnls:
        equity += p
        if equity > peak:
            peak = equity
        if peak > 0:
            dd = ((peak - equity) / peak) * Decimal("100")
            if dd > max_dd:
                max_dd = dd
    max_dd_q = _q2(max_dd)
    c3_pass = max_dd_q <= MAX_DRAWDOWN_PCT and not kill_switch_active
    c3 = CriterionResult(
        3,
        "Drawdown Discipline",
        c3_pass,
        f"MaxDD={max_dd_q}% (max {MAX_DRAWDOWN_PCT}%), kill_switch={kill_switch_active}",
    )

    # 4. Walk-Forward Survival (WFE >= 0.50 and positive stitched OOS net return)
    if wfa_file.exists():
        try:
            wfa = json.loads(wfa_file.read_text(encoding="utf-8"))
            stitched = wfa.get("stitched_oos", {})
            wfe = _d(stitched.get("wfe", "0"))
            oos_ret = _d(stitched.get("total_net_return_pct", "0"))
            c4_pass = wfe >= MIN_WFE and oos_ret > 0
            c4_detail = f"WFE={wfe} (min {MIN_WFE}), OOS Return={oos_ret}%"
        except Exception as exc:
            c4_pass = False
            c4_detail = f"Invalid wfa_latest.json: {exc}"
    else:
        c4_pass = False
        c4_detail = f"Missing {wfa_file.name}"
    c4 = CriterionResult(4, "Walk-Forward Survival", c4_pass, c4_detail)

    # 5. Data & Audit Hygiene
    chain_ok, chain_detail = verify_audit_chain(dsn)
    c5_pass = len(missing_xbrl) == 0 and blocked_catalysts == 0 and chain_ok
    c5 = CriterionResult(
        5,
        "Data & Audit Hygiene",
        c5_pass,
        (
            f"missing_xbrl={missing_xbrl or 'none'}, blocked_cat={blocked_catalysts}, "
            f"chain={'PASS' if chain_ok else 'FAIL'} ({chain_detail})"
        ),
    )

    # 6. SEBI 2026 Infrastructure Ready
    whitelisted_ip = env.get("WHITELISTED_STATIC_IP", "").strip()
    egress_ip = (
        env.get("MOCK_EGRESS_IP", "").strip()
        or env.get("LOCAL_EGRESS_IP", "").strip()
    )
    algo_tag = env.get("SKOPAQ_ALGO_TAG", "").strip()
    session_status = BrokerSessionManager(token_path=token_path).validate_session()
    ip_ok = bool(whitelisted_ip) and bool(egress_ip) and whitelisted_ip == egress_ip
    c6_pass = ip_ok and bool(algo_tag) and session_status.valid
    c6 = CriterionResult(
        6,
        "SEBI 2026 Infra Ready",
        c6_pass,
        (
            f"ip_match={ip_ok}, algo_tag={'set' if algo_tag else 'missing'}, "
            f"oauth={'OK' if session_status.valid else 'INVALID'}"
        ),
    )

    # 7. Initial Live Ramp Cap (<= 20% starting capital & HITL enabled)
    cap_raw = env.get("LIVE_CAPITAL_CAP_INR", "").strip()
    hitl_enabled = env.get("SKOPAQ_REQUIRE_APPROVAL", "true").strip().lower() == "true"
    max_cap = _q2(starting_capital * MAX_LIVE_RAMP_PCT)
    try:
        cap_val = _q2(Decimal(cap_raw)) if cap_raw else Decimal("0.00")
    except Exception:
        cap_val = Decimal("0.00")
    c7_pass = cap_val > 0 and cap_val <= max_cap and hitl_enabled
    c7 = CriterionResult(
        7,
        "Initial Live Ramp Cap",
        c7_pass,
        f"LIVE_CAPITAL_CAP_INR={cap_val} (max {max_cap}), HITL={hitl_enabled}",
    )

    results = [c1, c2, c3, c4, c5, c6, c7]
    return all(r.passed for r in results), results


def print_scorecard(results: list[CriterionResult]) -> None:
    met = sum(1 for r in results if r.passed)
    name_w = max(len(r.name) for r in results)
    det_w = max(len(r.detail) for r in results)
    sep = f"+---+{'-' * (name_w + 2)}+------+{'-' * (det_w + 2)}+"
    print(f"\nGraduation Readiness Scorecard ({met} / {len(results)} Criteria Met)")
    print(sep)
    for r in results:
        status = "PASS" if r.passed else "FAIL"
        print(
            f"| {r.number} | {r.name.ljust(name_w)} | {status.ljust(4)} | {r.detail.ljust(det_w)} |"
        )
    print(sep)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Final Go/No-Go graduation gate.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate and print scorecard, exiting 0 even if not yet graduated.",
    )
    args = parser.parse_args(argv)

    assert_live_execution_disabled()
    all_ok, results = evaluate_graduation()
    print_scorecard(results)
    if args.dry_run:
        return 0
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
