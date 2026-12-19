"""Fuzzy company-name → NSE trading-symbol lookup over Kite's instruments dump."""
import difflib
from typing import Optional

from lex.tools.common import _ok, _err


def _tiers(eq, q: str, limit: int) -> list:
    """Matches in one exchange's equity list, best first: (tier, record).

    tier 0 exact symbol, 1 symbol prefix, 2 name contains the query,
    3 fuzzy name (stdlib difflib, no new dependency).
    """
    sym = eq["tradingsymbol"].str.upper()
    name = eq["name"].astype(str).str.upper()
    found: dict = {}
    for tier, rows in (
        (0, eq[sym == q]),
        (1, eq[sym.str.startswith(q)]),
        (2, eq[name.str.contains(q, regex=False, na=False)]),
        (3, eq[name.isin(set(difflib.get_close_matches(q, name.tolist(), n=limit, cutoff=0.6)))]),
    ):
        for rec in rows.to_dict("records"):
            found.setdefault(rec["tradingsymbol"], (tier, rec))
    return sorted(found.values(), key=lambda t: t[0])


def _same_company(a: str, b: str, symbol: str) -> bool:
    """Do two exchange listings of one symbol look like the same company?

    BSE and NSE spell names differently ("BHARAT HEAVY ELECTRICALS" / "BHEL"),
    so only clearly different names count as a clash: both informative (not
    just the ticker) and little overlap. FOCUS is Focus Business Solution on
    BSE and Focus Lighting & Fixtures on NSE; a shared first word is not enough.
    A heavily abbreviated name ("HDFC AMC") can still be flagged: that costs
    one clarifying question, where a missed clash would answer for the wrong
    company.
    """
    a, b = a.strip().upper(), b.strip().upper()
    if a == symbol or b == symbol or not a or not b:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.5


def _row(rec: dict, exchange: str) -> dict:
    return {"tradingsymbol": rec["tradingsymbol"], "name": rec["name"],
            "exchange": exchange, "instrument_type": "EQ"}


def search_symbols(query: str, limit: int = 5, instruments_df=None, bse_df=None) -> list:
    """Company name or symbol -> listings, NSE first and BSE as the fallback.

    A name listed on both exchanges is returned once, as NSE. A BSE-only
    company comes back with exchange "BSE". When one symbol means different
    companies on the two exchanges both rows come back, flagged
    `same_symbol_different_company`, so the caller asks which is meant.
    """
    if instruments_df is None:
        from services.kite_data import kite_data
        instruments_df = kite_data._get_instruments()
        if bse_df is None:
            try:
                bse_df = kite_data._get_bse_instruments()
            except Exception:
                bse_df = None  # BSE list unavailable: NSE-only answers, as before
    df = instruments_df
    eq = df[(df["exchange"] == "NSE") & (df["instrument_type"] == "EQ")]
    q = query.strip().upper()

    nse = [(t, _row(r, "NSE")) for t, r in _tiers(eq, q, limit)]
    nse_by_symbol = {r["tradingsymbol"]: r for _, r in nse}
    bse = []
    if bse_df is not None and len(bse_df):
        for t, rec in _tiers(bse_df, q, limit):
            row = _row(rec, "BSE")
            twin = nse_by_symbol.get(row["tradingsymbol"])
            if twin is None:
                bse.append((t, row))
            elif not _same_company(row["name"], twin["name"], row["tradingsymbol"]):
                twin["same_symbol_different_company"] = True
                row["same_symbol_different_company"] = True
                bse.append((t, row))
            # same company on both exchanges: NSE row stands for it
    merged = sorted(nse + bse, key=lambda t: t[0])  # stable: NSE before BSE per tier
    if merged and merged[0][0] == 0:
        merged = [m for m in merged if m[0] == 0]
    return [row for _, row in merged[:limit]]


def handle_symbol_search(args: dict, **kwargs) -> str:
    try:
        return _ok(search_symbols(args["query"], limit=int(args.get("limit", 5))))
    except Exception as e:
        return _err(e)


"""Quotes, OHLCV history, and market overview tools."""


def handle_market_quote(args: dict, **kwargs) -> str:
    try:
        from services.kite_data import kite_data
        symbols = [s.upper() for s in args["symbols"]][:25]
        return _ok(kite_data.get_quotes(symbols))
    except Exception as e:
        return _err(e)


