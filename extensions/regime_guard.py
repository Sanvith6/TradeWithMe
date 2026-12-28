"""India VIX volatility regime scaler with 30-minute Redis cache and Decimal math."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Optional

import redis

DEFAULT_REDIS_URL = "redis://localhost:6380/0"
VIX_CACHE_KEY = "skopaq:regime:india_vix"
VIX_CACHE_TTL_SECONDS = 1800  # 30 minutes
TWO_DP = Decimal("0.01")

CALM_UPPER_EXCLUSIVE = Decimal("15.0")
ELEVATED_UPPER_INCLUSIVE = Decimal("22.0")


@dataclass(frozen=True)
class VixRegime:
    regime: str  # CALM | ELEVATED | STRESS
    vix_value: Optional[Decimal]
    risk_multiplier: Decimal
    min_rr: Decimal
    max_open_positions: int
    source: str  # live | cache | fail_safe
    fetched_at: str


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def classify_vix_regime(
    vix_value: Optional[Decimal],
    *,
    source: str = "live",
    fetched_at: Optional[str] = None,
) -> VixRegime:
    """Deterministically map India VIX value to regime parameters."""
    ts = fetched_at or datetime.now(timezone.utc).isoformat()
    if vix_value is None or not vix_value.is_finite() or vix_value <= Decimal("0"):
        return VixRegime(
            regime="ELEVATED",
            vix_value=None,
            risk_multiplier=Decimal("0.65"),
            min_rr=Decimal("1.75"),
            max_open_positions=5,
            source="fail_safe",
            fetched_at=ts,
        )

    vix_q = _q2(vix_value)
    if vix_q < CALM_UPPER_EXCLUSIVE:
        return VixRegime(
            regime="CALM",
            vix_value=vix_q,
            risk_multiplier=Decimal("1.00"),
            min_rr=Decimal("1.50"),
            max_open_positions=5,
            source=source,
            fetched_at=ts,
        )
    if vix_q <= ELEVATED_UPPER_INCLUSIVE:
        return VixRegime(
            regime="ELEVATED",
            vix_value=vix_q,
            risk_multiplier=Decimal("0.65"),
            min_rr=Decimal("1.75"),
            max_open_positions=5,
            source=source,
            fetched_at=ts,
        )
    return VixRegime(
        regime="STRESS",
        vix_value=vix_q,
        risk_multiplier=Decimal("0.35"),
        min_rr=Decimal("2.00"),
        max_open_positions=3,
        source=source,
        fetched_at=ts,
    )


def fetch_india_vix_yfinance() -> Optional[Decimal]:
    """Fetch latest India VIX: prefer read-only kite-cli, fall back to yfinance."""
    try:
        from extensions.kite_reader import KiteReadOnlyClient

        kite = KiteReadOnlyClient()
        if kite.is_session_active():
            kite_vix = kite.get_india_vix()
            if kite_vix is not None:
                return kite_vix
    except Exception:
        pass

    import yfinance as yf

    hist = yf.Ticker("^INDIAVIX").history(period="5d", interval="1d")
    if hist is None or hist.empty:
        return None
    last_close = hist["Close"].dropna().iloc[-1]
    return _q2(Decimal(str(last_close)))


def get_current_regime(
    *,
    redis_url: Optional[str] = None,
    vix_fetcher: Optional[Callable[[], Optional[Decimal]]] = None,
    use_cache: bool = True,
) -> VixRegime:
    """Return active VIX regime, cached in Redis for 30m, failing safe to ELEVATED."""
    rurl = redis_url or os.environ.get("REDIS_URL", DEFAULT_REDIS_URL)
    rclient: Optional[Any] = None

    if use_cache:
        try:
            rclient = redis.from_url(rurl, socket_connect_timeout=2, socket_timeout=2)
            cached_raw = rclient.get(VIX_CACHE_KEY)
            if cached_raw:
                cached = json.loads(cached_raw)
                vix_str = cached.get("vix_value")
                vix_dec = Decimal(vix_str) if vix_str is not None else None
                return classify_vix_regime(
                    vix_dec,
                    source="cache",
                    fetched_at=cached.get("fetched_at"),
                )
        except Exception:
            rclient = None

    fetcher = vix_fetcher or fetch_india_vix_yfinance
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        vix_dec = fetcher()
    except Exception:
        return classify_vix_regime(None, source="fail_safe", fetched_at=now_iso)

    regime = classify_vix_regime(vix_dec, source="live", fetched_at=now_iso)
    if use_cache and rclient is not None and regime.vix_value is not None:
        try:
            payload = json.dumps(
                {
                    "vix_value": str(regime.vix_value),
                    "regime": regime.regime,
                    "fetched_at": regime.fetched_at,
                }
            )
            rclient.setex(VIX_CACHE_KEY, VIX_CACHE_TTL_SECONDS, payload)
        except Exception:
            pass
    return regime
