"""
Earnings Calendar Service.

Results dates come from NSE's board-meeting intimations: a company must tell
the exchange ahead of the board meeting that will approve its financial
results, so "board meeting to consider results on <date>" is the earliest
public signal of a results date. (FMP was the original source, but its plan
here excludes Indian symbols.) NSE publishes no EPS estimates or actuals, so
`eps_*`/`revenue_*`/`surprise_pct` are always None and the post-earnings
beat/miss flags never fire; only the pre-earnings caution does.

get_earnings_flags() turns the calendar into position-sizing hints:
  - within DAYS_BEFORE_WARNING days of results: size x0.70, confidence cap 0.70
"""

import logging
from datetime import date, datetime, timedelta
from typing import Any, Optional

from services.indian_data.nse_session import nse_get

logger = logging.getLogger(__name__)

# How many days ahead to flag pre-earnings caution
DAYS_BEFORE_WARNING = 5
# Position size penalty for upcoming earnings
PRE_EARNINGS_SIZE_FACTOR = 0.70    # reduce to 70% of normal
PRE_EARNINGS_CONFIDENCE_CAP = 0.70

# EPS surprise thresholds (only usable if a source ever supplies actuals)
STRONG_BEAT_PCT = 10.0    # > +10% surprise = strong beat
STRONG_MISS_PCT = -10.0   # < -10% surprise = strong miss

# Same-day in-memory cache, keyed by (symbol, from, to). Failures aren't cached.
_CACHE: dict[tuple, list[dict[str, Any]]] = {}
_CACHE_DATE: Optional[date] = None


def _is_results(row: dict[str, Any]) -> bool:
    text = f"{row.get('bm_purpose') or ''} {row.get('bm_desc') or ''}".lower()
    return "financial result" in text or "results" in text


def _parse_date(text: Any) -> Optional[date]:
    raw = str(text or "").strip()
    for fmt in ("%d-%b-%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def get_earnings_calendar(from_date: Optional[date] = None,
                          to_date: Optional[date] = None,
                          symbol: Optional[str] = None) -> list[dict[str, Any]]:
    """
    Board meetings that will consider financial results, from NSE.

    Market-wide by default (today -7 / +14 days). With `symbol`, only that
    company, over a wider default window (today -30 / +90 days) since a single
    company's next results date is often more than two weeks out.

    Returns:
        [{symbol, company, date, date_str, purpose, source, eps_estimated,
          eps_actual, revenue_estimated, revenue_actual, surprise_pct}, ...]
        sorted by date; [] when NSE is unavailable or nothing is scheduled.
    """
    global _CACHE_DATE
    today = date.today()
    sym = symbol.strip().upper() if symbol else None
    from_d = from_date or today - timedelta(days=30 if sym else 7)
    to_d = to_date or today + timedelta(days=90 if sym else 14)

    if _CACHE_DATE != today:
        _CACHE.clear()
        _CACHE_DATE = today
    key = (sym, from_d, to_d)
    if key in _CACHE:
        return _CACHE[key]

    params = {
        "index": "equities",
        "from_date": from_d.strftime("%d-%m-%Y"),
        "to_date": to_d.strftime("%d-%m-%Y"),
    }
    if sym:
        params["symbol"] = sym

    try:
        data = nse_get("/api/corporate-board-meetings", params=params)
        if not isinstance(data, list):
            logger.warning("NSE board-meetings feed unavailable; earnings calendar empty")
            return []

        rows: dict[tuple[str, date], dict[str, Any]] = {}
        for item in data:
            if not _is_results(item):
                continue
            symbol_out = str(item.get("bm_symbol") or "").strip().upper()
            meeting = _parse_date(item.get("bm_date"))
            if not symbol_out or meeting is None:
                continue
            # NSE lists an intimation and a "Financial Results" row per meeting.
            rows.setdefault((symbol_out, meeting), {
                "symbol":            symbol_out,
                "company":           item.get("sm_name"),
                "date":              meeting,
                "date_str":          meeting.isoformat(),
                "purpose":           str(item.get("bm_desc") or item.get("bm_purpose") or "").strip(),
                "source":            "nse_board_meeting",
                "eps_estimated":     None,
                "eps_actual":        None,
                "revenue_estimated": None,
                "revenue_actual":    None,
                "surprise_pct":      None,
            })

        out = sorted(rows.values(), key=lambda r: (r["date"], r["symbol"]))
        _CACHE[key] = out
        logger.info("Earnings calendar: %d results meetings in range", len(out))
        return out

    except Exception as e:
        logger.warning(f"Earnings calendar fetch failed: {e}")
        return []


