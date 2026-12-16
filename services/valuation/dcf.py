"""
DCF scenario grid for Indian non-financial companies, from Screener data.

This is a sanity check on what a price implies, not a target-price machine: it
never returns a single fair value. Callers get a grid of fair values over
growth x discount-rate scenarios, the growth the market price implies at the
middle discount rate (a reverse DCF), and the data-quality warnings that
should temper every number in it.

Inputs come straight from the enriched Screener payload (Rs crore):
  - free cash flow  = Profit from operations + Working capital changes
                      + Direct taxes + Fixed assets purchased  (Screener
                      publishes no FCF line; this is the standard build)
  - shares          = marketCap / currentPrice
  - net debt        = borrowings (incl. leases) - cash equivalents. Screener's
                      cash line EXCLUDES liquid investments, so net debt is
                      overstated for treasury-rich companies; every result
                      says so.
Banks and other lenders are refused: their cash flows are dominated by loans
and deposits, so "free cash flow" means nothing for them.
"""
import logging
import re
import statistics
from typing import Any, Optional

from services.valuation.sector_wacc_india import (
    DEFAULT_WACC, SECTOR_WACC_RANGE, TERMINAL_GROWTH, get_sector_wacc)

logger = logging.getLogger(__name__)

CRORE = 1e7                 # Screener statements are in Rs crore; metrics are in Rs
PROJECTION_YEARS = 10
FCF_BASE_YEARS = 3          # base FCF = mean of the last N fiscal years
MIN_FCF_YEARS = 3
GROWTH_BOUNDS = (-10.0, 30.0)     # percent
WACC_BOUNDS = (6.0, 20.0)         # percent
TERMINAL_BOUNDS = (0.0, 5.0)      # percent
MIN_WACC_SPREAD = 2.0             # wacc - terminal growth, percentage points
DEFAULT_GROWTHS = (4.0, 8.0, 12.0)  # percent: bear / base / bull starting growth

# Sector for the symbols we have classified; anything else uses the default WACC.
SECTOR_MAPPING = {
    "HDFCBANK": "Banking", "ICICIBANK": "Banking", "SBIN": "Banking",
    "KOTAKBANK": "Banking", "AXISBANK": "Banking", "INDUSINDBK": "Banking",
    "BAJFINANCE": "Financial Services", "BAJAJFINSV": "Financial Services",
    "HDFC": "Financial Services",
    "TCS": "IT", "INFY": "IT", "WIPRO": "IT", "HCLTECH": "IT", "TECHM": "IT",
    "RELIANCE": "Energy", "ONGC": "Energy", "IOC": "Energy", "BPCL": "Energy",
    "GAIL": "Energy", "NTPC": "Energy", "POWERGRID": "Energy",
    "SUNPHARMA": "Pharma", "DRREDDY": "Pharma", "CIPLA": "Pharma",
    "DIVISLAB": "Pharma", "APOLLOHOSP": "Healthcare",
    "HINDUNILVR": "FMCG", "ITC": "FMCG", "NESTLEIND": "FMCG",
    "BRITANNIA": "FMCG", "DABUR": "FMCG", "MARICO": "FMCG",
    "MARUTI": "Auto", "TATAMOTORS": "Auto", "M&M": "Auto",
    "BAJAJ-AUTO": "Auto", "HEROMOTOCO": "Auto", "EICHERMOT": "Auto",
    "TATASTEEL": "Metals", "JSWSTEEL": "Metals", "HINDALCO": "Metals",
    "VEDL": "Metals", "COALINDIA": "Metals",
    "BHARTIARTL": "Telecom",
    "LARSEN": "Infrastructure", "ULTRACEMCO": "Infrastructure",
    "GRASIM": "Infrastructure", "ADANIPORTS": "Infrastructure",
}
_FINANCIAL_SECTORS = {"Banking", "Financial Services"}
# Cash-flow lines that only lenders have.
_LENDER_LINES = ("Operating Deposits", "Operating investments")

