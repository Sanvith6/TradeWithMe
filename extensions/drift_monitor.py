"""Backtest-to-live drift and strategy-decay monitor (Decimal only, read-only)."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Optional

import psycopg

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extensions.notifier import send_error_alert  # noqa: E402
from extensions.risk_cage import DEFAULT_DB_DSN  # noqa: E402

REPORTS_DIR = REPO_ROOT / "reports"
WFA_JSON_PATH = REPORTS_DIR / "wfa_latest.json"
DRIFT_JSON_PATH = REPORTS_DIR / "drift_status_latest.json"

MODELED_SLIPPAGE_BPS = Decimal("10.00")
SLIPPAGE_WARN_BPS = Decimal("18.00")
SLIPPAGE_CRITICAL_BPS = Decimal("25.00")
MIN_FILLS_FOR_SLIPPAGE = 5
MIN_TRADES_FOR_DECAY = 15
DECAY_MAX_PF = Decimal("0.85")
ALPHA_DRIFT_THRESHOLD_PCT = Decimal("5.00")
TWO_DP = Decimal("0.01")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _d(value: Any) -> Decimal:
    if value is None:
        return Decimal("0.00")
    return value if isinstance(value, Decimal) else Decimal(str(value))


def compute_slippage_bps_list(
    fill_pairs: list[tuple[Decimal, Decimal, str]],
) -> list[Decimal]:
    """Compute signed adverse slippage in bps from (expected_price, fill_price, side)."""
    out: list[Decimal] = []
    for expected, actual, side in fill_pairs:
        if expected <= 0:
            continue
        is_buy = side.strip().upper() in ("BUY", "LONG")
        diff = (actual - expected) if is_buy else (expected - actual)
        bps = (diff / expected) * Decimal("10000")
        out.append(_q2(bps))
    return out


def evaluate_drift(
    *,
    db_dsn: Optional[str] = None,
    wfa_path: Optional[Path] = None,
    nsei_30d_return_pct: Optional[Decimal] = None,
) -> dict[str, Any]:
    """Evaluate slippage drift, expectancy/DD decay, and benchmark alpha drift."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    wfa_file = wfa_path or WFA_JSON_PATH
    now_utc = datetime.now(timezone.utc)

    wfa_max_dd = Decimal("8.00")
    if wfa_file.exists():
        try:
            wfa = json.loads(wfa_file.read_text(encoding="utf-8"))
            wfa_max_dd = _d(wfa.get("stitched_oos", {}).get("max_drawdown_pct", "8.00"))
        except Exception:
            pass

    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET default_transaction_read_only = on")
            cur.execute("SELECT starting_capital FROM paper_portfolio_state WHERE id = 1")
            st = cur.fetchone()
            starting_capital = _d(st[0]) if st else Decimal("500000.00")

            # 1. Slippage samples from OMS fills
            cur.execute(
                """
                SELECT limit_price, avg_fill_price, side
                FROM oms_orders
                WHERE avg_fill_price IS NOT NULL
                  AND filled_qty > 0
                ORDER BY updated_at DESC
                LIMIT 20
                """
            )
            fill_pairs = [(_d(r[0]), _d(r[1]), str(r[2])) for r in cur.fetchall()]

            # Also include paper_positions linked to paper_proposals when OMS fills absent
            if len(fill_pairs) < MIN_FILLS_FOR_SLIPPAGE:
                cur.execute(
                    """
                    SELECT p.proposed_entry, pos.entry_price, pos.side
                    FROM paper_positions pos
                    JOIN paper_proposals p
                      ON (pos.thesis_snapshot->>'proposal_id')::bigint = p.id
                    ORDER BY pos.opened_at DESC
                    LIMIT 20
                    """
                )
                for r in cur.fetchall():
                    fill_pairs.append((_d(r[0]), _d(r[1]), str(r[2])))

            # 2. Closed trades for rolling 20-trade decay check
            cur.execute(
                """
                SELECT net_pnl, closed_at
                FROM paper_positions
                WHERE status = 'CLOSED'
                ORDER BY closed_at DESC NULLS LAST, id DESC
                LIMIT 20
                """
            )
            closed_rows = cur.fetchall()

    flags: list[str] = []

    # Check 1: Slippage Drift
    bps_list = compute_slippage_bps_list(fill_pairs)
    if len(bps_list) < MIN_FILLS_FOR_SLIPPAGE:
        slippage_status = "INSUFFICIENT_DATA"
        mean_slippage_bps: Optional[str] = None
    else:
        mean_bps = _q2(sum(bps_list, Decimal("0.00")) / Decimal(len(bps_list)))
        mean_slippage_bps = str(mean_bps)
        if mean_bps > SLIPPAGE_CRITICAL_BPS:
            slippage_status = "DRIFT_CRITICAL"
            flags.append("DRIFT_CRITICAL")
        elif mean_bps > SLIPPAGE_WARN_BPS:
            slippage_status = "DRIFT_WARN"
            flags.append("DRIFT_WARN")
        else:
            slippage_status = "OK"

    # Check 2: Expectancy & Win-Rate Decay (rolling 20 closed trades)
    pnls = [_d(r[0]) for r in closed_rows]
    n_closed = len(pnls)
    if n_closed < MIN_TRADES_FOR_DECAY:
        decay_status = "INSUFFICIENT_DATA"
        rolling_exp: Optional[str] = None
        rolling_pf: Optional[str] = None
        rolling_dd: Optional[str] = None
    else:
        total_pnl = sum(pnls, Decimal("0.00"))
        exp = _q2(total_pnl / Decimal(n_closed))
        gross_wins = sum((p for p in pnls if p > 0), Decimal("0.00"))
        gross_losses = sum((abs(p) for p in pnls if p < 0), Decimal("0.00"))
        pf = (
            _q2(gross_wins / gross_losses)
            if gross_losses > 0
            else (Decimal("99.99") if gross_wins > 0 else Decimal("0.00"))
        )
        # Compute rolling DD chronologically
        eq = starting_capital
        peak = starting_capital
        max_dd = Decimal("0.00")
        for p in reversed(pnls):
            eq += p
            if eq > peak:
                peak = eq
            if peak > 0:
                dd = ((peak - eq) / peak) * Decimal("100")
                if dd > max_dd:
                    max_dd = dd
        max_dd_q = _q2(max_dd)
        dd_limit = _q2(wfa_max_dd * Decimal("1.25"))

        rolling_exp = str(exp)
        rolling_pf = str(pf)
        rolling_dd = str(max_dd_q)

        if (exp < 0 and pf < DECAY_MAX_PF) or (wfa_max_dd > 0 and max_dd_q > dd_limit):
            decay_status = "DECAY_ALERT"
            flags.append("DECAY_ALERT")
        else:
            decay_status = "OK"

    # Check 3: Trailing 30-day Benchmark Alpha Drift
    alpha_status = "INSUFFICIENT_DATA"
    alpha_gap_pct: Optional[str] = None
    if n_closed >= MIN_TRADES_FOR_DECAY and nsei_30d_return_pct is not None:
        paper_ret = (
            _q2((sum(pnls, Decimal("0.00")) / starting_capital) * Decimal("100"))
            if starting_capital > 0
            else Decimal("0.00")
        )
        gap = _q2(paper_ret - nsei_30d_return_pct)
        alpha_gap_pct = str(gap)
        if gap < -ALPHA_DRIFT_THRESHOLD_PCT:
            alpha_status = "ALPHA_DRIFT"
            flags.append("ALPHA_DRIFT")
        else:
            alpha_status = "OK"

    # Determine overall badge
    if "DRIFT_CRITICAL" in flags:
        overall = "DRIFT_CRITICAL"
    elif "DECAY_ALERT" in flags:
        overall = "DECAY_ALERT"
    elif "DRIFT_WARN" in flags:
        overall = "DRIFT_WARN"
    elif "ALPHA_DRIFT" in flags:
        overall = "ALPHA_DRIFT"
    elif slippage_status == "INSUFFICIENT_DATA" and decay_status == "INSUFFICIENT_DATA":
        overall = "INSUFFICIENT_DATA"
    else:
        overall = "OK"

    return {
        "generated_at": now_utc.isoformat(),
        "overall_status": overall,
        "flags": flags,
        "slippage": {
            "status": slippage_status,
            "sample_count": len(bps_list),
            "modeled_bps": str(MODELED_SLIPPAGE_BPS),
            "rolling_mean_bps": mean_slippage_bps,
        },
        "decay": {
            "status": decay_status,
            "sample_count": n_closed,
            "rolling_expectancy_inr": rolling_exp,
            "rolling_profit_factor": rolling_pf,
            "rolling_max_drawdown_pct": rolling_dd,
            "wfa_max_drawdown_pct": str(_q2(wfa_max_dd)),
        },
        "alpha_drift": {
            "status": alpha_status,
            "excess_vs_nsei_pct": alpha_gap_pct,
        },
    }


def write_drift_report(report: dict[str, Any], out_path: Optional[Path] = None) -> Path:
    dest = out_path or DRIFT_JSON_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return dest


def run_drift_check(*, notify: bool = True) -> dict[str, Any]:
    report = evaluate_drift()
    write_drift_report(report)
    if notify and report["overall_status"] in ("DRIFT_CRITICAL", "DECAY_ALERT"):
        send_error_alert(
            "drift_monitor",
            f"{report['overall_status']} detected — pause before risking further capital. "
            f"Flags: {report['flags']}",
        )
    return report


def main() -> int:
    report = run_drift_check(notify=True)
    print(f"Drift status: {report['overall_status']} | flags={report['flags']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
