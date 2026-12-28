"""Job heartbeat ledger helpers and CLI for job_heartbeats table."""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from typing import Any, Optional

import psycopg
from psycopg.types.json import Jsonb

from extensions.risk_cage import DEFAULT_DB_DSN


def record_heartbeat_start(
    job_name: str,
    *,
    db_dsn: Optional[str] = None,
    details: Optional[dict[str, Any]] = None,
) -> datetime:
    """Record job start time in job_heartbeats and return start UTC timestamp."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    now_utc = datetime.now(timezone.utc)
    try:
        with psycopg.connect(dsn, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO job_heartbeats (
                        job_name, last_started_at, last_status, details
                    )
                    VALUES (%s, %s, 'OK', %s)
                    ON CONFLICT (job_name) DO UPDATE SET
                        last_started_at = EXCLUDED.last_started_at,
                        details = EXCLUDED.details
                    """,
                    (job_name, now_utc, Jsonb(details or {})),
                )
            conn.commit()
    except Exception:
        pass
    return now_utc


def record_heartbeat_finish(
    job_name: str,
    status: str,
    *,
    started_at: Optional[datetime] = None,
    db_dsn: Optional[str] = None,
    details: Optional[dict[str, Any]] = None,
) -> None:
    """Record job completion status ('OK', 'FAILED', 'SKIPPED_HOLIDAY')."""
    if status not in ("OK", "FAILED", "SKIPPED_HOLIDAY"):
        raise ValueError(f"Invalid heartbeat status: {status!r}")
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    now_utc = datetime.now(timezone.utc)
    duration_ms = (
        max(0, int((now_utc - started_at).total_seconds() * 1000))
        if started_at is not None
        else None
    )
    succeeded_at = now_utc if status == "OK" else None
    try:
        with psycopg.connect(dsn, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO job_heartbeats (
                        job_name, last_started_at, last_succeeded_at,
                        last_status, duration_ms, details
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (job_name) DO UPDATE SET
                        last_succeeded_at = COALESCE(
                            EXCLUDED.last_succeeded_at,
                            job_heartbeats.last_succeeded_at
                        ),
                        last_status = EXCLUDED.last_status,
                        duration_ms = COALESCE(EXCLUDED.duration_ms, job_heartbeats.duration_ms),
                        details = EXCLUDED.details
                    """,
                    (
                        job_name,
                        started_at or now_utc,
                        succeeded_at,
                        status,
                        duration_ms,
                        Jsonb(details or {}),
                    ),
                )
            conn.commit()
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Record a job heartbeat row.")
    parser.add_argument("--job", required=True)
    parser.add_argument("--status", required=True, choices=("OK", "FAILED", "SKIPPED_HOLIDAY"))
    parser.add_argument("--duration-ms", type=int, default=None)
    parser.add_argument("--details", type=str, default="{}")
    args = parser.parse_args()

    payload = json.loads(args.details)
    record_heartbeat_finish(args.job, args.status, details=payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
