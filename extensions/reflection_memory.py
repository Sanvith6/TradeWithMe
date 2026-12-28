"""Post-trade reflection generator storing structured lessons in trade_reflections."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Optional

import psycopg

from extensions.risk_cage import DEFAULT_DB_DSN

REQUIRED_REFLECTION_KEYS = ("what_worked", "what_failed", "lesson_rule", "regime_tag")
MAX_LESSON_WORDS = 30


@dataclass(frozen=True)
class ReflectionRecord:
    position_id: int
    symbol: str
    outcome: str
    net_pnl: Decimal
    holding_days: int
    what_worked: str
    what_failed: str
    lesson_rule: str
    regime_tag: Optional[str]


def classify_outcome(net_pnl: Decimal) -> str:
    if net_pnl > Decimal("0"):
        return "WIN"
    if net_pnl < Decimal("0"):
        return "LOSS"
    return "SCRATCH"


def truncate_words(text: str, max_words: int = MAX_LESSON_WORDS) -> str:
    words = text.strip().split()
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words])


def build_reflection_prompt(
    *,
    symbol: str,
    side: str,
    exit_reason: str,
    net_pnl: Decimal,
    holding_days: int,
    thesis_snapshot: dict[str, Any],
) -> str:
    """Build a concise structured JSON reflection prompt."""
    thesis_json = json.dumps(thesis_snapshot, ensure_ascii=False, default=str)[:4000]
    return (
        "You are a quantitative trading post-mortem reviewer. Compare the original trade thesis "
        "against the realized outcome and respond ONLY with a valid JSON object containing keys: "
        '"what_worked" (string), "what_failed" (string), '
        '"lesson_rule" (one actionable rule under 30 words), "regime_tag" (short string).\n\n'
        f"Symbol: {symbol}\n"
        f"Side: {side}\n"
        f"Exit Reason: {exit_reason}\n"
        f"Net PnL (INR): {net_pnl}\n"
        f"Holding Days: {holding_days}\n"
        f"Original Thesis Snapshot: {thesis_json}\n"
    )


def default_llm_reflect(prompt: str) -> dict[str, Any]:
    """Call a configured LLM provider to produce structured reflection JSON."""
    if os.environ.get("GOOGLE_API_KEY") or os.environ.get("SKOPAQ_GOOGLE_API_KEY"):
        from langchain_google_genai import ChatGoogleGenerativeAI

        llm = ChatGoogleGenerativeAI(model="gemini-2.5-flash", temperature=0)
    elif os.environ.get("OPENAI_API_KEY"):
        from langchain_openai import ChatOpenAI

        llm = ChatOpenAI(model="gpt-4o-mini", temperature=0)
    elif os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("SKOPAQ_ANTHROPIC_API_KEY"):
        from langchain_anthropic import ChatAnthropic

        llm = ChatAnthropic(model="claude-3-5-haiku-latest", temperature=0)
    else:
        raise RuntimeError(
            "No LLM API key configured for reflection generation. "
            "Set GOOGLE_API_KEY, OPENAI_API_KEY, or ANTHROPIC_API_KEY."
        )

    response = llm.invoke(prompt)
    raw = str(getattr(response, "content", response)).strip()
    if raw.startswith("```"):
        raw = raw.strip("`").removeprefix("json").strip()
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object from reflection LLM, got {type(parsed).__name__}")
    return parsed


def generate_missing_reflections(
    *,
    db_dsn: Optional[str] = None,
    reflect_fn: Optional[Callable[[str], dict[str, Any]]] = None,
) -> list[ReflectionRecord]:
    """Generate and persist reflections for CLOSED positions missing trade_reflections."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    caller = reflect_fn or default_llm_reflect

    query = """
        SELECT
            p.id,
            p.symbol,
            p.side,
            p.exit_reason,
            p.net_pnl,
            p.opened_at,
            p.closed_at,
            p.thesis_snapshot
        FROM paper_positions p
        LEFT JOIN trade_reflections r ON r.position_id = p.id
        WHERE p.status = 'CLOSED'
          AND r.id IS NULL
        ORDER BY p.closed_at ASC NULLS LAST, p.id ASC
    """

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(query)
            pending = cur.fetchall()

    created: list[ReflectionRecord] = []
    for pos_id, symbol, side, exit_reason, net_pnl, opened_at, closed_at, thesis in pending:
        pnl_dec = net_pnl if isinstance(net_pnl, Decimal) else Decimal(str(net_pnl or "0"))
        if opened_at.tzinfo is None:
            opened_at = opened_at.replace(tzinfo=timezone.utc)
        end_ts = closed_at or datetime.now(timezone.utc)
        if end_ts.tzinfo is None:
            end_ts = end_ts.replace(tzinfo=timezone.utc)
        holding_days = max(0, (end_ts.date() - opened_at.date()).days)

        prompt = build_reflection_prompt(
            symbol=str(symbol).upper(),
            side=str(side).upper(),
            exit_reason=str(exit_reason or "UNKNOWN"),
            net_pnl=pnl_dec,
            holding_days=holding_days,
            thesis_snapshot=thesis if isinstance(thesis, dict) else {},
        )
        data = caller(prompt)
        for key in REQUIRED_REFLECTION_KEYS:
            if key not in data:
                raise ValueError(f"Reflection output missing required key {key!r}")

        record = ReflectionRecord(
            position_id=int(pos_id),
            symbol=str(symbol).upper(),
            outcome=classify_outcome(pnl_dec),
            net_pnl=pnl_dec,
            holding_days=holding_days,
            what_worked=str(data["what_worked"]).strip(),
            what_failed=str(data["what_failed"]).strip(),
            lesson_rule=truncate_words(str(data["lesson_rule"]), MAX_LESSON_WORDS),
            regime_tag=str(data["regime_tag"]).strip() if data.get("regime_tag") else None,
        )

        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO trade_reflections (
                        position_id, symbol, outcome, net_pnl, holding_days,
                        what_worked, what_failed, lesson_rule, regime_tag
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (position_id) DO NOTHING
                    """,
                    (
                        record.position_id,
                        record.symbol,
                        record.outcome,
                        record.net_pnl,
                        record.holding_days,
                        record.what_worked,
                        record.what_failed,
                        record.lesson_rule,
                        record.regime_tag,
                    ),
                )
            conn.commit()
        created.append(record)

    return created


def main() -> int:
    records = generate_missing_reflections()
    print(f"Generated {len(records)} trade reflection(s).")
    for rec in records:
        print(
            f"  position_id={rec.position_id} | {rec.symbol} | "
            f"{rec.outcome} | pnl={rec.net_pnl} | rule={rec.lesson_rule}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