_PERIOD = re.compile(r"^([A-Z][a-z]{2}) (\d{4})$")
_MONTHS = {m: i for i, m in enumerate(
    "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}


class DCFUnavailable(Exception):
    """The DCF can't be run for this company; the message says why."""


def _num(value: Any) -> Optional[float]:
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _period_key(label: str) -> Optional[tuple[int, int]]:
    m = _PERIOD.match(str(label).strip())
    return (int(m.group(2)), _MONTHS[m.group(1)]) if m and m.group(1) in _MONTHS else None


def _series(section: Optional[dict], line: str) -> dict[str, float]:
    """{period label: value} for one statement line; junk columns and blanks dropped."""
    raw = (section or {}).get(line) or {}
    out = {}
    for label, value in raw.items():
        number = _num(value)
        if _period_key(label) and number is not None:
            out[label] = number
    return out


def fcf_history(cash_flow: dict) -> list[tuple[str, float]]:
    """[(fiscal-year label, FCF in Rs crore)] oldest first, March year-ends only."""
    operating = (cash_flow or {}).get("operating") or {}
    investing = (cash_flow or {}).get("investing") or {}
    ops = {n: _series(operating, n) for n in
           ("Profit from operations", "Working capital changes", "Direct taxes")}
    capex = _series(investing, "Fixed assets purchased")
    out = []
    for label in ops["Profit from operations"]:
        key = _period_key(label)
        if key is None or key[1] != 3 or label not in capex:
            continue
        cfo = sum(ops[n].get(label, 0.0) for n in ops)
        out.append((label, cfo + capex[label]))
    return sorted(out, key=lambda row: _period_key(row[0]))


def capex_share(cash_flow: dict, years: int = FCF_BASE_YEARS) -> Optional[float]:
    """Capex as a share of operating cash flow over the last `years` fiscal years."""
    operating = (cash_flow or {}).get("operating") or {}
    capex = _series((cash_flow or {}).get("investing"), "Fixed assets purchased")
    ops = [_series(operating, n) for n in
           ("Profit from operations", "Working capital changes", "Direct taxes")]
    labels = sorted((l for l in capex if _period_key(l) and _period_key(l)[1] == 3
                     and l in ops[0]), key=_period_key)[-years:]
    cfo = sum(sum(s.get(l, 0.0) for s in ops) for l in labels)
    return -sum(capex[l] for l in labels) / cfo if labels and cfo > 0 else None


def is_lender(symbol: str, cash_flow: dict) -> bool:
    if SECTOR_MAPPING.get(symbol.upper()) in _FINANCIAL_SECTORS:
        return True
    operating = (cash_flow or {}).get("operating") or {}
    return any(line in operating for line in _LENDER_LINES)


def net_debt_cr(balance_sheet: dict) -> tuple[float, float, float, str]:
    """(net debt, debt, cash, period) in Rs crore from the latest column in which
    every borrowing line and the cash line are filled in."""
    borrowings = {n: _series(balance_sheet.get("borrowings"), n)
                  for n in (balance_sheet.get("borrowings") or {})}
    cash = _series(balance_sheet.get("other_assets"), "Cash Equivalents")
    if not borrowings or not cash:
        raise DCFUnavailable("balance sheet has no borrowings or cash lines")
    complete = [p for p in cash if all(p in s for s in borrowings.values())]
    if not complete:
        raise DCFUnavailable("no balance-sheet period has every debt and cash line filled in")
    period = max(complete, key=_period_key)
    debt = sum(s[period] for s in borrowings.values())
    return debt - cash[period], debt, cash[period], period


def _project(base_fcf: float, growth: float, wacc: float, terminal: float,
             years: int = PROJECTION_YEARS) -> float:
    """Enterprise value (Rs crore): growth fades linearly from `growth` to `terminal`."""
    value, fcf = 0.0, base_fcf
    for t in range(1, years + 1):
        g = growth + (terminal - growth) * (t - 1) / (years - 1)
        fcf *= 1 + g
        value += fcf / (1 + wacc) ** t
    return value + fcf * (1 + terminal) / (wacc - terminal) / (1 + wacc) ** years


def _per_share(base_fcf, growth, wacc, terminal, net_debt, shares) -> float:
    equity = _project(base_fcf, growth, wacc, terminal) - net_debt
    return equity * CRORE / shares


def _implied_growth(price, base_fcf, wacc, terminal, net_debt, shares) -> Optional[float]:
    lo, hi = GROWTH_BOUNDS[0] / 100, GROWTH_BOUNDS[1] / 100
    if not (_per_share(base_fcf, lo, wacc, terminal, net_debt, shares) <= price
            <= _per_share(base_fcf, hi, wacc, terminal, net_debt, shares)):
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        if _per_share(base_fcf, mid, wacc, terminal, net_debt, shares) < price:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2 * 100, 1)


def _clamped(values, bounds, name) -> list[float]:
    out = sorted({round(float(v), 2) for v in values})
    if not out:
        raise DCFUnavailable(f"{name} needs at least one value")
    lo, hi = bounds
    if out[0] < lo or out[-1] > hi:
        raise DCFUnavailable(f"{name} must be between {lo}% and {hi}%")
    return out


def build_dcf(symbol: str, enriched: dict, *, growths=None, waccs=None,
              terminal_growth=None, base_fcf_cr=None, net_debt_override_cr=None) -> dict:
    """The scenario grid for `symbol` from an enriched-fundamentals payload.

    Percentages in and out are plain percents (8 = 8%). Raises DCFUnavailable
    when a DCF is not meaningful or the data is not there.
    """
    symbol = symbol.upper()
    cash_flow, balance_sheet = enriched.get("cash_flow"), enriched.get("balance_sheet")
    metrics = enriched.get("metrics") or {}
    if not cash_flow or not balance_sheet:
        raise DCFUnavailable("no Screener cash-flow / balance-sheet data for this symbol")
    if is_lender(symbol, cash_flow):
        raise DCFUnavailable("free-cash-flow DCF does not apply to banks and lenders "
                             "(their cash flows are loans and deposits) — use price/book "
                             "against return on equity instead")

    price, market_cap = _num(metrics.get("currentPrice")), _num(metrics.get("marketCap"))
    if not price or price <= 0 or not market_cap or market_cap <= 0:
        raise DCFUnavailable("no current price / market cap to derive shares from")
    shares = market_cap / price

    history = fcf_history(cash_flow)
    if len(history) < MIN_FCF_YEARS:
        raise DCFUnavailable(f"only {len(history)} fiscal years of free cash flow "
                             f"(need {MIN_FCF_YEARS})")
    recent = history[-FCF_BASE_YEARS:]
    base = base_fcf_cr if base_fcf_cr is not None else statistics.fmean(v for _, v in recent)
    if base <= 0:
        raise DCFUnavailable(
            "base free cash flow is zero or negative (" +
            ", ".join(f"{p} {v:,.0f}" for p, v in recent) + " Rs cr) — a cash-flow DCF "
            "cannot value this; supply base_fcf_cr yourself if you have a normalised figure")

    warnings = ["net_debt_excludes_investments: Screener's cash line leaves out liquid "
                "investments, so net debt is overstated and fair values understated for "
                "treasury-rich companies"]
    if base_fcf_cr is not None:
        warnings.append("base_fcf_overridden: caller-supplied base FCF, not the 3-year mean")
    else:
        warnings.append(f"base_fcf_is_mean_of_last_{len(recent)}_fiscal_years")
    share = capex_share(cash_flow)
    if share is not None and share > 0.7:
        warnings.append(f"capex_heavy: capex took {share:.0%} of operating cash flow over the "
                        "last 3 years — if that is growth spend, base FCF understates earning "
                        "power and the grid reads low; say so")
    negatives = [p for p, v in history[-5:] if v < 0]
    if negatives:
        warnings.append("fcf_negative_in: " + ", ".join(negatives) +
                        " — cash flow is lumpy, treat the grid as indicative only")

    if net_debt_override_cr is not None:
        net_debt, debt, cash, period = float(net_debt_override_cr), None, None, "override"
        warnings.append("net_debt_overridden: caller-supplied")
    else:
        net_debt, debt, cash, period = net_debt_cr(balance_sheet)

    sector = SECTOR_MAPPING.get(symbol)
    if waccs is None:
        mid = round(get_sector_wacc(sector) * 100, 1) if sector else DEFAULT_WACC * 100
        waccs = [mid - 1, mid, mid + 1]
        if not sector or sector not in SECTOR_WACC_RANGE:
            warnings.append("sector_unmapped: default 11% discount rate used")
    growth_list = _clamped(growths or DEFAULT_GROWTHS, GROWTH_BOUNDS, "growth")
    wacc_list = _clamped(waccs, WACC_BOUNDS, "wacc")
    terminal = TERMINAL_GROWTH * 100 if terminal_growth is None else float(terminal_growth)
    if not TERMINAL_BOUNDS[0] <= terminal <= TERMINAL_BOUNDS[1]:
        raise DCFUnavailable(f"terminal growth must be between {TERMINAL_BOUNDS[0]}% "
                             f"and {TERMINAL_BOUNDS[1]}%")
    if wacc_list[0] - terminal < MIN_WACC_SPREAD:
        raise DCFUnavailable(f"every wacc must exceed terminal growth by at least "
                             f"{MIN_WACC_SPREAD} points")

    t = terminal / 100
    grid = []
    for w in wacc_list:
        row = {"wacc_pct": w, "fair_value": [], "upside_pct": []}
        for g in growth_list:
            fair = _per_share(base, g / 100, w / 100, t, net_debt, shares)
            row["fair_value"].append(round(fair, 1))
            row["upside_pct"].append(round((fair / price - 1) * 100, 1))
        grid.append(row)

    mid_wacc = wacc_list[len(wacc_list) // 2]
    return {
        "symbol": symbol,
        "current_price": round(price, 2),
        "grid": {"growth_pct_columns": growth_list, "rows": grid},
        "market_implied_growth_pct": _implied_growth(price, base, mid_wacc / 100, t,
                                                     net_debt, shares),
        "implied_growth_at_wacc_pct": mid_wacc,
        "assumptions": {
            "projection_years": PROJECTION_YEARS,
            "growth_fades_linearly_to_terminal": True,
            "terminal_growth_pct": terminal,
            "base_fcf_cr": round(base, 0),
            "net_debt_cr": round(net_debt, 0),
            "debt_cr": None if debt is None else round(debt, 0),
            "cash_cr": None if cash is None else round(cash, 0),
            "balance_sheet_period": period,
            "shares_cr": round(shares / CRORE, 2),
            "sector": sector,
        },
        "fcf_history_cr": [{"year": p, "fcf": round(v, 0)} for p, v in history[-6:]],
        "warnings": warnings,
        "reading_guide": ("fair_value rows are discount rates, columns are starting growth. "
                          "market_implied_growth_pct is the growth the current price already "
                          "assumes — compare it with what the business has actually delivered. "
                          "Do not quote a single fair value."),
    }
