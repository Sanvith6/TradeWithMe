"""Regression tests for the 5 Adversarial Benchmark Audit fixes."""

from __future__ import annotations

import os
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional

import psycopg
import pytest

from extensions.backtest_wfa import (
    Bar,
    Signal,
    StrategyParams,
    adjust_ohlc_row,
    compute_bootstrap_pvalue,
    compute_information_ratio,
    simulate_window,
)
from extensions.data_mcp_server import get_verified_financials
from extensions.eod_reconcile import EODCandle, evaluate_exit_trigger
from extensions.risk_cage import DEFAULT_DB_DSN


class _OneShotStrat:
    def __init__(self) -> None:
        self.fired = False

    def generate_signal(
        self, symbol: str, history: list[Bar], params: StrategyParams
    ) -> Optional[Signal]:
        if self.fired or not history:
            return None
        self.fired = True
        return Signal(
            symbol=symbol,
            side="LONG",
            stop_loss=Decimal("950.00"),
            target_price=Decimal("1100.00"),
        )


def test_overnight_gap_down_fills_at_open_not_stop() -> None:
    d1, d2, d3 = date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3)
    # Day 1 close emits signal -> Day 2 enters at open 1000.00 (SL=950.00)
    # Day 3 gaps open overnight at 900.00 (below stop_loss=950.00) -> MUST fill at 900.00!
    bars = {
        "RELIANCE": {
            d1: Bar(
                d1, Decimal("995.00"), Decimal("1005.00"),
                Decimal("990.00"), Decimal("1000.00"), 1000000,
            ),
            d2: Bar(
                d2, Decimal("1000.00"), Decimal("1015.00"),
                Decimal("990.00"), Decimal("1010.00"), 1000000,
            ),
            d3: Bar(
                d3, Decimal("900.00"), Decimal("910.00"),
                Decimal("890.00"), Decimal("905.00"), 1000000,
            ),
        }
    }
    params = StrategyParams(ema_fast=10, ema_slow=30, atr_stop_mult=Decimal("2.0"))
    res = simulate_window(
        symbols=["RELIANCE"],
        bars_by_symbol=bars,
        vix_by_date={d1: Decimal("12.00"), d2: Decimal("12.00"), d3: Decimal("12.00")},
        dates=[d1, d2, d3],
        params=params,
        strategy=_OneShotStrat(),
    )
    assert len(res["trades"]) == 1
    assert res["trades"][0].exit_reason == "STOP_LOSS"
    assert res["trades"][0].exit_price == Decimal("900.00")  # Filled at gap open, NOT 950!

    # Same invariant in eod_reconcile.evaluate_exit_trigger
    gap_candle = EODCandle(
        symbol="RELIANCE",
        trade_date=d2,
        open=Decimal("900.00"),
        high=Decimal("910.00"),
        low=Decimal("890.00"),
        close=Decimal("905.00"),
        volume=1000000,
    )
    trig = evaluate_exit_trigger(
        side="LONG",
        stop_loss=Decimal("950.00"),
        target_price=Decimal("1100.00"),
        opened_at=datetime(2025, 1, 1, 4, 0, tzinfo=timezone.utc),
        candle=gap_candle,
    )
    assert trig == ("STOP_LOSS", Decimal("900.00"))


def test_zero_same_day_vix_lookahead() -> None:
    d1, d2, d3 = date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3)
    bars = {
        "RELIANCE": {
            d1: Bar(
                d1, Decimal("995.00"), Decimal("1005.00"),
                Decimal("990.00"), Decimal("1000.00"), 1000000,
            ),
            d2: Bar(
                d2, Decimal("1000.00"), Decimal("1110.00"),
                Decimal("995.00"), Decimal("1100.00"), 1000000,
            ),
            d3: Bar(
                d3, Decimal("1100.00"), Decimal("1105.00"),
                Decimal("1095.00"), Decimal("1100.00"), 1000000,
            ),
        }
    }
    params = StrategyParams(ema_fast=10, ema_slow=30, atr_stop_mult=Decimal("2.0"))
    res_calm = simulate_window(
        symbols=["RELIANCE"],
        bars_by_symbol=bars,
        vix_by_date={d1: Decimal("12.00"), d2: Decimal("12.00"), d3: Decimal("12.00")},
        dates=[d1, d2, d3],
        params=params,
        strategy=_OneShotStrat(),
    )
    # Spike day 2 VIX to 40.00 (STRESS) -> must NOT alter day 2 open execution!
    res_mut = simulate_window(
        symbols=["RELIANCE"],
        bars_by_symbol=bars,
        vix_by_date={d1: Decimal("12.00"), d2: Decimal("40.00"), d3: Decimal("40.00")},
        dates=[d1, d2, d3],
        params=params,
        strategy=_OneShotStrat(),
    )
    assert res_calm["trades"][0].qty == res_mut["trades"][0].qty
    assert res_calm["trades"][0].net_pnl == res_mut["trades"][0].net_pnl


def test_total_return_ohlc_adjustment() -> None:
    o, h, lo, c = adjust_ohlc_row(
        Decimal("1000.00"),
        Decimal("1020.00"),
        Decimal("980.00"),
        Decimal("1000.00"),
        Decimal("950.00"),
    )
    assert (o, h, lo, c) == (
        Decimal("950.00"),
        Decimal("969.00"),
        Decimal("931.00"),
        Decimal("950.00"),
    )


def test_filing_available_at_persisted_and_exposed(monkeypatch: pytest.MonkeyPatch) -> None:
    dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    monkeypatch.setenv("DB_DSN", dsn)
    sym = "TSTBITEMP"
    avail = datetime(2026, 11, 14, 0, 0, tzinfo=timezone.utc)
    try:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO quarterly_financials (
                        symbol, period_end, is_consolidated, revenue, pat,
                        raw_facts, source_file, filing_available_at
                    )
                    VALUES (%s, %s, TRUE, 100000000.00, 10000000.00, '{}'::jsonb, 't.xml', %s)
                    """,
                    (sym, date(2026, 9, 30), avail),
                )
            conn.commit()
        payload = get_verified_financials(sym, quarters=4)
        assert payload["quarters_returned"] == 1
        assert payload["records"][0]["filing_available_at"] is not None
        assert payload["records"][0]["filing_available_at"].startswith("2026-11-14")
    finally:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM quarterly_financials WHERE symbol = %s", (sym,))
            conn.commit()


def test_bootstrap_pvalue_and_information_ratio() -> None:
    # Fewer than 10 trades -> None
    assert compute_bootstrap_pvalue([Decimal("100")] * 9) is None
    # Strong positive edge -> p-value deterministic and very low
    wins = [Decimal("500.00")] * 18 + [Decimal("-50.00")] * 2
    p1 = compute_bootstrap_pvalue(wins, seed=42)
    p2 = compute_bootstrap_pvalue(wins, seed=42)
    assert p1 == p2
    assert p1 is not None and p1 < Decimal("0.05")

    curve = [
        {"date": "2025-01-01", "equity": "500000.00"},
        {"date": "2025-01-02", "equity": "510000.00"},
        {"date": "2025-01-03", "equity": "520000.00"},
        {"date": "2025-01-04", "equity": "515000.00"},
    ]
    bm = {
        date(2025, 1, 1): Decimal("24000.00"),
        date(2025, 1, 2): Decimal("24050.00"),
        date(2025, 1, 3): Decimal("24100.00"),
        date(2025, 1, 4): Decimal("24120.00"),
    }
    ir = compute_information_ratio(curve, bm)
    assert ir is not None
