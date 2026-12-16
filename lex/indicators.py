"""Technical indicators for charts, with a catalog generated from TA-Lib's metadata.

Nothing here is hand-written per indicator. TA-Lib describes every function (its
group, input columns, typed parameters with defaults, and output names with line
styles), and `catalog()` turns that into the whitelist the chart tool may use. The
model names an indicator and parameters; it never supplies data and can never call
anything outside the catalog.

What the metadata can't say is kept in the small tables below, each with its reason:
what is excluded, what draws on the price panel, what the parameter words mean, and
which names people use. `facts` reports what a reader would quote (generic for every
indicator, plus the few that are read specially), so the model never does rolling
arithmetic itself.
"""
import difflib
import logging
import math
from dataclasses import dataclass, field

import pandas as pd

from lex.charts import ChartError

logger = logging.getLogger(__name__)

OHLCV = ("open", "high", "low", "close", "volume")
MAX_OVERLAYS = 3        # drawn on the price panel
MAX_PANELS = 2          # sub-panels under it: all a phone image can hold legibly

SKIP_GROUPS = {"Math Operators", "Math Transform", "Pattern Recognition"}   # not indicators / per-bar events
DENY = {
    "ZIGZAG": "looks at future bars, so it would draw hindsight",
    "SAREXT": "signed output; use SAR",
    "BETA": "needs a second series to compare against",
    "CORREL": "needs a second series to compare against",
    "HA": "Heikin-Ashi needs candlesticks, which aren't offered yet",
}
OVERLAY_GROUPS = {"Overlap Studies", "Price Transform"}
OVERLAY_EXTRA = {"VWAP", "LINEARREG", "TSF", "MEDIAN"}   # price-scale lines filed under other groups
PANEL_OVERRIDE = {"AVGDEV"}                              # filed under Price Transform but is a small spread, not a price
GUIDES = {"RSI": (30, 70), "STOCH": (20, 80), "STOCHF": (20, 80), "STOCHRSI": (20, 80),
          "MFI": (20, 80), "WILLR": (-80, -20), "CCI": (-100, 100)}   # reference lines on oscillators
MATYPES = {"sma": 0, "ema": 1, "wma": 2, "dema": 3, "tema": 4, "trima": 5, "kama": 6, "mama": 7, "t3": 8}
ALIASES = {
    "bollinger": "BBANDS", "bollinger bands": "BBANDS", "bollinger band": "BBANDS", "bb": "BBANDS",
    "boll": "BBANDS", "bbands": "BBANDS",
    "sma": "SMA", "simple moving average": "SMA", "dma": "SMA", "moving average": "SMA", "ma": "SMA",
    "ema": "EMA", "exponential moving average": "EMA",
    "macd": "MACD", "rsi": "RSI", "relative strength index": "RSI",
    "stochastic": "STOCH", "stochastic oscillator": "STOCH", "stoch": "STOCH",
    "stochastic rsi": "STOCHRSI", "stochrsi": "STOCHRSI",
    "atr": "ATR", "average true range": "ATR", "adx": "ADX", "average directional index": "ADX",
    "cci": "CCI", "commodity channel index": "CCI", "mfi": "MFI", "money flow index": "MFI",
    "obv": "OBV", "on balance volume": "OBV", "williams r": "WILLR", "williams %r": "WILLR",
    "parabolic sar": "SAR", "psar": "SAR", "roc": "ROC", "rate of change": "ROC", "momentum": "MOM",
    "keltner": "KC", "keltner channel": "KC", "keltner channels": "KC",
    "donchian": "DONCHIAN", "donchian channel": "DONCHIAN", "donchian channels": "DONCHIAN",
    "ichimoku": "ICHIMOKU", "ichimoku cloud": "ICHIMOKU", "supertrend": "SUPERTREND",
    "vwap": "VWAP", "hull moving average": "HMA", "hma": "HMA", "vwma": "VWMA",
}
PARAM_ALIASES = {"period": "timeperiod", "periods": "timeperiod", "window": "timeperiod",
                 "length": "timeperiod"}
BBANDS_WIDTH_WORDS = {"std", "stddev", "deviation", "deviations", "sigma", "k", "nbdev"}   # sets both bands


@dataclass
class Output:
    name: str
    style: str          # line | dashed | histogram | upper | lower
    signed: bool        # can go negative: draw a zero line


@dataclass
class Spec:
    name: str
    title: str
    group: str
    inputs: list
    params: dict        # parameter -> default
    outputs: list = field(default_factory=list)
    placement: str = "panel"      # overlay (on the price) | panel (under it)


def _talib():
    try:
        import talib
        from talib import abstract
    except ImportError as e:
        raise ChartError("indicators need TA-Lib: pip install -e '.[charts]'") from e
    return talib, abstract


def _flat(names) -> list:
    out = []
    for v in names.values():
        out += v if isinstance(v, list) else [v]
    return out


_CATALOG: dict | None = None


