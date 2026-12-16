"""Screener.in company-page tables as period-aligned series.

The page already carries the numbers the rest of the data layer lacks: annual and
quarterly sales, operating profit and margin, net profit, EPS, and the quarterly
shareholding mix. `parse_tables` is pure (HTML in, dict out); `get_tables` fetches
the consolidated page for a symbol, serialised through the same gate as
screener_service so a burst can't trigger 429s, and caches for a day.

    {"profit-loss": {"periods": ["Mar 2015", ..., "TTM"],
                     "rows": {"Sales": [38817.0, ...], "OPM %": [...], ...}}, ...}

Row labels are as Screener prints them (trailing "+" removed): banks say
"Revenue" / "Financing Profit" where others say "Sales" / "Operating Profit".
A cell that isn't a number is None.
"""
import logging
import re
import time
from typing import Optional

from bs4 import BeautifulSoup

from services.indian_data import screener_service as _screener
from services.indian_data.symbol_mapping import get_bse_token

logger = logging.getLogger(__name__)

SECTIONS = ("quarters", "profit-loss", "balance-sheet", "cash-flow", "ratios", "shareholding")
_CACHE: dict[str, tuple[float, dict]] = {}
_TTL_S = 24 * 3600


def _number(text: str) -> Optional[float]:
    t = text.replace(",", "").replace("%", "").replace("−", "-").strip()
    if t.startswith("+"):
        t = t[1:]
    try:
        return float(t)
    except ValueError:
        return None


def _label(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip().rstrip("+").strip()


def parse_tables(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    out: dict = {}
    for name in SECTIONS:
        section = soup.find(id=name)
        table = section.find("table") if section else None
        rows = table.find_all("tr") if table else []
        if len(rows) < 2:
            continue
        periods = [_label(th.get_text()) for th in rows[0].find_all("th")][1:]
        parsed = {}
        for tr in rows[1:]:
            cells = tr.find_all(["td", "th"])
            if len(cells) != len(periods) + 1:
                continue
            values = [_number(c.get_text()) for c in cells[1:]]
            if any(v is not None for v in values):
                parsed[_label(cells[0].get_text())] = values
        if periods and parsed:
            out[name] = {"periods": periods, "rows": parsed}
    return out


def get_tables(symbol: str, use_cache: bool = True) -> Optional[dict]:
    """Parsed tables for `symbol`, or None when Screener has nothing (never cached)."""
    symbol = symbol.upper()
    hit = _CACHE.get(symbol)
    if use_cache and hit and time.time() - hit[0] < _TTL_S:
        return hit[1]
    token = get_bse_token(symbol)
    if not token:
        return None
    try:
        with _screener._SCREENER_GATE:
            html = _screener._request_with_429_retry(
                f"{_screener.BASE_URL}company/{token}/consolidated/").text
    except Exception as e:
        logger.warning("Screener page fetch failed for %s: %s", symbol, e)
        return None
    tables = parse_tables(html)
    if not tables:
        return None
    if len(_CACHE) >= 200:
        _CACHE.clear()
    _CACHE[symbol] = (time.time(), tables)
    return tables
