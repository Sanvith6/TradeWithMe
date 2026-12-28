"""Read-only Weekly Attribution & Calibration engine (Decimal only, zero floats)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Callable, Optional

import psycopg

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extensions.backtest_wfa import compute_bootstrap_pvalue  # noqa: E402
from extensions.drift_monitor import run_drift_check  # noqa: E402
from extensions.heartbeats import record_heartbeat_finish, record_heartbeat_start  # noqa: E402
from extensions.notifier import send_weekly_attribution  # noqa: E402
from extensions.nse_calendar import count_trading_days  # noqa: E402
from extensions.risk_cage import DEFAULT_DB_DSN  # noqa: E402

REPORTS_DIR = REPO_ROOT / "reports"
LATEST_JSON_PATH = REPORTS_DIR / "weekly_attribution_latest.json"
TWO_DP = Decimal("0.01")
SQRT_252 = Decimal("252").sqrt()
MIN_TRADES_FOR_RATIOS = 5
MIN_CF_TRADING_DAYS = 5


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _d(value: Any) -> Decimal:
    if value is None:
        return Decimal("0.00")
    return value if isinstance(value, Decimal) else Decimal(str(value))


def classify_conviction(thesis_snapshot: dict[str, Any]) -> str:
    """Bucket a trade's thesis_snapshot into HIGH / MEDIUM / LOW / UNKNOWN."""
    raw = thesis_snapshot.get("conviction") or thesis_snapshot.get("confidence")
    if raw is None:
        return "UNKNOWN"
    if isinstance(raw, str):
        upper = raw.strip().upper()
        if upper in ("HIGH", "MEDIUM", "LOW"):
            return upper
        try:
            num = Decimal(upper.rstrip("%"))
        except Exception:
            return "UNKNOWN"
    else:
        try:
            num = _d(raw)
        except Exception:
            return "UNKNOWN"

    if num >= Decimal("75"):
        return "HIGH"
    if num >= Decimal("50"):
        return "MEDIUM"
    return "LOW"


def _compute_sharpe_sortino(pnls: list[Decimal]) -> tuple[str, str]:
    """Return annualized (Sharpe, Sortino) strings, or ('N/A', 'N/A') if n < 5."""
    n = len(pnls)
    if n < MIN_TRADES_FOR_RATIOS:
        return "N/A", "N/A"

    n_dec = Decimal(n)
    mean = sum(pnls, Decimal("0.00")) / n_dec
    var = sum(((p - mean) ** 2 for p in pnls), Decimal("0.00")) / Decimal(n - 1)
    std = var.sqrt() if var > 0 else Decimal("0")
    sharpe = str(_q2((mean / std) * SQRT_252)) if std > 0 else "N/A"

    downside_sq = sum((p**2 for p in pnls if p < 0), Decimal("0.00")) / n_dec
    downside_std = downside_sq.sqrt() if downside_sq > 0 else Decimal("0")
    sortino = str(_q2((mean / downside_std) * SQRT_252)) if downside_std > 0 else "N/A"
    return sharpe, sortino


def fetch_latest_close_yfinance(symbol: str) -> Optional[Decimal]:
    import yfinance as yf

    ticker = symbol if symbol.upper().endswith(".NS") else f"{symbol.upper()}.NS"
    hist = yf.Ticker(ticker).history(period="5d", interval="1d", auto_adjust=False)
    if hist is None or hist.empty:
        return None
    val = hist["Close"].dropna().iloc[-1]
    return _q2(Decimal(str(val)))


