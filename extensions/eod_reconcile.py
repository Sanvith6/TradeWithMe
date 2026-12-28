"""Post-close EOD reconciliation for OPEN paper positions (4:00 PM IST).

Fetches EOD OHLCV via yfinance (SkopaqTrader's existing market-data provider;
never scrapes NSE HTML), evaluates stop-loss / target / time-stop triggers
in priority order, closes triggered positions with Decimal NSE fee math,
updates cash_balance, and re-checks the daily drawdown kill-switch.
"""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import psycopg

from extensions.nse_calendar import count_trading_days
from extensions.paper_ledger import PaperLedger
from extensions.risk_cage import (
    DAILY_DRAWDOWN_KILL_PCT,
    DEFAULT_DB_DSN,
    DEFAULT_SLIPPAGE_BPS,
    IST,
)

DEFAULT_MAX_HOLDING_TRADING_DAYS = 15
TWO_DP = Decimal("0.01")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class EODCandle:
    symbol: str
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


@dataclass(frozen=True)
class ReconcileAction:
    position_id: int
    symbol: str
    side: str
    exit_reason: str
    exit_price: Decimal
    net_pnl: Decimal


def fetch_latest_eod_candle(symbol: str) -> EODCandle:
    """Fetch latest daily OHLCV bar: prefer read-only kite-cli, fall back to yfinance."""
    try:
        from extensions.kite_reader import KiteReadOnlyClient

        kite = KiteReadOnlyClient()
        if kite.is_session_active():
            end_dt = datetime.now(IST).date()
            start_dt = end_dt - timedelta(days=10)
            candles = kite.get_daily_candles(symbol, start_dt, end_dt)
            if candles:
                last_c = candles[-1]
                return EODCandle(
                    symbol=symbol.upper(),
                    trade_date=last_c["date"],
                    open=last_c["open"],
                    high=last_c["high"],
                    low=last_c["low"],
                    close=last_c["close"],
                    volume=int(last_c["volume"]),
                )
    except Exception:
        pass

    import yfinance as yf

    ticker = symbol if symbol.upper().endswith(".NS") else f"{symbol.upper()}.NS"
    hist = yf.Ticker(ticker).history(period="5d", interval="1d", auto_adjust=False)
    if hist is None or hist.empty:
        raise RuntimeError(f"No EOD OHLCV data returned by yfinance for {ticker}")

    last = hist.iloc[-1]
    idx = hist.index[-1]
    trade_dt = idx.date() if hasattr(idx, "date") else datetime.now(IST).date()
    return EODCandle(
        symbol=symbol.upper(),
        trade_date=trade_dt,
        open=_q2(Decimal(str(last["Open"]))),
        high=_q2(Decimal(str(last["High"]))),
        low=_q2(Decimal(str(last["Low"]))),
        close=_q2(Decimal(str(last["Close"]))),
        volume=int(last["Volume"]),
    )


def evaluate_exit_trigger(
    *,
    side: str,
    stop_loss: Decimal,
    target_price: Decimal,
    opened_at: datetime,
    candle: EODCandle,
    max_trading_days: int = DEFAULT_MAX_HOLDING_TRADING_DAYS,
) -> Optional[tuple[str, Decimal]]:
    """Evaluate exit triggers in priority order: stop-loss -> target -> time-stop."""
    norm_side = side.strip().upper()

    if norm_side == "LONG":
        if candle.low <= stop_loss:
            return ("STOP_LOSS", _q2(min(candle.open, stop_loss)))
        if candle.high >= target_price:
            return ("TARGET_HIT", _q2(target_price))
    elif norm_side == "SHORT":
        if candle.high >= stop_loss:
            return ("STOP_LOSS", _q2(max(candle.open, stop_loss)))
        if candle.low <= target_price:
            return ("TARGET_HIT", _q2(target_price))
    else:
        raise ValueError(f"Unsupported position side: {side!r}")

    open_date = opened_at.astimezone(ZoneInfo("Asia/Kolkata")).date()
    if count_trading_days(open_date, candle.trade_date) >= max_trading_days:
        return ("TIME_STOP", _q2(candle.close))

    return None


