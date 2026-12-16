"""Technical-analysis chart: price with indicators drawn over it and under it.

The model names a symbol, a time window and indicators (see lex/indicators.py for
the generated catalog). This module fetches the bars, computes every indicator
itself, draws one phone-shaped image, and returns the figures a reader would quote
so the model never does rolling arithmetic. Overlays (bands, averages) share the
price panel; oscillators get sub-panels beneath it. Window: `days` back from `end`
(default today), or an explicit `start` (and optional `end`).
"""
import textwrap
from datetime import date, datetime, timedelta

import numpy as np

from lex import charts, indicators
from lex.charts import ChartError

MAX_INDICATORS = 4
DEFAULT_DAYS = 180
_OVERLAY_COLOURS = (charts._ORANGE, "#14917e", "#c2185b", charts._PURPLE, "#2f6fd0", "#8a6d1d", "#d4492e", "#5b6b7a")
_PANEL_COLOURS = (charts._INK, charts._ORANGE, "#14917e", "#c2185b")
_BAND = "#6f8fbf"


def _window(args: dict, today: date) -> tuple[date, date]:
    end = charts.parse_day(args["end"], "end") if args.get("end") else today
    if end > today:
        raise ChartError("end is in the future")
    if args.get("start"):
        if args.get("days"):
            raise ChartError("give either days or start, not both")
        start = charts.parse_day(args["start"], "start")
    else:
        start = end - timedelta(days=charts.check_days(args.get("days", DEFAULT_DAYS)))
    lo, hi = charts.MAX_POINTS_DAYS
    if not lo <= (end - start).days <= hi:
        raise ChartError(f"the window must span {lo} to {hi} days (start {start}, end {end})")
    return start, end


def _requests(args: dict) -> list[tuple]:
    """[(Spec, params)] from the model's indicator list, validated and counted."""
    raw = args.get("indicators")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_INDICATORS:
        raise ChartError(f"indicators must be a list of 1 to {MAX_INDICATORS} items")
    out = []
    for item in raw:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict) or "name" not in item:
            raise ChartError("each indicator needs a name, e.g. {\"name\": \"RSI\"}")
        spec = indicators.resolve(item["name"])
        params = indicators.check_params(spec, item.get("params"))
        if (spec.name, params) in out:
            raise ChartError(f"{indicators.label(spec, params)} is listed twice; ask for it once")
        out.append((spec.name, params))
    out = [(indicators.catalog()[n], p) for n, p in out]
    overlays = sum(s.placement == "overlay" for s, _ in out)
    panels = len(out) - overlays
    if overlays > indicators.MAX_OVERLAYS or panels > indicators.MAX_PANELS:
        raise ChartError(f"a phone image holds at most {indicators.MAX_OVERLAYS} overlays on the price "
                         f"and {indicators.MAX_PANELS} panels under it (you asked for {overlays} and "
                         f"{panels}); drop some and ask for them in a second chart")
    return out


def _price(v: float) -> str:
    return f"₹{v:,.2f}" if abs(v) < 10 else f"₹{v:,.1f}"       # a ₹1.27 stock is not "₹1.3"


def _compact(v: float) -> str:
    a = abs(v)
    if a >= 1e7:
        return f"{v / 1e7:.1f}Cr"
    if a >= 1e5:
        return f"{v / 1e5:.1f}L"
    if a >= 1e3:
        return f"{v / 1e3:.1f}K"
    return f"{v:.0f}" if a >= 10 or v == 0 else f"{v:.2f}"


