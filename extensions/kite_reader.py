"""Strictly read-only wrapper around Zerodha `kite-cli` (Decimal prices only).

Hard allowlist of read-only subcommands + hard deny-list raising PermissionError
on any write, auth, order, GTT, alert, request, or `--confirm` token.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
TOKEN_CACHE_PATH = REPO_ROOT / "data" / "kite_instrument_tokens.json"
TWO_DP = Decimal("0.01")

FORBIDDEN_TOKENS: frozenset[str] = frozenset(
    {
        "--confirm",
        "orders",
        "gtt",
        "alerts",
        "request",
        "auth",
        "place",
        "modify",
        "cancel",
        "delete",
        "convert",
    }
)

ALLOWED_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("doctor",),
    ("market", "resolve"),
    ("market", "ltp"),
    ("market", "ohlc"),
    ("market", "quote"),
    ("historical", "candles"),
    ("portfolio", "holdings"),
    ("portfolio", "positions"),
)


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _to_dec(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
        return _q2(dec) if dec.is_finite() else None
    except Exception:
        return None


def _validate_command(args: list[str]) -> None:
    """Enforce hard deny-list and read-only allowlist before subprocess execution."""
    for tok in args:
        low = tok.strip().lower()
        if low in FORBIDDEN_TOKENS or low.startswith("--confirm"):
            raise PermissionError(
                f"Forbidden kite-cli token {tok!r}: KiteReadOnlyClient is strictly read-only."
            )
    if not args:
        raise PermissionError("Empty kite-cli command is forbidden.")
    matched = any(
        tuple(args[: len(prefix)]) == prefix for prefix in ALLOWED_PREFIXES
    )
    if not matched:
        raise PermissionError(
            f"Disallowed kite-cli subcommand {args!r}: not in read-only allowlist."
        )


class KiteReadOnlyClient:
    """Safe, read-only subprocess wrapper around `kite --json ...`."""

    def __init__(
        self,
        *,
        kite_bin: Optional[str] = None,
        timeout_seconds: int = 10,
        token_cache_path: Optional[Path] = None,
    ) -> None:
        self._kite_bin = kite_bin if kite_bin is not None else shutil.which("kite")
        self._timeout = timeout_seconds
        self._token_cache_path = token_cache_path or TOKEN_CACHE_PATH

    def is_installed(self) -> bool:
        return bool(self._kite_bin)

    def _run_json(self, args: list[str]) -> Any:
        _validate_command(args)
        if not self._kite_bin:
            raise FileNotFoundError("kite-cli is not installed on PATH.")
        cmd = [self._kite_bin, "--json", *args]
        proc = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            timeout=self._timeout,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"kite-cli exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()}"
            )
        return json.loads(proc.stdout)

    def is_session_active(self) -> bool:
        if not self.is_installed():
            return False
        try:
            data = self._run_json(["doctor"])
            if isinstance(data, dict):
                if "authenticated" in data:
                    return bool(data["authenticated"])
                if "session_active" in data:
                    return bool(data["session_active"])
                if "ok" in data:
                    return bool(data["ok"])
                status = str(data.get("status", "")).lower()
                return status in ("ok", "healthy", "authenticated", "active")
            return False
        except Exception:
            return False

    def get_ltp(self, symbols: list[str]) -> dict[str, Decimal]:
        keys = [s if ":" in s else f"NSE:{s.strip().upper()}" for s in symbols if s.strip()]
        if not keys:
            return {}
        data = self._run_json(["market", "ltp", *keys])
        out: dict[str, Decimal] = {}
        payload = data.get("data", data) if isinstance(data, dict) else {}
        if isinstance(payload, dict):
            for key, item in payload.items():
                raw_val = item.get("last_price") if isinstance(item, dict) else item
                dec = _to_dec(raw_val)
                if dec is not None:
                    norm_key = key.split(":", 1)[-1].upper()
                    out[norm_key] = dec
        return out

    def get_india_vix(self) -> Optional[Decimal]:
        try:
            data = self._run_json(["market", "ltp", "NSE:INDIA VIX"])
            payload = data.get("data", data) if isinstance(data, dict) else {}
            if isinstance(payload, dict):
                item = payload.get("NSE:INDIA VIX") or next(iter(payload.values()), None)
                raw = item.get("last_price") if isinstance(item, dict) else item
                return _to_dec(raw)
        except Exception:
            return None
        return None

    def _load_token_cache(self) -> dict[str, int]:
        if not self._token_cache_path.exists():
            return {}
        try:
            raw = json.loads(self._token_cache_path.read_text(encoding="utf-8"))
            return {str(k).upper(): int(v) for k, v in raw.items()}
        except Exception:
            return {}

    def _save_token_cache(self, cache: dict[str, int]) -> None:
        self._token_cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._token_cache_path.write_text(json.dumps(cache, indent=2), encoding="utf-8")

    def resolve_instrument_token(self, symbol: str) -> Optional[int]:
        sym = symbol.strip().upper()
        cache = self._load_token_cache()
        if sym in cache:
            return cache[sym]
        data = self._run_json(["market", "resolve", f"NSE:{sym}"])
        token: Optional[int] = None
        if isinstance(data, dict):
            payload = data.get("data", data)
            if isinstance(payload, dict):
                raw_tok = payload.get("instrument_token")
                if raw_tok is None and payload:
                    first = next(iter(payload.values()))
                    if isinstance(first, dict):
                        raw_tok = first.get("instrument_token")
                if raw_tok is not None:
                    token = int(raw_tok)
        if token is not None:
            cache[sym] = token
            self._save_token_cache(cache)
        return token

    def get_daily_candles(
        self,
        symbol: str,
        start_date: date,
        end_date: date,
    ) -> list[dict[str, Any]]:
        token = self.resolve_instrument_token(symbol)
        if token is None:
            return []
        data = self._run_json(
            [
                "historical",
                "candles",
                "--instrument-token",
                str(token),
                "--interval",
                "day",
                "--from",
                start_date.isoformat(),
                "--to",
                end_date.isoformat(),
            ]
        )
        raw_candles = data.get("candles", data.get("data", [])) if isinstance(data, dict) else data
        if isinstance(raw_candles, dict):
            raw_candles = raw_candles.get("candles", [])
        out: list[dict[str, Any]] = []
        for row in raw_candles or []:
            if isinstance(row, dict):
                ts_raw = str(row.get("date") or row.get("timestamp") or "")
                dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")).date()
                o = _to_dec(row.get("open"))
                h = _to_dec(row.get("high"))
                lo = _to_dec(row.get("low"))
                c = _to_dec(row.get("close"))
                vol = int(row.get("volume", 0))
            elif isinstance(row, (list, tuple)) and len(row) >= 6:
                dt = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00")).date()
                o, h, lo, c = _to_dec(row[1]), _to_dec(row[2]), _to_dec(row[3]), _to_dec(row[4])
                vol = int(row[5])
            else:
                continue
            if None in (o, h, lo, c):
                continue
            out.append(
                {
                    "date": dt,
                    "open": o,
                    "high": h,
                    "low": lo,
                    "close": c,
                    "volume": vol,
                }
            )
        return out

    def get_portfolio_snapshot(self) -> dict[str, Any]:
        holdings = self._run_json(["portfolio", "holdings"])
        positions = self._run_json(["portfolio", "positions"])
        return {"holdings": holdings, "positions": positions}
