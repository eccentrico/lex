"""
Unified fundamental data service for Indian stocks.

Orchestrates Screener (primary) and yfinance (fallback) for metrics,
cash flow, balance sheet. Adds analyst estimates.

Results are cached in a Postgres-backed L1/L2 cache so repeated runs
(trigger, cron, retry) within the same day never re-hit Screener.in.
"""

import logging
from typing import Any

from services.indian_data.screener_service import get_financials
from services.indian_data.analyst_estimates import get_analyst_estimates
from services.indian_data import primitives
from services.fundamental_cache_service import get_fundamental_cache

logger = logging.getLogger(__name__)

_ENRICHED_CACHE_TTL_DAYS = 1


def get_enriched_fundamentals(symbol: str, use_cache: bool = True) -> dict[str, Any]:
    """
    Get enriched fundamental data for a symbol.

    Merges:
    - Metrics, cash flow, balance sheet from Screener or yfinance
    - Analyst estimates from yfinance

    Returns:
        Dict with metrics, cash_flow, balance_sheet, analyst_estimates, source
    """
    cache = get_fundamental_cache()

    if use_cache:
        cached = cache.get(symbol)
        if cached:
            logger.debug(f"Enriched fundamentals cache hit for {symbol}")
            return cached
        # Slow-moving accounting figures outlive the 1-day enriched entry by a
        # month, so a stale enriched row does not mean a Screener fetch: reprice
        # the cached primitives off a live quote instead. This is the path that
        # takes peer_comparison from five Screener hits to zero.
        repriced = _from_primitives(symbol)
        if repriced:
            return repriced

    financials = get_financials(symbol)
    if not financials:
        result = {
            "metrics": {},
            "cash_flow": None,
            "balance_sheet": None,
            "analyst_estimates": None,
            "source": "yfinance",
        }
        return result

    _remember_primitives(symbol, financials.get("metrics") or {})
    estimates = get_analyst_estimates(symbol)

    result = {
        "metrics": financials.get("metrics", {}),
        "cash_flow": financials.get("cash_flow"),
        "balance_sheet": financials.get("balance_sheet"),
        "analyst_estimates": estimates,
        "source": financials.get("source", "yfinance"),
    }

    cache.set(symbol, result, ttl_days=_ENRICHED_CACHE_TTL_DAYS)
    return result


def get_headline_metrics(symbol: str) -> dict[str, Any]:
    """Like get_enriched_fundamentals, but only the headline metrics.

    Cache first, then repriced primitives, then ONE Screener page (not the
    11-request full fetch); the full path is the fallback. Deliberately does
    not write the enriched cache — that entry would lack cash flow / balance
    sheet and poison later full reads.
    """
    cached = get_fundamental_cache().get(symbol)
    if cached:
        return cached
    repriced = _from_primitives(symbol)
    if repriced:
        return repriced
    from services.indian_data.screener_service import get_headline_metrics as fetch
    metrics = fetch(symbol)
    if metrics:
        _remember_primitives(symbol, metrics)
        return {"metrics": metrics, "source": "screener"}
    return get_enriched_fundamentals(symbol)


def _live_price(symbol: str):
    """Live LTP from Kite — the one price source with no scraping limit."""
    try:
        from services.kite_data import KiteDataService
        return KiteDataService().get_ltp(symbol)
    except Exception as e:
        logger.debug(f"live price unavailable for {symbol}: {e}")
        return None


def _from_primitives(symbol: str):
    """Rebuild metrics from cached primitives + a live price, or None."""
    prims = primitives.get(symbol)
    if not prims:
        return None
    price = _live_price(symbol)
    if not price:
        # Without a live price the price-derived half is missing, and a partial
        # metrics dict reads like a complete one. Fall through to a real fetch.
        return None
    metrics = primitives.ratios(prims, price)
    logger.info(f"{symbol}: repriced cached primitives at {price} — no Screener call")
    return {
        "metrics": metrics,
        "cash_flow": None,
        "balance_sheet": None,
        "analyst_estimates": None,
        "source": f"{prims.get('source', 'cache')}+live-price",
    }


def _remember_primitives(symbol: str, metrics: dict) -> None:
    """Cache the slow-moving half of a fresh Screener payload. Never raises."""
    try:
        prims = primitives.from_metrics(metrics, symbol)
        if prims and not primitives.check(prims, symbol):
            primitives.put(symbol, prims)
    except Exception:
        logger.exception(f"could not cache primitives for {symbol}")
