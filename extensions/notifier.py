"""Fail-safe alert delivery (Telegram, Discord, or reports/alerts.log + stdout)."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
ALERTS_LOG = REPO_ROOT / "reports" / "alerts.log"
IST = ZoneInfo("Asia/Kolkata")


def _deliver(message: str) -> str:
    """Deliver message to Telegram/Discord if configured; always fail-safe to log+stdout."""
    load_dotenv(REPO_ROOT / ".env", override=False)
    timestamp = datetime.now(IST).isoformat()
    entry = f"[{timestamp}]\n{message}\n{'-' * 72}\n"

    print(entry, end="")
    ALERTS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with ALERTS_LOG.open("a", encoding="utf-8") as fh:
        fh.write(entry)

    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

    delivered_to: list[str] = ["alerts.log"]

    if tg_token and tg_chat_id:
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                json={"chat_id": tg_chat_id, "text": message[:4000]},
                timeout=10,
            )
            resp.raise_for_status()
            delivered_to.append("telegram")
        except Exception as exc:
            print(f"[WARN] Telegram alert delivery failed: {exc}")

    if discord_url:
        try:
            resp = requests.post(
                discord_url,
                json={"content": message[:1900]},
                timeout=10,
            )
            resp.raise_for_status()
            delivered_to.append("discord")
        except Exception as exc:
            print(f"[WARN] Discord alert delivery failed: {exc}")

    return ",".join(delivered_to)


def send_error_alert(job: str, error: str) -> str:
    """Send a crisp error alert when a scheduled job aborts."""
    msg = "\n".join(
        [
            f"[ALERT] SKOPAQ SCHEDULER FAILURE — {job.upper()}",
            f"Error: {error}",
            "Action: Aborted remaining pipeline steps. Inspect logs and re-run verify_all.py.",
        ]
    )
    return _deliver(msg)


def send_premarket_card(
    brief_summary: str,
    risk_decisions: list[dict[str, Any]],
    kill_switch_state: dict[str, Any],
) -> str:
    """Format and deliver the Pre-Market paper-trading brief card."""
    ks_active = bool(kill_switch_state.get("kill_switch_active", False))
    ks_label = "ACTIVE (HALTED)" if ks_active else "CLEAR"
    lines = [
        "=== PRE-MARKET PAPER BRIEF ===",
        f"Kill Switch: {ks_label}",
        f"Summary: {brief_summary}",
        "",
    ]

    approved = [d for d in risk_decisions if d.get("approved")]
    rejected = [d for d in risk_decisions if not d.get("approved")]

    lines.append(f"Approved Paper Setups ({len(approved)}):")
    if approved:
        for d in approved:
            lines.append(
                f"  - {d.get('symbol')} | Entry={d.get('entry')} | Stop={d.get('stop')} | "
                f"Target={d.get('target')} | Qty={d.get('qty')} | RiskINR={d.get('risk_inr')} | "
                f"Citation={d.get('citation', 'N/A')}"
            )
    else:
        lines.append("  - None")

    lines.append("")
    lines.append(f"Rejected Signals ({len(rejected)}):")
    if rejected:
        for d in rejected:
            lines.append(f"  - {d.get('symbol')} | Reason={d.get('reason', 'unknown')}")
    else:
        lines.append("  - None")

    return _deliver("\n".join(lines))


def send_eod_scorecard(
    closed_trades: list[dict[str, Any]],
    open_positions: list[dict[str, Any]],
    portfolio_metrics: dict[str, Any],
    new_lessons: list[dict[str, Any]],
) -> str:
    """Format and deliver the EOD realized scorecard and reflection lessons."""
    lines = [
        "=== EOD PAPER SCORECARD ===",
        f"Total Equity: INR {portfolio_metrics.get('total_equity', 'N/A')}",
        f"Cash Balance: INR {portfolio_metrics.get('cash_balance', 'N/A')}",
        f"Daily Drawdown: {portfolio_metrics.get('drawdown_pct', '0.00')}%",
        f"Closed PnL (net of fees): INR {portfolio_metrics.get('closed_pnl_net', '0.00')}",
        f"Open Positions: {len(open_positions)}",
        "",
    ]

    lines.append(f"Closed Trades Today ({len(closed_trades)}):")
    if closed_trades:
        for t in closed_trades:
            lines.append(
                f"  - {t.get('symbol')} ({t.get('side')}) | {t.get('exit_reason')} | "
                f"Exit={t.get('exit_price')} | NetPnL={t.get('net_pnl')}"
            )
    else:
        lines.append("  - None")

    lines.append("")
    lines.append(f"New Reflection Rules ({len(new_lessons)}):")
    if new_lessons:
        for lesson in new_lessons:
            lines.append(
                f"  - [{lesson.get('outcome')}] {lesson.get('symbol')}: "
                f"{lesson.get('lesson_rule')}"
            )
    else:
        lines.append("  - None")

    return _deliver("\n".join(lines))


def send_weekly_attribution(report: dict[str, Any]) -> str:
    """Format and deliver the Weekly Attribution & Calibration digest."""
    cs = report.get("core_stats", {})
    cf = report.get("hitl_counterfactual", {})
    msg = "\n".join(
        [
            "=== WEEKLY ATTRIBUTION & CALIBRATION ===",
            f"Closed Trades: {cs.get('total_closed_trades', 0)} | "
            f"Win Rate: {cs.get('win_rate_pct', '0.00')}%",
            f"Profit Factor: {cs.get('profit_factor', 'N/A')} | "
            f"Expectancy: INR {cs.get('expectancy_inr', 'N/A')}",
            f"Sharpe: {cs.get('sharpe_annualized', 'N/A')} | "
            f"Sortino: {cs.get('sortino_annualized', 'N/A')}",
            f"Max DD: {cs.get('max_drawdown_pct', '0.00')}% | "
            f"Fee Drag: INR {cs.get('total_fee_drag_inr', '0.00')} "
            f"({cs.get('fee_drag_pct_of_gross_profit', 'N/A')}% of gross profit)",
            f"HITL Counterfactuals: {cf.get('evaluated_count', 0)} evaluated "
            f"(avoided={cf.get('avoided_losses', 0)}, skipped={cf.get('skipped_winners', 0)})",
        ]
    )
    return _deliver(msg)


def handle_telegram_callback(
    *,
    chat_id: str | int,
    callback_data: str,
    allowed_chat_id: str | None = None,
    db_dsn: str | None = None,
) -> tuple[bool, str]:
    """Authenticate Telegram inline callback strictly against TELEGRAM_CHAT_ID."""
    expected = (
        allowed_chat_id
        if allowed_chat_id is not None
        else os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    )
    if not expected:
        return False, "TELEGRAM_CHAT_ID is not configured."
    if str(chat_id).strip() != str(expected).strip():
        return False, f"Unauthorized Telegram chat_id={chat_id!r}."

    parts = callback_data.strip().split(":")
    if len(parts) != 2 or parts[0] not in ("approve", "reject"):
        return False, f"Invalid callback_data={callback_data!r}."

    try:
        proposal_id = int(parts[1])
    except ValueError:
        return False, f"Invalid proposal_id in callback_data={callback_data!r}."

    from extensions.approval_cli import approve_proposal, reject_proposal

    if parts[0] == "approve":
        ok, _pos_id, msg = approve_proposal(
            proposal_id, note="Approved via Telegram", db_dsn=db_dsn
        )
        return ok, msg
    return reject_proposal(proposal_id, note="Rejected via Telegram", db_dsn=db_dsn)


def listen_telegram_approvals() -> int:
    """No-op cleanly if Telegram env vars are unset; otherwise poll inline callbacks."""
    load_dotenv(REPO_ROOT / ".env", override=False)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Telegram env vars unset; approval listener exiting cleanly (no-op).")
        return 0
    print(f"Listening for authenticated Telegram callbacks for chat_id={chat_id}…")
    offset = 0
    while True:
        resp = requests.get(
            f"https://api.telegram.org/bot{token}/getUpdates",
            params={"offset": offset, "timeout": 30},
            timeout=35,
        )
        resp.raise_for_status()
        for upd in resp.json().get("result", []):
            offset = int(upd["update_id"]) + 1
            cb = upd.get("callback_query")
            if not cb:
                continue
            cb_chat = cb.get("message", {}).get("chat", {}).get("id", "")
            cb_data = cb.get("data", "")
            _ok, msg = handle_telegram_callback(
                chat_id=cb_chat,
                callback_data=cb_data,
                allowed_chat_id=chat_id,
            )
            requests.post(
                f"https://api.telegram.org/bot{token}/answerCallbackQuery",
                json={"callback_query_id": cb["id"], "text": msg[:180]},
                timeout=10,
            )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Skopaq extensions notifier CLI.")
    parser.add_argument(
        "--listen-approvals",
        action="store_true",
        help="Listen for authenticated Telegram inline Approve/Reject callbacks.",
    )
    args = parser.parse_args()
    if args.listen_approvals:
        raise SystemExit(listen_telegram_approvals())