def catalog() -> dict:
    """name -> Spec for every usable TA-Lib function, built from its metadata."""
    global _CATALOG
    if _CATALOG is not None:
        return _CATALOG
    talib, abstract = _talib()
    cat = {}
    for name in talib.get_functions():
        info = abstract.Function(name).info
        cols = _flat(info["input_names"])
        if name in DENY or info["group"] in SKIP_GROUPS or not set(cols) <= set(OHLCV):
            continue
        outs = []
        for o in info["output_names"]:
            flags = " ".join(info["output_flags"][o]).lower()
            style = ("histogram" if "histogram" in flags else "dashed" if "dashed" in flags
                     else "upper" if "upper limit" in flags else "lower" if "lower limit" in flags else "line")
            outs.append(Output(o, style, "negative" in flags))
        overlay = (info["group"] in OVERLAY_GROUPS or name in OVERLAY_EXTRA) and name not in PANEL_OVERRIDE
        cat[name] = Spec(name, info["display_name"], info["group"], cols, dict(info["parameters"]),
                         outs, "overlay" if overlay else "panel")
    _CATALOG = cat
    return cat


def version() -> str:
    return _talib()[0].__version__


def resolve(name) -> Spec:
    """The Spec for a name or alias, or a ChartError that suggests what to use instead."""
    cat = catalog()
    key = " ".join(str(name or "").lower().replace("_", " ").split())
    code = key.upper().replace(" ", "_")
    if code in cat:
        return cat[code]
    if key.replace(" ", "") in ALIASES and ALIASES[key.replace(" ", "")] in cat:        # "stoch rsi"
        return cat[ALIASES[key.replace(" ", "")]]
    if code.replace("_", "") in cat:
        return cat[code.replace("_", "")]
    if key in ALIASES and ALIASES[key] in cat:
        return cat[ALIASES[key]]
    for spec in cat.values():                                    # "Relative Strength Index"
        if spec.title.lower() == key:
            return spec
    if code in DENY:
        raise ChartError(f"{code} isn't offered: {DENY[code]}")
    logger.info("chart: unsupported indicator requested: %r", str(name)[:40])      # names only, never user text
    pool = {**{n: n for n in cat}, **{a: v for a, v in ALIASES.items()},
            **{s.title.lower(): s.name for s in cat.values()}}
    near = []
    for m in difflib.get_close_matches(key, list(pool), n=6, cutoff=0.55):
        if pool[m] in cat and pool[m] not in near:
            near.append(pool[m])
    hint = f" Closest: {', '.join(near[:4])}." if near else ""
    raise ChartError(f"unknown indicator '{str(name)[:40]}'.{hint} Use chart_catalog to search the "
                     "available indicators; common ones: SMA, EMA, BBANDS, RSI, MACD, STOCH, ADX, ATR, OBV")


def search(query: str = "", limit: int = 8) -> list[Spec]:
    """Indicators matching a word: name, alias, title or group. Empty query -> the common ones."""
    cat = catalog()
    q = " ".join(str(query or "").lower().split())
    if not q:
        return [cat[n] for n in ("SMA", "EMA", "BBANDS", "RSI", "MACD", "STOCH", "ADX", "ATR", "OBV",
                                 "CCI", "MFI", "VWAP", "SUPERTREND", "ICHIMOKU") if n in cat][:limit]
    scored = []
    for spec in cat.values():
        hay = f"{spec.name.lower()} {spec.title.lower()} {spec.group.lower()}"
        aliases = [a for a, v in ALIASES.items() if v == spec.name]
        score = (3 if q == spec.name.lower() or q in aliases else
                 2 if q in spec.title.lower() or any(q in a for a in aliases) else
                 1 if q in hay else 0)
        if not score:
            score = 0.5 if difflib.get_close_matches(q, [spec.name.lower(), spec.title.lower()], 1, 0.7) else 0
        if score:
            scored.append((score, spec.name, spec))
    return [s for _, _, s in sorted(scored, key=lambda t: (-t[0], t[1]))][:limit]


def _number(value, key):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ChartError(f"{key} must be a finite number")
    return value


def check_params(spec: Spec, given: dict | None) -> dict:
    """Defaults overlaid with the caller's values, each checked against its type and bounds."""
    out = dict(spec.params)
    if given is not None and not isinstance(given, dict):
        raise ChartError('params must be an object like {"period": 14}')
    for raw_key, value in (given or {}).items():
        key = PARAM_ALIASES.get(str(raw_key).lower(), str(raw_key).lower())
        if spec.name == "BBANDS" and key in BBANDS_WIDTH_WORDS:
            value = _number(value, key)
            if not 0 < value <= 10:
                raise ChartError("band width must be between 0 and 10 standard deviations")
            out["nbdevup"] = out["nbdevdn"] = float(value)
            continue
        if key not in out:
            raise ChartError(f"{spec.name} has no parameter '{raw_key}' (it has: {', '.join(out)})")
        if key.endswith("matype"):
            code = MATYPES.get(str(value).lower()) if isinstance(value, str) else value
            if code not in MATYPES.values():
                raise ChartError(f"{key} must be one of: {', '.join(MATYPES)}")
            out[key] = int(code)
        elif isinstance(spec.params[key], int):
            v = _number(value, key)
            if v != int(v) or not 1 <= v <= 500:
                raise ChartError(f"{key} must be a whole number from 1 to 500")
            out[key] = int(v)
        else:
            v = _number(value, key)
            if not 0 <= v <= 100:
                raise ChartError(f"{key} must be between 0 and 100")
            out[key] = float(v)
    return out