def get_earnings_flags(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """
    For each symbol, return any earnings-related flag.

    Returns:
        {
          "RELIANCE": {
            "flag":          "pre_earnings",      # or "post_earnings_beat" / "post_earnings_miss" / None
            "earnings_date": "2026-04-10",
            "days_to_earnings": 3,
            "size_factor":   0.70,                 # multiply position size
            "confidence_cap": 0.70,
            "note":          "Earnings in 3 days — reducing position size to manage event risk"
          },
          "TCS": {
            "flag":          "post_earnings_beat",
            "surprise_pct":  +14.5,
            "note":          "Beat EPS estimate by +14.5% — strong signal"
          },
          ...
        }
    """
    today = date.today()
    calendar = get_earnings_calendar(
        from_date=today, to_date=today + timedelta(days=DAYS_BEFORE_WARNING))
    if not calendar:
        return {}

    symbol_set = {s.upper() for s in symbols}
    flags: dict[str, dict[str, Any]] = {}

    for ev in calendar:
        sym = ev["symbol"].upper()
        if sym not in symbol_set:
            continue

        report_date = ev["date"]
        days_diff = (report_date - today).days   # +ve = future, -ve = past

        # Pre-earnings caution: upcoming within DAYS_BEFORE_WARNING
        if 0 <= days_diff <= DAYS_BEFORE_WARNING:
            flags[sym] = {
                "flag":             "pre_earnings",
                "earnings_date":    ev["date_str"],
                "days_to_earnings": days_diff,
                "size_factor":      PRE_EARNINGS_SIZE_FACTOR,
                "confidence_cap":   PRE_EARNINGS_CONFIDENCE_CAP,
                "note": (
                    f"Earnings in {days_diff} day{'s' if days_diff != 1 else ''} "
                    f"({ev['date_str']}) — reducing position size to manage event risk"
                ),
            }

        # Post-earnings: reported in last 2 days
        elif -2 <= days_diff < 0 and ev.get("eps_actual") is not None:
            surprise = ev.get("surprise_pct")
            if surprise is not None and surprise >= STRONG_BEAT_PCT:
                flags[sym] = {
                    "flag":         "post_earnings_beat",
                    "earnings_date": ev["date_str"],
                    "surprise_pct": surprise,
                    "size_factor":  1.0,        # no penalty for beat
                    "confidence_cap": 1.0,
                    "note": f"Beat EPS estimate by +{surprise:.1f}% — positive earnings catalyst",
                }
            elif surprise is not None and surprise <= STRONG_MISS_PCT:
                flags[sym] = {
                    "flag":         "post_earnings_miss",
                    "earnings_date": ev["date_str"],
                    "surprise_pct": surprise,
                    "size_factor":  0.50,       # halve size after miss
                    "confidence_cap": 0.55,
                    "note": f"Missed EPS estimate by {surprise:.1f}% — earnings risk flag",
                }
            else:
                flags[sym] = {
                    "flag":         "post_earnings_inline",
                    "earnings_date": ev["date_str"],
                    "surprise_pct": surprise,
                    "size_factor":  1.0,
                    "confidence_cap": 1.0,
                    "note": f"Earnings in line with estimates ({surprise:+.1f}%)",
                }

    return flags