def _bucket_stats(grouped: dict[str, list[Decimal]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for key in sorted(grouped.keys()):
        pnls = grouped[key]
        cnt = len(pnls)
        wins = sum(1 for p in pnls if p > 0)
        total = sum(pnls, Decimal("0.00"))
        avg = _q2(total / Decimal(cnt)) if cnt else Decimal("0.00")
        wr = _q2((Decimal(wins) / Decimal(cnt)) * Decimal("100")) if cnt else Decimal("0.00")
        out.append(
            {
                "bucket": key,
                "count": cnt,
                "net_pnl": str(_q2(total)),
                "avg_net_pnl": str(avg),
                "win_rate_pct": str(wr),
            }
        )
    return out


def compute_weekly_attribution(
    *,
    db_dsn: Optional[str] = None,
    close_fetcher: Optional[Callable[[str], Optional[Decimal]]] = None,
) -> dict[str, Any]:
    """Compute complete read-only attribution report strictly in Decimal."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    fetcher = close_fetcher or fetch_latest_close_yfinance
    now_utc = datetime.now(timezone.utc)
    today = now_utc.date()

    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET default_transaction_read_only = on")
            cur.execute("SELECT starting_capital FROM paper_portfolio_state WHERE id = 1")
            st_row = cur.fetchone()
            starting_capital = _d(st_row[0]) if st_row else Decimal("500000.00")

            cur.execute(
                """
                SELECT symbol, sector, entry_fees, exit_fees, net_pnl, thesis_snapshot
                FROM paper_positions
                WHERE status = 'CLOSED'
                ORDER BY closed_at ASC NULLS LAST, id ASC
                """
            )
            closed_rows = cur.fetchall()

            cur.execute(
                """
                SELECT id, symbol, side, proposed_entry, qty, status, created_at
                FROM paper_proposals
                WHERE status IN ('REJECTED', 'EXPIRED')
                ORDER BY created_at DESC, id DESC
                """
            )
            cf_rows = cur.fetchall()

    pnls: list[Decimal] = []
    gross_wins = Decimal("0.00")
    gross_losses = Decimal("0.00")
    total_fees = Decimal("0.00")
    conv_groups: dict[str, list[Decimal]] = defaultdict(list)
    regime_groups: dict[str, list[Decimal]] = defaultdict(list)
    sector_groups: dict[str, list[Decimal]] = defaultdict(list)

    equity = starting_capital
    peak = starting_capital
    max_dd = Decimal("0.00")

    for _sym, sector, ef, xf, net_pnl, thesis_raw in closed_rows:
        pnl = _d(net_pnl)
        pnls.append(pnl)
        total_fees += _d(ef) + _d(xf)
        if pnl > 0:
            gross_wins += pnl
        elif pnl < 0:
            gross_losses += abs(pnl)

        equity += pnl
        if equity > peak:
            peak = equity
        if peak > 0:
            dd = ((peak - equity) / peak) * Decimal("100")
            if dd > max_dd:
                max_dd = dd

        thesis = thesis_raw if isinstance(thesis_raw, dict) else {}
        conv_groups[classify_conviction(thesis)].append(pnl)
        regime_groups[str(thesis.get("vix_regime") or "UNKNOWN").upper()].append(pnl)
        sector_groups[str(sector or "UNKNOWN").upper()].append(pnl)

    total_trades = len(pnls)
    total_net_pnl = _q2(sum(pnls, Decimal("0.00")))
    wins = sum(1 for p in pnls if p > 0)
    win_rate = (
        _q2((Decimal(wins) / Decimal(total_trades)) * Decimal("100"))
        if total_trades > 0
        else Decimal("0.00")
    )
    profit_factor = (
        str(_q2(gross_wins / gross_losses))
        if gross_losses > 0
        else ("INF" if gross_wins > 0 else "N/A")
    )
    expectancy = (
        str(_q2(total_net_pnl / Decimal(total_trades))) if total_trades > 0 else "N/A"
    )
    sharpe, sortino = _compute_sharpe_sortino(pnls)
    bs_pval = compute_bootstrap_pvalue(pnls)
    fee_drag_pct = (
        str(_q2((total_fees / gross_wins) * Decimal("100"))) if gross_wins > 0 else "N/A"
    )

    # HITL Counterfactual Audit (>= 5 NSE trading days old)
    counterfactuals: list[dict[str, Any]] = []
    avoided_losses = 0
    skipped_winners = 0
    for prop_id, sym, side, entry, qty, status, created_at in cf_rows:
        created_date = created_at.date() if created_at else today
        age_sessions = count_trading_days(created_date, today)
        if age_sessions < MIN_CF_TRADING_DAYS:
            continue
        try:
            latest_close = fetcher(str(sym).upper())
        except Exception:
            latest_close = None
        if latest_close is None:
            continue

        entry_d = _d(entry)
        qty_d = Decimal(int(qty))
        hypo_pnl = (
            _q2((latest_close - entry_d) * qty_d)
            if str(side).upper() == "LONG"
            else _q2((entry_d - latest_close) * qty_d)
        )
        if hypo_pnl < 0:
            verdict = "AVOIDED_LOSS"
            avoided_losses += 1
        elif hypo_pnl > 0:
            verdict = "SKIPPED_WINNER"
            skipped_winners += 1
        else:
            verdict = "FLAT"

        counterfactuals.append(
            {
                "proposal_id": int(prop_id),
                "symbol": sym,
                "side": side,
                "status": status,
                "trading_days_elapsed": age_sessions,
                "proposed_entry": str(_q2(entry_d)),
                "current_close": str(_q2(latest_close)),
                "hypothetical_pnl": str(hypo_pnl),
                "verdict": verdict,
            }
        )

    return {
        "generated_at": now_utc.isoformat(),
        "core_stats": {
            "total_closed_trades": total_trades,
            "win_rate_pct": str(win_rate),
            "profit_factor": profit_factor,
            "expectancy_inr": expectancy,
            "total_net_pnl_inr": str(total_net_pnl),
            "sharpe_annualized": sharpe,
            "sortino_annualized": sortino,
            "bootstrap_pvalue": str(bs_pval) if bs_pval is not None else "N/A",
            "max_drawdown_pct": str(_q2(max_dd)),
            "total_fee_drag_inr": str(_q2(total_fees)),
            "fee_drag_pct_of_gross_profit": fee_drag_pct,
        },
        "conviction_calibration": _bucket_stats(conv_groups),
        "regime_breakdown": _bucket_stats(regime_groups),
        "sector_breakdown": _bucket_stats(sector_groups),
        "hitl_counterfactual": {
            "evaluated_count": len(counterfactuals),
            "avoided_losses": avoided_losses,
            "skipped_winners": skipped_winners,
            "items": counterfactuals,
        },
    }


def write_attribution_reports(report: dict[str, Any]) -> tuple[Path, Path]:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    LATEST_JSON_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    md_path = REPORTS_DIR / f"weekly_attribution_{today_str}.md"
    cs = report["core_stats"]
    cf = report["hitl_counterfactual"]

    lines = [
        f"# Weekly Attribution & Calibration — {today_str}",
        "",
        f"- **Generated (UTC):** `{report['generated_at']}`",
        "",
        "## Core Portfolio Stats",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Total Closed Trades | {cs['total_closed_trades']} |",
        f"| Win Rate % | {cs['win_rate_pct']}% |",
        f"| Profit Factor | {cs['profit_factor']} |",
        f"| Expectancy / Trade (INR) | {cs['expectancy_inr']} |",
        f"| Total Net PnL (INR) | {cs['total_net_pnl_inr']} |",
        f"| Annualized Sharpe | {cs['sharpe_annualized']} |",
        f"| Annualized Sortino | {cs['sortino_annualized']} |",
        f"| Max Drawdown % | {cs['max_drawdown_pct']}% |",
        f"| Fee + Slippage Drag (INR) | {cs['total_fee_drag_inr']} |",
        f"| Fee Drag % of Gross Profit | {cs['fee_drag_pct_of_gross_profit']} |",
        "",
        "## HITL Counterfactual Audit",
        f"- Evaluated (`>=5` NSE sessions old): `{cf['evaluated_count']}` | "
        f"Avoided Losses: `{cf['avoided_losses']}` | Skipped Winners: `{cf['skipped_winners']}`",
        "",
    ]
    md_path.write_text("\n".join(lines), encoding="utf-8")
    return LATEST_JSON_PATH, md_path


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Weekly Attribution & Calibration engine.")
    parser.add_argument("--notify", action="store_true", help="Send summary via notifier.")
    args = parser.parse_args(argv)

    started = record_heartbeat_start("weekly_attribution")
    report = compute_weekly_attribution()
    drift = run_drift_check(notify=args.notify)
    report["drift_status"] = drift
    json_path, md_path = write_attribution_reports(report)
    if args.notify:
        send_weekly_attribution(report)
    record_heartbeat_finish("weekly_attribution", "OK", started_at=started)
    print(f"Weekly attribution saved: {json_path} | {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
