"""Tests for strictly read-only KiteReadOnlyClient guardrails and Decimal parsing."""

from __future__ import annotations

import json
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from extensions.kite_reader import KiteReadOnlyClient


@pytest.mark.parametrize(
    "bad_args",
    [
        ["orders", "place"],
        ["market", "ltp", "NSE:RELIANCE", "--confirm"],
        ["auth", "login"],
        ["gtt", "create"],
        ["alerts", "delete"],
        ["request", "/orders"],
    ],
)
def test_forbidden_write_commands_raise_permission_error(bad_args: list[str]) -> None:
    client = KiteReadOnlyClient(kite_bin="/usr/bin/false")
    with pytest.raises(PermissionError):
        client._run_json(bad_args)


def test_mocked_doctor_ltp_and_candles_decimal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_path = tmp_path / "tokens.json"

    def _fake_run(cmd, **_kwargs):
        args = cmd[2:]  # strip binary & --json
        if args == ["doctor"]:
            out = {"authenticated": True}
        elif args[:2] == ["market", "ltp"]:
            out = {"data": {"NSE:RELIANCE": {"last_price": 1312.45}}}
        elif args[:2] == ["market", "resolve"]:
            out = {"data": {"instrument_token": 738561}}
        elif args[:2] == ["historical", "candles"]:
            out = {
                "candles": [
                    ["2026-12-28T00:00:00+05:30", 1300.1, 1320.5, 1295.0, 1312.45, 1500000]
                ]
            }
        else:
            raise AssertionError(f"Unexpected cmd: {cmd}")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    client = KiteReadOnlyClient(kite_bin="/usr/bin/kite", token_cache_path=cache_path)

    assert client.is_session_active() is True
    assert client.get_ltp(["RELIANCE"]) == {"RELIANCE": Decimal("1312.45")}
    candles = client.get_daily_candles("RELIANCE", date(2026, 12, 1), date(2026, 12, 28))
    assert len(candles) == 1
    assert candles[0]["close"] == Decimal("1312.45")
    assert isinstance(candles[0]["close"], Decimal)
    assert cache_path.exists()


def test_graceful_fallback_when_unavailable() -> None:
    client = KiteReadOnlyClient(kite_bin="")
    assert client.is_installed() is False
    assert client.is_session_active() is False
    assert client.get_india_vix() is None