def lookback(spec: Spec, params: dict) -> int:
    _, abstract = _talib()
    fn = abstract.Function(spec.name)
    fn.parameters = params
    return int(fn.lookback)


def compute(spec: Spec, bars: pd.DataFrame, params: dict) -> pd.DataFrame:
    """The indicator's outputs, one column each, indexed like `bars`."""
    _, abstract = _talib()
    missing = [c for c in spec.inputs if c not in bars.columns]
    if missing:
        raise ChartError(f"{spec.name} needs {', '.join(missing)} data, which isn't available here")
    if "volume" in spec.inputs and not (bars["volume"].fillna(0) > 0).any():
        raise ChartError(f"{spec.name} needs traded volume, and this symbol has none (indices don't trade "
                         "as such); use a price-only indicator, or the index's ETF")
    fn = abstract.Function(spec.name)
    try:
        fn.parameters = params
        res = fn({c: bars[c].astype(float).to_numpy() for c in OHLCV if c in bars.columns})
    except Exception as e:
        raise ChartError(f"{spec.name} rejected those parameters: {e}") from e
    res = res if isinstance(res, list) else [res]
    return pd.DataFrame({o.name: r for o, r in zip(spec.outputs, res)}, index=bars.index)


def on_price_scale(values: pd.Series, price_median: float) -> bool:
    """An overlay output must live on the price's scale, or it would wreck the axis
    (SuperTrend's +1/-1 direction, for one)."""
    v = values.dropna()
    return len(v) > 0 and 0.5 * price_median <= abs(float(v.median())) <= 2 * price_median


def label(spec: Spec, params: dict) -> str:
    if spec.name == "BBANDS":
        return f"Bollinger ({params['timeperiod']}, {params['nbdevup']:g}σ)"
    nums = [params[k] for k in spec.params if "period" in k and isinstance(params[k], int)]
    return f"{spec.name} {'/'.join(str(n) for n in nums)}".strip()


def _r(x, n=2):
    return None if x is None or not math.isfinite(float(x)) else round(float(x), n)


def facts(spec: Spec, params: dict, out: pd.DataFrame, close: pd.Series, start) -> dict:
    """Figures a reader would quote. Generic for any indicator; a few have a reading of their own."""
    w = out[out.index >= start]
    f = {"indicator": label(spec, params), "outputs": {}}
    for c in w.columns:
        s = w[c].dropna()
        if len(s):
            f["outputs"][c] = {"last": _r(s.iloc[-1]), "low": _r(s.min()), "high": _r(s.max()),
                               "percentile_of_window": round(float((s < s.iloc[-1]).mean() * 100)),
                               "change_over_5_bars": _r(s.iloc[-1] - s.iloc[-6]) if len(s) > 5 else None}
    cl = close[w.index]
    if spec.name == "BBANDS" and len(w.dropna()):
        u, m, lo = w["upperband"], w["middleband"], w["lowerband"]
        bw = ((u - lo) / m * 100).dropna()
        f["reading"] = {
            "percent_b": _r(((cl - lo) / (u - lo)).iloc[-1]),
            "bandwidth_pct": _r(bw.iloc[-1], 1),
            "bandwidth_percentile_of_window": round(float((bw < bw.iloc[-1]).mean() * 100)),
            "squeeze": bool((bw < bw.iloc[-1]).mean() <= 0.10),
            "closes_outside_bands": int(((cl > u) | (cl < lo)).sum()),
            "note": "percent_b: 0 = on the lower band, 1 = on the upper band; <0 or >1 = outside"}
    elif spec.name == "RSI" and len(w["real"].dropna()):
        r = w["real"].dropna()
        f["reading"] = {"days_above_70": int((r > 70).sum()), "days_below_30": int((r < 30).sum())}
    elif spec.name == "MACD" and len(w["macd"].dropna()):
        d = (w["macd"] - w["macdsignal"]).dropna()
        sgn = d.map(lambda x: 1 if x > 0 else -1 if x < 0 else 0)
        flips = d.index[(sgn != sgn.shift()) & sgn.shift().notna()]
        if len(flips):
            f["reading"] = {"last_cross": f"{flips[-1]:%Y-%m-%d}",
                            "direction": "bullish (MACD above signal)" if d[flips[-1]] > 0
                            else "bearish (MACD below signal)"}
    return f
