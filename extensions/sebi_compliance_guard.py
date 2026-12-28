"""SEBI 2026 Pre-Trade Compliance Firewall (strictly paper/shadow locked, Decimal only)."""

from __future__ import annotations

import os
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

DEFAULT_ALGO_TAG = "SKOPAQ_SHADOW_SWING_V1"
DEFAULT_COLLAR_BPS = Decimal("50")  # 0.50% limit collar
MIN_MARKET_PROTECTION_PCT = Decimal("0.5")
MAX_MARKET_PROTECTION_PCT = Decimal("3.0")
MAX_ORDERS_PER_SECOND = 2
MAX_ORDERS_PER_DAY = 15
TWO_DP = Decimal("0.01")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def assert_live_execution_disabled() -> None:
    """Hard-lock: refuse to run if LIVE_EXECUTION_ENABLED is anything other than false."""
    raw = os.environ.get("LIVE_EXECUTION_ENABLED", "false").strip().lower()
    if raw != "false":
        raise RuntimeError(
            f"LIVE_EXECUTION_ENABLED={raw!r} is forbidden in shadow compliance mode. "
            "Execution is strictly locked to SHADOW/PAPER."
        )


def compute_collared_limit_price(
    reference_ltp: Decimal,
    side: str,
    collar_bps: Decimal = DEFAULT_COLLAR_BPS,
) -> Decimal:
    """Compute a collared LIMIT price within collar_bps of reference LTP."""
    norm_side = side.strip().upper()
    offset = collar_bps / Decimal("10000")
    if norm_side in ("BUY", "LONG"):
        return _q2(reference_ltp * (Decimal("1") + offset))
    return _q2(reference_ltp * (Decimal("1") - offset))


@dataclass(frozen=True)
class ComplianceResult:
    passed: bool
    symbol: str
    side: str
    order_type: str
    qty: int
    limit_price: Optional[Decimal]
    market_protection_pct: Optional[Decimal]
    algo_tag: str
    egress_ip: str
    block_reason: Optional[str] = None
    warnings: list[str] = field(default_factory=list)


