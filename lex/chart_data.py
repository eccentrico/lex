"""What a chart spec can ask for, and the series it turns into.

The model names sources; this module fetches the numbers. Nothing the model
types ever becomes a data point. A spec is {"series": [...], ...} where each
series is one of:

    {"source": "price", "symbol": "ITC"}                      daily close (stock or index)
    {"source": "fundamental", "symbol": "ITC",                reported figures from Screener
     "metric": "net_profit", "frequency": "annual", "periods": 6}

All series on one chart share a source and a unit, so a share price never lands
on the same axis as a profit figure; the error says what would work instead.
"""
import math
from dataclasses import dataclass
from datetime import date, datetime

from lex import charts
from lex.charts import ChartError

MAX_SERIES = 4

# metric -> (Screener row labels, unit, words). Banks label rows differently.
METRICS = {
    "revenue": (("Sales", "Revenue"), "₹ cr", "revenue"),
    "operating_profit": (("Operating Profit", "Financing Profit"), "₹ cr", "operating profit"),
    "operating_margin": (("OPM %", "Financing Margin %"), "%", "operating margin"),
    "net_profit": (("Net Profit",), "₹ cr", "net profit"),
    "eps": (("EPS in Rs",), "₹", "EPS"),
    "pre_tax_profit": (("Profit before tax",), "₹ cr", "pre-tax profit"),
    "tax_rate": (("Tax %",), "%", "tax rate"),
}
FREQUENCIES = {"annual": ("profit-loss", 6, 12), "quarterly": ("quarters", 8, 12)}   # section, default, max


@dataclass
class Series:
    name: str                 # "ITC", "ITC net profit"
    unit: str                 # "₹", "₹ cr", "%", "index (start = 100)"
    kind: str                 # "price" | "fundamental"
    x: list                   # price: datetimes; fundamental: period labels, oldest first
    y: list                   # floats, aligned with x (None = not reported)
    symbol: str = ""
    metric: str = ""
    frequency: str = ""
    raw_first: float | None = None   # price series: first close before rebasing


def period_label(period: str, frequency: str) -> str:
    """'Mar 2022' -> 'FY22' (annual, March year-end); 'Sep 2026' -> "Sep '26"."""
    try:
        d = datetime.strptime(period, "%b %Y")
    except ValueError:
        return period
    if frequency == "annual" and d.month == 3:
        return f"FY{d:%y}"
    return d.strftime("%b '%y")


def _period_date(period: str) -> datetime | None:
    try:
        return datetime.strptime(period, "%b %Y")
    except ValueError:
        return None


def fundamental_series(symbol, metric, frequency, periods, get_tables=None) -> Series:
    symbol = charts.check_symbol(symbol)
    if metric not in METRICS:
        raise ChartError(f"metric must be one of: {', '.join(METRICS)}")
    if frequency not in FREQUENCIES:
        raise ChartError("frequency must be annual or quarterly")
    section, default, most = FREQUENCIES[frequency]
    periods = default if periods is None else periods
    if not isinstance(periods, int) or isinstance(periods, bool) or not 2 <= periods <= most:
        raise ChartError(f"periods must be a whole number from 2 to {most} for {frequency} data")
    if get_tables is None:
        from services.indian_data.screener_tables import get_tables
    try:
        tables = get_tables(symbol)
    except Exception as e:
        raise ChartError(f"reported figures unavailable for {symbol}: {e}") from e
    table = (tables or {}).get(section)
    if not table:
        raise ChartError(f"no {frequency} figures for {symbol} (not covered, or the source "
                         "returned nothing)")
    labels, unit, words = METRICS[metric]
    row = next((table["rows"][lab] for lab in labels if lab in table["rows"]), None)
    if row is None:
        raise ChartError(f"{symbol} doesn't report {words} in this source")
    pairs = [(p, v) for p, v in zip(table["periods"], row)
             if _period_date(p) is not None]                       # drops the TTM column
    pairs = pairs[-periods:]
    if sum(v is not None for _, v in pairs) < 2:
        raise ChartError(f"fewer than 2 reported {frequency} values of {words} for {symbol}")
    return Series(name="", unit=unit, kind="fundamental", symbol=symbol, metric=metric,
                  frequency=frequency, x=[p for p, _ in pairs], y=[v for _, v in pairs])


