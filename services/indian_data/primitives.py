"""Slow-moving accounting inputs, cached long; price-dependent ratios computed live.

Screener publishes *finished* ratios — PE, market cap, price-to-book — and those
go stale the moment the price ticks. So the cache holding them ran a 24h TTL, and
every research run on a new day refetched every symbol. `peer_comparison` does
five at a time. That is what earns the 429s.

But the accounting half of each ratio only changes when results are filed, four
times a year. So split them: cache the per-share and percentage figures for a
month, and recompute anything with a price in it from a live quote on every read.
Screener calls drop ~30x, and the ratios come out fresher than Screener's own,
because the price leg is live instead of whenever they last recomputed.

ponytail: a 30-day TTL stands in for "until the next filing". The precise
version is to invalidate when NSE's corporates-financial-results shows a new
filing for the symbol — that endpoint works (verified 2026-08-26) and
earnings_calendar.py already knows the dates. Do that when 30 days proves too
coarse, not before.
"""
import logging
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

_TTL_DAYS = 30
_KEY = "primitives:{}"

# Ratios whose only fast-moving input is the price.
_PRICE_DERIVED = ("currentPrice", "trailingPE", "priceToBook", "marketCap")


def _key(symbol: str) -> str:
    return _KEY.format(symbol.upper())


def from_metrics(metrics: dict, symbol: str = "") -> Optional[dict]:
    """Recover the slow-moving primitives from one Screener metrics payload.

    Screener does not publish EPS or share count, but both are recoverable from
    figures it does publish. They are *inverted* reported ratios, so they carry
    whatever basis and rounding Screener used — hence `derivation` and the
    inputs are stored alongside, and `check()` sanity-tests the result before
    anything is cached.
    """
    price = metrics.get("currentPrice")
    pe = metrics.get("trailingPE")
    mcap = metrics.get("marketCap")
    bvps = metrics.get("bookValue")
    if not (price and price > 0):
        return None

    prims: dict[str, Any] = {
        "bookValuePerShare": bvps,
        "returnOnEquity": metrics.get("returnOnEquity"),
        "roce": metrics.get("roce"),
        "dividendYield": metrics.get("dividendYield"),
        # Required, not optional: crossing an INR price with a USD earnings
        # figure silently yields a PE off by the exchange rate (~94x, observed
        # on INFY via yfinance, whose financialCurrency is USD). Screener
        # reports Indian companies in INR, so this path is INR by construction —
        # but a second source must declare its own or it cannot be merged.
        "currency": "INR",
        "source": "screener",
        "as_of": metrics.get("as_of"),
        "derivation": "inverted-from-reported-ratios",
        "_inputs": {"price": price, "pe": pe, "marketCap": mcap},
        "fetched_at": time.time(),
    }
    if pe and pe > 0:
        prims["epsTTM"] = price / pe
    if mcap and mcap > 0:
        prims["sharesOutstanding"] = mcap / price
    return prims


def check(prims: dict, symbol: str = "") -> list[str]:
    """Cheap sanity tests. Returns reasons to distrust; empty means usable.

    The useful one is EPS/BVPS against reported ROE — those three reach us
    independently, so a basis mismatch (PE on standalone, ROE on consolidated)
    or a unit slip shows up as a factor, not a rounding difference. Tolerance is
    deliberately loose: ROE is usually struck on *average* equity while book
    value is period-end, so 20-30% disagreement is normal and meaningless. We
    are hunting the order-of-magnitude class, which is the one that poisons a
    verdict.
    """
    bad = []
    eps, bvps, roe = prims.get("epsTTM"), prims.get("bookValuePerShare"), prims.get("returnOnEquity")
    if eps and bvps and roe and bvps > 0 and roe > 0:
        implied = eps / bvps
        factor = max(implied / roe, roe / implied)
        if factor > 2.0:
            bad.append(f"implied ROE {implied:.3f} vs reported {roe:.3f} "
                       f"({factor:.1f}x apart) — inconsistent basis or units")
    if prims.get("sharesOutstanding") is not None and prims["sharesOutstanding"] <= 0:
        bad.append("non-positive share count")
    if bad:
        logger.warning("primitives rejected for %s: %s", symbol, "; ".join(bad))
    return bad


def ratios(prims: dict, price: float) -> dict[str, Any]:
    """The metrics dict, rebuilt at `price`. Same keys callers already expect."""
    out: dict[str, Any] = {}
    for k in ("returnOnEquity", "roce", "dividendYield", "bookValuePerShare"):
        if prims.get(k) is not None:
            out["bookValue" if k == "bookValuePerShare" else k] = prims[k]
    if not (price and price > 0):
        return out
    out["currentPrice"] = price
    if prims.get("epsTTM"):
        out["trailingPE"] = round(price / prims["epsTTM"], 2)
    if prims.get("bookValuePerShare"):
        out["priceToBook"] = round(price / prims["bookValuePerShare"], 2)
    if prims.get("sharesOutstanding"):
        out["marketCap"] = price * prims["sharesOutstanding"]
    out["_priced_from"] = "live"
    out["_financials_as_of"] = prims.get("as_of")
    out["_currency"] = prims.get("currency")
    return out


def get(symbol: str) -> Optional[dict]:
    from services.fundamental_cache_service import get_fundamental_cache
    return get_fundamental_cache().get(_key(symbol))


def put(symbol: str, prims: dict) -> None:
    from services.fundamental_cache_service import get_fundamental_cache
    get_fundamental_cache().set(_key(symbol), prims, ttl_days=_TTL_DAYS)