def recheck_kill_switch(db_dsn: str, latest_closes: dict[str, Decimal]) -> bool:
    """Recompute mark-to-market equity and latch kill-switch if drawdown >= 2%."""
    with psycopg.connect(db_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cash_balance, daily_peak_equity, kill_switch_active
                FROM paper_portfolio_state
                WHERE id = 1
                FOR UPDATE
                """
            )
            state_row = cur.fetchone()
            if state_row is None:
                return False
            cash_balance, peak_equity, already_active = state_row

            cur.execute(
                "SELECT symbol, qty, entry_price FROM paper_positions WHERE status = 'OPEN'"
            )
            open_rows = cur.fetchall()
            open_value = Decimal("0.00")
            for sym, qty, entry_price in open_rows:
                mark = latest_closes.get(sym.upper(), entry_price)
                open_value += _q2(mark * Decimal(int(qty)))

            equity = _q2(cash_balance + open_value)
            if already_active:
                return True

            if peak_equity > Decimal("0"):
                drawdown_pct = (peak_equity - equity) / peak_equity
                if drawdown_pct >= DAILY_DRAWDOWN_KILL_PCT:
                    now_ist = datetime.now(IST)
                    reason = (
                        f"EOD drawdown {(drawdown_pct * Decimal('100')):.2f}% "
                        f"breached limit {(DAILY_DRAWDOWN_KILL_PCT * Decimal('100')):.2f}% "
                        f"(equity={equity}, peak={peak_equity})"
                    )
                    cur.execute(
                        """
                        UPDATE paper_portfolio_state
                        SET kill_switch_active = TRUE,
                            kill_switch_reason = %s,
                            kill_switch_at = %s
                        WHERE id = 1
                        """,
                        (reason, now_ist),
                    )
                    conn.commit()
                    return True
                if equity > peak_equity:
                    cur.execute(
                        "UPDATE paper_portfolio_state SET daily_peak_equity = %s WHERE id = 1",
                        (equity,),
                    )
            conn.commit()
            return False


def reconcile_open_positions(
    *,
    db_dsn: Optional[str] = None,
    candle_fetcher: Optional[Callable[[str], EODCandle]] = None,
    max_trading_days: int = DEFAULT_MAX_HOLDING_TRADING_DAYS,
    slippage_bps: Decimal = DEFAULT_SLIPPAGE_BPS,
) -> tuple[list[ReconcileAction], bool]:
    """Reconcile all OPEN paper positions against latest EOD OHLCV candles."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    fetcher = candle_fetcher or fetch_latest_eod_candle
    ledger = PaperLedger(db_dsn=dsn)

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, symbol, side, stop_loss, target_price, opened_at
                FROM paper_positions
                WHERE status = 'OPEN'
                ORDER BY id ASC
                """
            )
            open_positions = cur.fetchall()

    actions: list[ReconcileAction] = []
    latest_closes: dict[str, Decimal] = {}

    for pos_id, symbol, side, stop_loss, target_price, opened_at in open_positions:
        sym = str(symbol).upper()
        if opened_at.tzinfo is None:
            opened_at = opened_at.replace(tzinfo=timezone.utc)
        candle = fetcher(sym)
        latest_closes[sym] = candle.close

        trigger = evaluate_exit_trigger(
            side=side,
            stop_loss=stop_loss,
            target_price=target_price,
            opened_at=opened_at,
            candle=candle,
            max_trading_days=max_trading_days,
        )
        if trigger is None:
            continue

        exit_reason, exit_price = trigger
        net_pnl = ledger.close_position(
            position_id=int(pos_id),
            exit_price=exit_price,
            exit_reason=exit_reason,
            slippage_bps=slippage_bps,
        )
        actions.append(
            ReconcileAction(
                position_id=int(pos_id),
                symbol=sym,
                side=side,
                exit_reason=exit_reason,
                exit_price=exit_price,
                net_pnl=net_pnl,
            )
        )

    kill_switch_active = recheck_kill_switch(dsn, latest_closes)
    return actions, kill_switch_active


def main() -> int:
    parser = argparse.ArgumentParser(description="EOD reconciliation for OPEN paper positions.")
    parser.add_argument(
        "--max-trading-days",
        type=int,
        default=DEFAULT_MAX_HOLDING_TRADING_DAYS,
        help="Time-stop threshold in trading days (default: 15)",
    )
    args = parser.parse_args()

    actions, ks_active = reconcile_open_positions(max_trading_days=args.max_trading_days)
    print(f"Closed {len(actions)} position(s). Kill switch active: {ks_active}")
    for act in actions:
        print(
            f"  id={act.position_id} | {act.symbol} ({act.side}) | "
            f"{act.exit_reason} @ {act.exit_price} | net_pnl={act.net_pnl}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
