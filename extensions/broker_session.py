"""Daily OAuth / 2FA broker session validator (SEBI 2026 daily expiry rule)."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extensions.notifier import send_error_alert  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_TOKEN_PATH = Path.home() / ".skopaq" / "token.json"


@dataclass(frozen=True)
class SessionStatus:
    valid: bool
    reason: str
    issued_at_ist: Optional[str] = None
    expires_at_utc: Optional[str] = None


def _parse_iso(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class BrokerSessionManager:
    """Validates that a broker OAuth token exists, was issued today (IST), and is unexpired."""

    def __init__(self, token_path: Optional[Path] = None) -> None:
        self._token_path = token_path or DEFAULT_TOKEN_PATH

    def validate_session(self, *, now_utc: Optional[datetime] = None) -> SessionStatus:
        now = now_utc or datetime.now(timezone.utc)
        now_ist = now.astimezone(IST)

        if not self._token_path.exists():
            return SessionStatus(
                valid=False,
                reason=f"Token file missing: {self._token_path} (manual OAuth + 2FA required).",
            )

        try:
            data = json.loads(self._token_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return SessionStatus(valid=False, reason=f"Corrupt token JSON: {exc}")

        token = str(data.get("access_token") or data.get("token") or "").strip()
        if not token:
            return SessionStatus(valid=False, reason="Token JSON missing access_token/token field.")

        issued_dt = _parse_iso(data.get("issued_at") or data.get("created_at"))
        expires_dt = _parse_iso(data.get("expires_at"))

        if issued_dt is None:
            return SessionStatus(valid=False, reason="Token missing issued_at/created_at.")

        issued_ist = issued_dt.astimezone(IST)
        if issued_ist.date() != now_ist.date():
            return SessionStatus(
                valid=False,
                reason=(
                    f"Stale token issued on {issued_ist.date().isoformat()} IST "
                    f"(today is {now_ist.date().isoformat()} IST). Manual OAuth + 2FA required."
                ),
                issued_at_ist=issued_ist.isoformat(),
                expires_at_utc=expires_dt.isoformat() if expires_dt else None,
            )

        if expires_dt is not None and expires_dt <= now:
            return SessionStatus(
                valid=False,
                reason=f"Token expired at {expires_dt.isoformat()}. Manual OAuth + 2FA required.",
                issued_at_ist=issued_ist.isoformat(),
                expires_at_utc=expires_dt.isoformat(),
            )

        return SessionStatus(
            valid=True,
            reason="Broker session valid for today (IST).",
            issued_at_ist=issued_ist.isoformat(),
            expires_at_utc=expires_dt.isoformat() if expires_dt else None,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily broker OAuth/2FA session validator.")
    parser.add_argument("--check", action="store_true", help="Check session and alert if invalid.")
    parser.add_argument("--token-path", type=Path, default=DEFAULT_TOKEN_PATH)
    args = parser.parse_args()

    mgr = BrokerSessionManager(token_path=args.token_path)
    status = mgr.validate_session()
    if status.valid:
        print(f"[OK] {status.reason}")
        return 0

    print(f"[FAIL] {status.reason}")
    if args.check:
        send_error_alert("broker_session", status.reason)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