def render_technical(args: dict, fetch=None, today: date | None = None) -> dict:
    today = today or date.today()
    symbol = charts.check_symbol(args.get("symbol"))
    start, end = _window(args, today)
    wanted = _requests(args)
    warm = max(indicators.lookback(spec, params) for spec, params in wanted)
    symbol, bars, shown = charts.load_bars(symbol, start, end, warmup_days=int(warm * 1.6) + 10, fetch=fetch)

    computed = []
    for spec, params in wanted:
        out = indicators.compute(spec, bars, params)
        win = out.loc[shown.index]
        if not win.notna().any().any() or win.notna().sum().max() < 5:
            raise ChartError(f"{indicators.label(spec, params)} needs {indicators.lookback(spec, params)} "
                             f"bars of history and there isn't enough for this stock")
        computed.append((spec, params, out))

    plt, mdates = charts._pyplot()
    close = shown["close"]
    px = float(close.median())
    overlays = [c for c in computed if c[0].placement == "overlay"]
    panels = [c for c in computed if c[0].placement == "panel"]
    dropped, legend, used = [], [], 0
    thin = 1.0 if len(shown) <= 300 else 0.7 if len(shown) <= 800 else 0.55

    heights = [3.4] + [1.15] * len(panels)
    fig, axes = plt.subplots(len(heights), 1, figsize=charts._FIG_INCHES, dpi=200, sharex=True,
                             gridspec_kw={"height_ratios": heights, "hspace": 0.14})
    axes = np.atleast_1d(axes)
    ax = axes[0]
    ax.plot(shown.index, close.values, lw=2.6 * thin, color=charts._INK, zorder=4, solid_capstyle="round")
    ax.plot([shown.index[-1]], [float(close.iloc[-1])], "o", ms=7, color=charts._INK, zorder=5)

    lo, hi = float(close.min()), float(close.max())
    end_labels = []
    for k, (spec, params, out) in enumerate(overlays):
        win = out.loc[shown.index]
        drawn = []
        usable = [o for o in spec.outputs if indicators.on_price_scale(win[o.name], px)]
        multi = sum(1 for o in usable if o.style not in ("upper", "lower")) > 1     # after the scale check
        tag = indicators.label(spec, params)
        in_legend = multi or len(tag) > 9          # too long for the right margin
        for i, o in enumerate(spec.outputs):
            if not indicators.on_price_scale(win[o.name], px):
                dropped.append(f"{spec.name}.{o.name}")
                continue
            s = win[o.name]
            if o.style in ("upper", "lower"):
                ax.plot(s.index, s.values, lw=1.4, color=_BAND, zorder=3)
            else:
                colour = _OVERLAY_COLOURS[used % len(_OVERLAY_COLOURS)]
                used += 1
                (line,) = ax.plot(s.index, s.values, lw=1.9 * thin, zorder=3, color=colour,
                                  ls="--" if o.style == "dashed" else "-")
                if in_legend:
                    legend.append((line, f"{tag}: {o.name}" if multi else tag))
            lo, hi = min(lo, float(s.min())), max(hi, float(s.max()))
            drawn.append(o)
        bands = [o.name for o in drawn if o.style in ("upper", "lower")]
        if len(bands) == 2:
            ax.fill_between(win.index, win[bands[0]], win[bands[1]], color=_BAND, alpha=0.10, zorder=1)
        lines = [o for o in drawn if o.style not in ("upper", "lower")]
        if len(drawn) == 1 and lines and not in_legend:
            end_labels.append((float(win[lines[0].name].dropna().iloc[-1]), tag, colour))
    if legend:
        ax.legend(handles=[h for h, _ in legend], labels=[t for _, t in legend], loc="upper left",
                  fontsize=8.5, frameon=True, framealpha=0.85, edgecolor="none")
    pad = (hi - lo) * 0.06 or max(abs(hi) * 0.01, 0.01)        # a flat price still needs a frame
    f_lo, f_hi = lo - pad, hi + pad
    ax.set_ylim(f_lo, f_hi)
    digits = 0 if (f_hi - f_lo) >= 10 else 1 if (f_hi - f_lo) >= 1 else 2
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f"₹{v:,.{digits}f}"))
    x0, x1 = mdates.date2num(shown.index[0]), mdates.date2num(shown.index[-1])
    end_labels.append((float(close.iloc[-1]), _price(float(close.iloc[-1])), charts._INK))
    room = min(0.02 + 0.03 * max(len(t) for _, t, _ in end_labels), 0.36)       # as wide as the longest label
    ax.set_xlim(x0 - (x1 - x0) * 0.02, x1 + (x1 - x0) * room)
    inside = [e for e in end_labels if f_lo <= e[0] <= f_hi]
    charts._end_labels(ax, x1 + (x1 - x0) * 0.025, inside, f_lo, f_hi, size=11)

    for a, (spec, params, out) in zip(axes[1:], panels):
        win = out.loc[shown.index]
        for i, o in enumerate(spec.outputs):
            s = win[o.name]
            if o.style == "histogram":
                a.bar(s.index, s.values, width=0.8, zorder=2,
                      color=np.where(np.nan_to_num(s.values) >= 0, "#14917e", "#c2185b"))
            else:
                a.plot(s.index, s.values, lw=1.9 * thin, color=_PANEL_COLOURS[i % 4], zorder=3,
                       ls="--" if o.style == "dashed" else "-")
        vals = np.concatenate([win[o.name].dropna().to_numpy() for o in spec.outputs])
        if len(vals) and vals.min() < 0 < vals.max():
            a.axhline(0, color=charts._GREY, lw=1, zorder=1)
        for g in indicators.GUIDES.get(spec.name, ()):
            a.axhline(g, color=charts._GREY, lw=1, ls=(0, (4, 4)), zorder=1)
        a.text(0.0, 1.03, indicators.label(spec, params), transform=a.transAxes, fontsize=10.5,
               color=charts._GREY, va="bottom")
        a.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: _compact(v)))
    for a in axes:
        a.grid(alpha=0.25)
        a.tick_params(labelsize=10)
        for side in ("top", "right"):
            a.spines[side].set_visible(False)
    charts._date_axis(axes[-1], mdates, shown.index[0].date(), shown.index[-1].date(),
                      (shown.index[-1] - shown.index[0]).days)

    labels = [indicators.label(spec, params) for spec, params, _ in computed]
    sub = textwrap.fill("  ·  ".join(labels), 58)
    top = 0.835 if "\n" in sub else 0.862
    fig.text(0.04, 0.975, symbol, fontsize=19, fontweight="bold", va="top")
    fig.text(0.04, 0.932, f"{shown.index[0]:%d %b %Y} – {shown.index[-1]:%d %b %Y}, daily", fontsize=10.5,
             color=charts._GREY, va="top")
    fig.text(0.04, 0.905, sub, fontsize=9.5, color=charts._GREY, va="top", linespacing=1.4)
    fig.text(0.03, 0.012, f"Daily · Kite · TA-Lib {indicators.version()} · {today:%d %b %Y}", fontsize=9,
             color=charts._GREY)
    fig.subplots_adjust(left=0.16, right=0.97, top=top, bottom=0.075)
    name = charts._save(fig, plt, f"{symbol}_{'_'.join(s.name for s, _, _ in computed)}")

    first, last = float(close.iloc[0]), float(close.iloc[-1])
    summary = {
        "symbol": symbol, "chart": "price line with indicators",
        "from": f"{shown.index[0]:%Y-%m-%d}", "to": f"{shown.index[-1]:%Y-%m-%d}",
        "trading_days": len(shown), "last_close": round(last, 2),
        "change_pct": round((last / first - 1) * 100, 1),
        "high": round(float(close.max()), 2), "low": round(float(close.min()), 2),
        "indicators": [indicators.facts(spec, params, out, bars["close"], shown.index[0])
                       for spec, params, out in computed],
    }
    notes = []
    if dropped:
        summary["outputs_not_drawn"] = dropped
        notes.append("some outputs aren't on the price scale and were left off the price panel: "
                     + ", ".join(dropped))
    big = charts._big_moves(symbol, shown.index, close.values)
    if big:
        summary["large_one_day_moves"] = big
        notes.append(f"one-day move(s) of {charts._BIG_MOVE_PCT:.0f}%+ are in the data: mention them, and "
                     "say it could be a real event or an unadjusted split/bonus — don't assert which")
    notes.append("indicator readings describe the past; they are not buy or sell signals")
    summary["note"] = "; ".join(notes)
    return {"file": name, "summary": summary}