def handle_price_history(args: dict, **kwargs) -> str:
    try:
        from services.kite_data import kite_data
        df = kite_data.get_historical_data(
            args["symbol"].upper(), args["from_date"], args["to_date"],
            interval=args.get("interval", "day"),
        )
        rows = df.to_dict("records") if df is not None and len(df) else []
        out = {"symbol": args["symbol"].upper(), "rows": rows}
        exchange = kite_data.exchange_of(out["symbol"])
        if exchange and exchange != "NSE":
            out["exchange"] = exchange
        return _ok(out)
    except Exception as e:
        return _err(e)


# SENSEX trades on BSE; a bare symbol would be looked up on NSE and silently missed
INDEX_SYMBOLS = ["NIFTY 50", "NIFTY BANK", "BSE:SENSEX"]


def _fetch_fii_dii() -> dict:
    from services.indian_data import fii_dii_service
    return fii_dii_service.get_fii_dii_flows()


def _fetch_sector_indices() -> dict:
    from services.indian_data import sector_indices
    return sector_indices.get_sector_indices()


def handle_market_overview(args: dict, **kwargs) -> str:
    data = {"indices": {}, "sector_indices": {}, "fii_dii": {}, "errors": []}
    try:
        from services.kite_data import kite_data
        data["indices"] = kite_data.get_quotes(INDEX_SYMBOLS)
    except Exception as e:
        data["errors"].append(f"indices: {e}")
    try:
        data["sector_indices"] = _fetch_sector_indices()
    except Exception as e:
        data["errors"].append(f"sector_indices: {e}")
    try:
        data["fii_dii"] = _fetch_fii_dii()
    except Exception as e:
        data["errors"].append(f"fii_dii: {e}")
    return _ok(data)


"""Fundamentals and corporate-events tools."""


def handle_fundamentals(args: dict, **kwargs) -> str:
    try:
        from services.indian_data import fundamental_service
        return _ok(fundamental_service.get_enriched_fundamentals(args["symbol"].upper()))
    except Exception as e:
        return _err(e)


def _fetch_nse_announcements(symbol: str, days_back: int) -> list:
    from services.indian_data import nse_announcements
    return nse_announcements.get_recent_announcements(symbol, days=days_back)


def _fetch_bse_announcements(symbol: str, days_back: int) -> list:
    from services.indian_data import bse_announcements
    return bse_announcements.get_recent_announcements(symbol, days=days_back)


def _fetch_earnings(symbol) -> list:
    from services.indian_data import earnings_calendar
    rows = earnings_calendar.get_earnings_calendar(symbol=symbol or None)
    return [{**r, "date": r["date_str"]} for r in rows]


def _fetch_corporate_actions(symbol: str, days_back: int) -> list:
    from services.indian_data import corporate_actions
    return corporate_actions.get_corporate_actions(symbol, days_back=days_back)


def _fetch_board_meetings(symbol: str) -> list:
    from services.indian_data import corporate_actions
    return corporate_actions.get_board_meetings(symbol)


def _fetch_insider_trades(symbol: str) -> list:
    from services.indian_data import nse_events
    return nse_events.get_insider_trades(period="lastmonth", symbol=symbol)


def handle_market_events(args: dict, **kwargs) -> str:
    symbol = (args.get("symbol") or "").upper() or None
    days_back = int(args.get("days_back", 14))
    data = {"announcements": [], "earnings": [], "corporate_actions": [],
            "board_meetings": [], "insider_trades": [], "errors": []}
    if symbol:
        for name, fn in (("nse", _fetch_nse_announcements), ("bse", _fetch_bse_announcements)):
            try:
                data["announcements"] += fn(symbol, days_back) or []
            except Exception as e:
                data["errors"].append(f"{name}: {e}")
        for key, fn in (("corporate_actions",
                         lambda s: _fetch_corporate_actions(s, days_back)),
                        ("board_meetings", _fetch_board_meetings),
                        ("insider_trades", _fetch_insider_trades)):
            try:
                data[key] = fn(symbol) or []
            except Exception as e:
                data["errors"].append(f"{key}: {e}")
    try:
        data["earnings"] = _fetch_earnings(symbol) or []
    except Exception as e:
        data["errors"].append(f"earnings: {e}")
    return _ok(data)