def price_series(symbol, days, fetch=None, today=None) -> Series:
    symbol, _, shown = charts.load_closes(symbol, days, fetch, today)
    return Series(name=symbol, unit="₹", kind="price", symbol=symbol,
                  x=list(shown.index.to_pydatetime()), y=[float(v) for v in shown.values],
                  raw_first=float(shown.iloc[0]))


def rebase(series: Series, start: datetime) -> Series:
    """Start every line at 100 on a shared first date, so lines compare as returns."""
    pts = [(x, y) for x, y in zip(series.x, series.y) if x >= start]
    base = pts[0][1]
    return Series(name=series.name, unit="index (start = 100)", kind="price", symbol=series.symbol,
                  x=[x for x, _ in pts], y=[y / base * 100 for _, y in pts], raw_first=base)


def _names(series: list[Series]) -> None:
    if all(s.kind == "price" for s in series):
        for s in series:
            s.name = s.symbol
        return
    same_symbol = len({s.symbol for s in series}) == 1
    same_metric = len({s.metric for s in series}) == 1
    for s in series:
        words = METRICS[s.metric][2]
        s.name = words if same_symbol else s.symbol if same_metric else f"{s.symbol} {words}"


def build_series(args: dict, fetch_prices=None, get_tables=None, today: date | None = None):
    """Spec -> (series, notes). Raises ChartError with advice the model can act on."""
    specs = args.get("series")
    if not isinstance(specs, list) or not 1 <= len(specs) <= MAX_SERIES:
        raise ChartError(f"series must be a list of 1 to {MAX_SERIES} items")
    sources = {str(sp.get("source", "")).lower() if isinstance(sp, dict) else "" for sp in specs}
    if len(sources) != 1 or not sources <= {"price", "fundamental"}:
        raise ChartError("every series needs source 'price' or 'fundamental', and one chart "
                         "can't mix them (a price and a reported figure share no axis)")
    notes: list[str] = []
    if sources == {"price"}:
        days = charts.check_days(args.get("days", 365))
        series = [price_series(sp.get("symbol"), days, fetch_prices, today) for sp in specs]
        if len({s.symbol for s in series}) != len(series):
            raise ChartError("each price series needs a different symbol")
        if len(series) > 1 or args.get("rebase"):
            start = max(s.x[0] for s in series)
            series = [rebase(s, start) for s in series]
            if any(len(s.x) < 20 for s in series):
                raise ChartError("too few shared trading days between these symbols to compare")
            if len(specs) > 1:
                notes.append("prices are rebased to 100 at the first shared date so the lines "
                             "compare as returns")
    else:
        series = [fundamental_series(sp.get("symbol"), str(sp.get("metric", "")).lower(),
                                     str(sp.get("frequency", "annual")).lower(), sp.get("periods"),
                                     get_tables) for sp in specs]
        keys = [(s.symbol, s.metric) for s in series]
        if len(set(keys)) != len(keys):
            raise ChartError("the same symbol and metric appears twice")
        if len({s.frequency for s in series}) > 1:
            raise ChartError("all series must use the same frequency (annual or quarterly)")
        units = {s.unit for s in series}
        if len(units) > 1:
            raise ChartError("series mix units (" + "; ".join(sorted(f"{s.metric}: {s.unit}"
                             for s in series)) + "). Use one unit per chart: for example revenue, "
                             "operating_profit and net_profit are all ₹ cr; operating_margin and "
                             "tax_rate are %; eps is ₹")
    _names(series)
    return series, notes


def cagr_pct(first: float, last: float, years: float) -> float | None:
    if years <= 0 or first is None or last is None or first <= 0 or last <= 0:
        return None
    return round((math.pow(last / first, 1 / years) - 1) * 100, 1)