class SebiComplianceGuard:
    """Deterministic SEBI 2026 pre-trade firewall."""

    def __init__(
        self,
        *,
        max_orders_per_second: int = MAX_ORDERS_PER_SECOND,
        max_orders_per_day: int = MAX_ORDERS_PER_DAY,
        algo_tag: Optional[str] = None,
        whitelisted_ip: Optional[str] = None,
        strict_ip: bool = False,
    ) -> None:
        self._max_ops = max_orders_per_second
        self._max_opd = max_orders_per_day
        self._algo_tag = (
            algo_tag
            if algo_tag is not None
            else os.environ.get("SKOPAQ_ALGO_TAG", DEFAULT_ALGO_TAG)
        ).strip()
        self._whitelisted_ip = (
            whitelisted_ip
            if whitelisted_ip is not None
            else os.environ.get("WHITELISTED_STATIC_IP", "")
        ).strip()
        self._strict_ip = strict_ip
        self._recent_timestamps: deque[float] = deque()
        self._daily_date: date = date.today()
        self._daily_count: int = 0

    def _detect_egress_ip(self, override_ip: Optional[str] = None) -> str:
        if override_ip:
            return override_ip.strip()
        mock_ip = os.environ.get("MOCK_EGRESS_IP", "").strip()
        if mock_ip:
            return mock_ip
        return os.environ.get("LOCAL_EGRESS_IP", "127.0.0.1").strip() or "127.0.0.1"

    def _check_rate_limits(self, now_mono: Optional[float] = None) -> Optional[str]:
        now = now_mono if now_mono is not None else time.monotonic()
        today = date.today()
        if today != self._daily_date:
            self._daily_date = today
            self._daily_count = 0

        # Sliding 1-second window
        while self._recent_timestamps and (now - self._recent_timestamps[0]) >= 1.0:
            self._recent_timestamps.popleft()

        if len(self._recent_timestamps) >= self._max_ops:
            return (
                f"Rate limit exceeded: >{self._max_ops} orders/sec "
                "(SEBI safety margin below 10/sec)."
            )
        if self._daily_count >= self._max_opd:
            return f"Daily order ceiling exceeded: max {self._max_opd} orders/day."

        self._recent_timestamps.append(now)
        self._daily_count += 1
        return None

    def validate(
        self,
        *,
        symbol: str,
        side: str,
        qty: int,
        reference_ltp: Decimal,
        order_type: str = "LIMIT",
        limit_price: Optional[Decimal] = None,
        market_protection_pct: Optional[Decimal] = None,
        collar_bps: Decimal = DEFAULT_COLLAR_BPS,
        egress_ip: Optional[str] = None,
        strict_ip: Optional[bool] = None,
        now_mono: Optional[float] = None,
    ) -> ComplianceResult:
        """Run all SEBI 2026 compliance checks without ever contacting a live broker."""
        # 1. Hard Live-Execution Kill Lock
        assert_live_execution_disabled()

        sym = symbol.strip().upper()
        norm_side = side.strip().upper()
        norm_otype = order_type.strip().upper()
        ip_val = self._detect_egress_ip(egress_ip)
        enforce_ip = self._strict_ip if strict_ip is None else strict_ip
        warnings: list[str] = []

        # Default strictly to collared LIMIT when order_type is LIMIT and price omitted
        resolved_limit = limit_price
        if norm_otype == "LIMIT" and resolved_limit is None:
            resolved_limit = compute_collared_limit_price(reference_ltp, norm_side, collar_bps)

        def _block(reason: str) -> ComplianceResult:
            return ComplianceResult(
                passed=False,
                symbol=sym,
                side=norm_side,
                order_type=norm_otype,
                qty=qty,
                limit_price=resolved_limit,
                market_protection_pct=market_protection_pct,
                algo_tag=self._algo_tag,
                egress_ip=ip_val,
                block_reason=reason,
                warnings=warnings,
            )

        # 2. Algo-ID Tag Enforcement
        if not self._algo_tag:
            return _block("Missing required SKOPAQ_ALGO_TAG.")

        # 3. No Naked Market Orders
        if norm_otype == "MARKET":
            if market_protection_pct is None or not (
                MIN_MARKET_PROTECTION_PCT <= market_protection_pct <= MAX_MARKET_PROTECTION_PCT
            ):
                return _block(
                    "Naked MARKET order rejected: set market_protection_pct between "
                    f"{MIN_MARKET_PROTECTION_PCT}% and {MAX_MARKET_PROTECTION_PCT}%, "
                    "or use LIMIT."
                )
        elif norm_otype != "LIMIT":
            return _block(
                f"Unsupported order_type={norm_otype!r} (only LIMIT or protected MARKET)."
            )

        if qty <= 0:
            return _block(f"Invalid qty={qty}; must be positive integer.")

        # 4. Static IP Egress Check
        if self._whitelisted_ip and ip_val != self._whitelisted_ip:
            ip_msg = f"Egress IP mismatch: detected={ip_val}, whitelisted={self._whitelisted_ip}"
            if enforce_ip:
                return _block(ip_msg)
            warnings.append(ip_msg)

        # 5. Sliding-window rate limit ceiling (<=2/sec, <=15/day)
        rate_err = self._check_rate_limits(now_mono=now_mono)
        if rate_err is not None:
            return _block(rate_err)

        return ComplianceResult(
            passed=True,
            symbol=sym,
            side=norm_side,
            order_type=norm_otype,
            qty=qty,
            limit_price=resolved_limit,
            market_protection_pct=market_protection_pct,
            algo_tag=self._algo_tag,
            egress_ip=ip_val,
            block_reason=None,
            warnings=warnings,
        )
