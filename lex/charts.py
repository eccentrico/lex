"""Chart images for the phone channel.

Every chart is built from data this module fetches itself, never from numbers
the model supplies, so a picture can't show hallucinated figures. Titles and
the footer are generated from the fetched data too. Layout is for a phone
bubble: portrait 4:5, big type, thick lines, solid white background (iMessage
shows images over both light and dark bubbles).

Files go to one directory, `charts_dir()`; the bridge sends only files from it,
by bare file name, and deletes them after sending.
"""
import logging
import math
import re
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

from lex.paths import lex_home

logger = logging.getLogger(__name__)

MAX_POINTS_DAYS = (30, 1825)      # accepted `days` range for a price chart
MA_WINDOWS = (50, 200)
_STALE_AFTER_S = 24 * 3600
_FIG_INCHES = (5.4, 6.75)         # x 200 dpi = 1080 x 1350 px
_INK, _ORANGE, _PURPLE, _GREY = "#14233c", "#e08a00", "#7b3fa0", "#666666"
_BIG_MOVE_PCT = 10.0              # a one-day move this large is flagged, never drawn silently
_SWING_PCT = {"annual": 50.0, "quarterly": 100.0}   # period-on-period change worth a warning
_FRAME_PAD = 0.12                 # margin above/below the price range, as a share of it


class ChartError(Exception):
    """A chart that can't honestly be drawn; the message is for the model."""


def charts_dir() -> Path:
    path = lex_home() / "charts"
    path.mkdir(parents=True, exist_ok=True)
    return path


def prune(max_age_s: int = _STALE_AFTER_S) -> None:
    """Delete charts the bridge never picked up (e.g. it crashed mid-send)."""
    cutoff = time.time() - max_age_s
    for f in charts_dir().glob("*.png"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


_KITE_MAX_DAYS = 1900        # Kite refuses a daily request spanning more than 2000 days
_MAX_GAP_DAYS = 20           # a longer hole between two sessions means a chunk went missing


def _windows(start: date, end: date, size: int = _KITE_MAX_DAYS) -> list[tuple[date, date]]:
    """[start, end] split into consecutive, non-overlapping spans of at most `size` days."""
    out, lo = [], start
    while lo <= end:
        hi = min(lo + timedelta(days=size - 1), end)
        out.append((lo, hi))
        lo = hi + timedelta(days=1)
    return out


def _fetch_prices(symbol: str, start: date, end: date, get=None):
    """Daily bars for [start, end], fetched in Kite-sized chunks and joined."""
    if get is None:
        from services.kite_data import kite_data
        get = kite_data.get_historical_data
    import pandas as pd
    frames = []
    for lo, hi in reversed(_windows(start, end)):          # newest first
        part = get(symbol, lo.isoformat(), hi.isoformat(), interval="day")
        if part is None or len(part) == 0:
            if not frames:                                  # nothing for the latest span: no data at all
                return part
            break                                           # older span empty: listed after this date
        frames.append(part)
    df = pd.concat(reversed(frames))
    return df[~df.index.duplicated(keep="last")].sort_index()


def _pyplot():
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.dates as mdates
        import matplotlib.pyplot as plt
    except ImportError as e:
        raise ChartError("charts need matplotlib: pip install -e '.[charts]'") from e
    return plt, mdates


def _rupees(value: float) -> str:
    return f"₹{value:,.0f}" if abs(value) >= 1000 else f"₹{value:,.1f}"


def _date_ticks(first: date, last: date, short: bool, most: int = 5) -> list[date]:
    """Tick dates inside [first, last]: evenly spaced for a short window, else month
    starts at the smallest step (1, 2, 3, 6, 12, 24 ... months) that fits `most` ticks."""
    if short:
        step = max((last - first).days // (most - 1), 1)
        return [first + timedelta(days=step * i) for i in range(most) if first + timedelta(days=step * i) <= last]
    months = [date(first.year, first.month, 1)]
    while months[-1] <= last:
        m = months[-1]
        months.append(date(m.year + (m.month == 12), m.month % 12 + 1, 1))
    months = [m for m in months if first <= m <= last]
    step = 1
    while len(months[::step]) > most:
        step = step * 2 if step >= 12 else {1: 2, 2: 3, 3: 6, 6: 12}[step]
    return months[::step]


def _date_axis(ax, mdates, first: date, last: date, days: int) -> None:
    short = days <= 90
    picked = _date_ticks(first, last, short)
    ax.set_xticks([mdates.date2num(d) for d in picked])
    ax.set_xticklabels([
        d.strftime("%d %b" if short else "%b")
        + (d.strftime(" '%y") if not short and (d.month == 1 or i == 0 or days > 400) else "")
        for i, d in enumerate(picked)])


def _frame(p_lo: float, p_hi: float) -> tuple[float, float]:
    """The y-range: set by the price alone, so an average can never squash it."""
    span = (p_hi - p_lo) or max(p_hi * 0.01, 0.01)
    return p_lo - span * _FRAME_PAD, p_hi + span * _FRAME_PAD


def _spread(ys: list[float], gap: float) -> list[float]:
    """Nudge label heights apart (in axis fractions) so end labels never overlap."""
    order = sorted(range(len(ys)), key=lambda i: ys[i])
    out = list(ys)
    for a, b in zip(order, order[1:]):
        if out[b] - out[a] < gap:
            out[b] = out[a] + gap
    return out


def check_symbol(symbol) -> str:
    symbol = str(symbol or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9&_. -]{0,24}", symbol):
        raise ChartError("symbol must be a plain NSE symbol such as ITC")
    return symbol


def check_days(days) -> int:
    lo, hi = MAX_POINTS_DAYS
    if not isinstance(days, int) or isinstance(days, bool) or not lo <= days <= hi:
        raise ChartError(f"days must be a whole number between {lo} and {hi}")
    return days


def _clean_history(symbol: str, df):
    """Float OHLCV on a tz-naive index, or a ChartError for missing data or a hole in it."""
    if df is None or len(df) == 0 or "close" not in df.columns:
        raise ChartError(f"no price history for {symbol}: wrong symbol, or the data feed "
                         "returned nothing (see the log if the symbol is right)")
    df = df.copy()
    df.index = df.index.tz_localize(None) if getattr(df.index, "tz", None) else df.index
    df = df.astype({c: float for c in df.columns if c in ("open", "high", "low", "close", "volume")})
    df = df[df["close"].notna()]
    if len(df) > 1 and (df.index.to_series().diff().dt.days.max() or 0) > _MAX_GAP_DAYS:
        raise ChartError(f"price data for {symbol} has a gap longer than {_MAX_GAP_DAYS} days "
                         "(part of the history failed to load); not drawing a misleading line")
    return df


def load_closes(symbol, days, fetch=None, today: date | None = None, warmup: int = 0):
    """(symbol, all closes fetched, closes inside the last `days`) for one symbol.

    `warmup` extra sessions are fetched before the window (for moving averages).
    Raises ChartError for a bad symbol/window, missing data, a hole in the history,
    or too few sessions to draw.
    """
    symbol, days = check_symbol(symbol), check_days(days)
    fetch = fetch or _fetch_prices
    today = today or date.today()
    try:
        df = fetch(symbol, today - timedelta(days=days + int(warmup * 1.5)), today)
    except Exception as e:
        raise ChartError(f"price data unavailable for {symbol}: {e}") from e
    close = _clean_history(symbol, df)["close"]
    shown = close[close.index >= close.index.max() - timedelta(days=days)]
    if len(shown) < 20:
        raise ChartError(f"only {len(shown)} trading days of data for {symbol}; too few to chart")
    return symbol, close, shown


def parse_day(value, name: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError as e:
        raise ChartError(f"{name} must be a date like 2026-09-01") from e


def load_bars(symbol, start: date, end: date, warmup_days: int = 0, fetch=None):
    """(symbol, all OHLCV fetched, OHLCV inside [start, end]) for one symbol.

    `warmup_days` extra calendar days are fetched before `start` so indicators are
    valid from the first bar shown. Same refusals as load_closes.
    """
    symbol = check_symbol(symbol)
    fetch = fetch or _fetch_prices
    try:
        df = fetch(symbol, start - timedelta(days=warmup_days), end)
    except Exception as e:
        raise ChartError(f"price data unavailable for {symbol}: {e}") from e
    bars = _clean_history(symbol, df)
    shown = bars[(bars.index >= datetime.combine(start, datetime.min.time()))
                 & (bars.index < datetime.combine(end + timedelta(days=1), datetime.min.time()))]
    if len(shown) < 20:
        raise ChartError(f"only {len(shown)} trading days of data for {symbol} in that window; "
                         "too few to chart")
    return symbol, bars, shown


def render_price(symbol: str, days: int = 365, fetch=_fetch_prices, today: date | None = None) -> dict:
    """Close price with 50/200-day averages over the last `days`.

    The averages are computed on extra history before the window so they are
    aligned to the dates and start at the left edge, not 50 days in. Lines are
    labelled at their right end (no legend over the data). The price alone sets
    the frame: an average that leaves it runs off the edge (and loses its label,
    or isn't drawn at all if it never enters), and the summary reports its latest
    value as `averages_off_frame`. Returns {"file", "summary"}; `file` is a bare
    name inside charts_dir().
    """
    symbol, close, shown = load_closes(symbol, days, fetch, today, warmup=max(MA_WINDOWS))
    plt, mdates = _pyplot()
    today = today or date.today()
    p_lo, p_hi = float(shown.min()), float(shown.max())
    f_lo, f_hi = _frame(p_lo, p_hi)
    averages, off_frame = {}, {}
    for n in MA_WINDOWS:
        if len(close) < n:
            continue
        ma = close.rolling(n).mean()[shown.index].dropna()
        if len(ma) == 0:
            continue
        if ((ma >= f_lo) & (ma <= f_hi)).any():
            averages[n] = ma                      # at least part of it is on the chart
        if not f_lo <= float(ma.iloc[-1]) <= f_hi:
            off_frame[n] = round(float(ma.iloc[-1]), 2)
    first, last = float(shown.iloc[0]), float(shown.iloc[-1])
    change = round((last / first - 1) * 100, 1)   # one rounding, shared by title and summary
    label = f"{round(days / 365, 1):g}y" if days >= 365 else f"{days}d"
    moves = (shown.pct_change() * 100).dropna()
    big = [{"date": f"{d:%Y-%m-%d}", "change_pct": round(float(m), 2)}
           for d, m in moves.items() if abs(m) >= _BIG_MOVE_PCT]

    fig, ax = plt.subplots(figsize=_FIG_INCHES, dpi=200)
    try:
        thin = 1.0 if len(shown) <= 300 else 0.7 if len(shown) <= 800 else 0.55   # dense series need thinner lines
        styles = {50: (_ORANGE, 2.2 * thin), 200: (_PURPLE, 2.2 * thin)}
        ends = [(last, _rupees(last), _INK)]
        ax.plot(shown.index, shown.values, lw=3.4 * thin, color=_INK, solid_capstyle="round", zorder=3)
        ax.plot([shown.index[-1]], [last], "o", ms=9, color=_INK, zorder=4)
        for n, ma in averages.items():
            colour, width = styles[n]
            ax.plot(ma.index, ma.values, lw=width, color=colour, alpha=0.9, zorder=2)
            ends.append((float(ma.iloc[-1]), f"{n}d", colour))

        ax.set_ylim(f_lo, f_hi)
        x0, x1 = mdates.date2num(shown.index[0]), mdates.date2num(shown.index[-1])
        ax.set_xlim(x0 - (x1 - x0) * 0.02, x1 + (x1 - x0) * 0.16)   # room for the end labels

        ends = [e for e in ends if f_lo <= e[0] <= f_hi]             # no label for a line off the frame
        frac = [(e[0] - f_lo) / (f_hi - f_lo) for e in ends]
        for (value, text, colour), f in zip(ends, _spread(frac, 0.055)):
            ax.text(x1 + (x1 - x0) * 0.025, f_lo + f * (f_hi - f_lo), text, color=colour,
                    fontsize=13, fontweight="bold", va="center", ha="left")

        ax.set_title(f"{symbol}  {change:+.1f}% over {label}", fontsize=19, fontweight="bold", loc="left")
        ax.tick_params(labelsize=12)
        ax.grid(alpha=0.25)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        digits = 0 if (f_hi - f_lo) >= 10 else 1 if (f_hi - f_lo) >= 1 else 2   # no ".0" on whole-rupee ticks
        ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f"₹{v:,.{digits}f}"))
        _date_axis(ax, mdates, shown.index[0].date(), shown.index[-1].date(), days)
        fig.text(0.03, 0.012, f"Daily close · Kite · {today:%d %b %Y}", fontsize=10, color=_GREY)
        fig.tight_layout(rect=(0, 0.03, 1, 1))
        name = f"{re.sub('[^A-Z0-9]+', '_', symbol)}-{uuid.uuid4().hex[:10]}.png"
        prune()
        fig.savefig(charts_dir() / name, facecolor="white")
    finally:
        plt.close(fig)

    summary = {
        "symbol": symbol, "window": label, "trading_days": len(shown),
        "from": f"{shown.index[0]:%Y-%m-%d}", "to": f"{shown.index[-1]:%Y-%m-%d}",
        "first_close": round(first, 2), "last_close": round(last, 2),
        "change_pct": change,
        "high": round(p_hi, 2), "low": round(p_lo, 2),
        "moving_averages_drawn": [f"{n}-day" for n in averages],
        "last_vs_averages": {f"{n}-day": round(float(m.iloc[-1]), 2) for n, m in averages.items()},
    }
    notes = []
    if off_frame:
        summary["averages_off_frame"] = {f"{n}-day": v for n, v in off_frame.items()}
        notes.append("the price sets the chart's range, so an average outside it runs off the "
                     "edge or is not drawn; its latest value is in averages_off_frame")
    if len(close) < max(MA_WINDOWS):
        notes.append("history too short for the longer average; it is not drawn")
    if big:
        summary["large_one_day_moves"] = big
        notes.append(f"one-day move(s) of {_BIG_MOVE_PCT:.0f}%+ are in the data: mention them, "
                     "and say it could be a real event or an unadjusted split/bonus — don't assert which")
    if notes:
        summary["note"] = "; ".join(notes)
    return {"file": name, "summary": summary}


# --- multi-series charts: line and bar, from named sources (lex/chart_data.py) ---------

_PALETTE = (_INK, _ORANGE, "#14917e", "#c2185b")
_UNIT_WORDS = {"₹ cr": "₹ crore", "%": "%", "₹": "₹ per share"}


def _fmt(value, unit: str) -> str:
    if value is None:
        return ""
    if unit == "%":
        return f"{value:.1f}%"
    if unit == "₹":
        return f"₹{value:,.1f}"
    if unit.startswith("index"):
        return f"{value:.0f}"
    return f"{value:,.0f}"


def _title(series) -> str:
    syms = list(dict.fromkeys(s.symbol for s in series))
    if series[0].kind == "price":
        return " vs ".join(syms)
    from lex.chart_data import METRICS
    words = list(dict.fromkeys(METRICS[s.metric][2] for s in series))
    if len(series) == 1:
        return f"{syms[0]} {words[0]}"
    if len(words) == 1:
        return f"{' vs '.join(syms)} {words[0]}"
    if len(syms) == 1:
        return f"{syms[0]} {' vs '.join(words)}"
    return ", ".join(s.name for s in series)


def _start_figure(plt, title: str, subtitle: str, footer: str):
    fig, ax = plt.subplots(figsize=_FIG_INCHES, dpi=200)
    ax.set_title(title, fontsize=19 if len(title) <= 22 else 15, fontweight="bold", loc="left", pad=34)
    ax.text(0, 1.02, subtitle, transform=ax.transAxes, fontsize=11.5, color=_GREY, va="bottom")
    ax.grid(alpha=0.25)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.tick_params(labelsize=12)
    fig.text(0.03, 0.012, footer, fontsize=10, color=_GREY)
    return fig, ax


def _save(fig, plt, stem: str) -> str:
    name = f"{re.sub('[^A-Z0-9]+', '_', stem.upper())[:24] or 'CHART'}-{uuid.uuid4().hex[:10]}.png"
    prune()
    fig.savefig(charts_dir() / name, facecolor="white")
    plt.close(fig)
    return name


def _end_labels(ax, x_pos, items, f_lo, f_hi, size=12):
    """items: (y, text, colour). Spread vertically so labels never overlap."""
    frac = [(y - f_lo) / (f_hi - f_lo) for y, _, _ in items]
    for (_, text, colour), f in zip(items, _spread(frac, 0.06)):
        ax.text(x_pos, f_lo + f * (f_hi - f_lo), text, color=colour, fontsize=size,
                fontweight="bold", va="center", ha="left")


def _swings(name: str, labels, row, frequency: str) -> list[dict]:
    """Period-on-period jumps in a reported figure: often an exceptional gain or a
    demerger, not the business, so the model is told to say so and not assert which."""
    out, limit = [], _SWING_PCT[frequency]
    prev = None
    for lab, v in zip(labels, row):
        if v is not None and prev is not None and prev[1] > 0 and v > 0:
            pct = (v / prev[1] - 1) * 100
            if abs(pct) >= limit:
                out.append({"series": name, "period": lab, "change_pct": round(pct, 1)})
        if v is not None:
            prev = (lab, v)
    return out


def _big_moves(name: str, xs, ys) -> list[dict]:
    out = []
    for i in range(1, len(ys)):
        if ys[i - 1]:
            pct = (ys[i] / ys[i - 1] - 1) * 100
            if abs(pct) >= _BIG_MOVE_PCT:
                out.append({"series": name, "date": f"{xs[i]:%Y-%m-%d}", "change_pct": round(pct, 2)})
    return out


def _draw_price_lines(plt, mdates, series, days, today):
    n = len(series)
    thin = 1.0 if len(series[0].x) <= 300 else 0.7 if len(series[0].x) <= 800 else 0.55
    rebased = series[0].unit.startswith("index")
    label = f"{round(days / 365, 1):g}y" if days >= 365 else f"{days}d"
    fig, ax = _start_figure(
        plt, _title(series),
        f"{label}, daily close" + (", rebased to 100" if rebased else ""),
        f"Daily close · Kite · {today:%d %b %Y}")
    lo = min(min(s.y) for s in series)
    hi = max(max(s.y) for s in series)
    f_lo, f_hi = _frame(lo, hi)
    for s, colour in zip(series, _PALETTE):
        ax.plot(s.x, s.y, lw=3.2 * thin, color=colour, solid_capstyle="round", zorder=3)
        ax.plot([s.x[-1]], [s.y[-1]], "o", ms=8, color=colour, zorder=4)
    ax.set_ylim(f_lo, f_hi)
    x0 = min(mdates.date2num(s.x[0]) for s in series)
    x1 = max(mdates.date2num(s.x[-1]) for s in series)
    if rebased:      # only across the data: a line into the label area would strike through the labels
        ax.hlines(100, x0, x1, color=_GREY, lw=1.2, ls=(0, (4, 4)), zorder=1)
    ax.set_xlim(x0 - (x1 - x0) * 0.02, x1 + (x1 - x0) * (0.30 if n > 1 else 0.16))
    _end_labels(ax, x1 + (x1 - x0) * 0.025,
                [(s.y[-1], f"{s.name} {_fmt(s.y[-1], s.unit)}" if n > 1 else _fmt(s.y[-1], s.unit), c)
                 for s, c in zip(series, _PALETTE)], f_lo, f_hi)
    ax.yaxis.set_major_formatter(plt.FuncFormatter(
        lambda v, _: f"{v:.0f}" if rebased else f"₹{v:,.0f}"))
    _date_axis(ax, mdates, min(s.x[0] for s in series).date(), max(s.x[-1] for s in series).date(), days)
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    return fig


def _period_axis(series):
    """Union of the series' periods, oldest first: [(period, label)]."""
    from lex.chart_data import _period_date, period_label
    seen = {p for s in series for p in s.x}
    ordered = sorted(seen, key=lambda p: _period_date(p) or datetime.min)
    return [(p, period_label(p, series[0].frequency)) for p in ordered]


def _draw_figures(plt, series, kind, today):
    n = len(series)
    periods = _period_axis(series)
    labels = [lab for _, lab in periods]
    values = [[dict(zip(s.x, s.y)).get(p) for p, _ in periods] for s in series]
    unit = series[0].unit
    freq = series[0].frequency
    fig, ax = _start_figure(
        plt, _title(series),
        f"{_UNIT_WORDS.get(unit, unit)}, {freq}, {labels[0]}–{labels[-1]}",
        f"Consolidated · Screener · {today:%d %b %Y}")
    idx = list(range(len(periods)))
    allv = [v for row in values for v in row if v is not None]
    y_lo, y_hi = min(allv + [0.0]), max(allv + [0.0])
    span = (y_hi - y_lo) or 1.0
    if kind == "bar":
        width = 0.8 / n
        for k, (row, colour) in enumerate(zip(values, _PALETTE)):
            xs = [i - 0.4 + width * (k + 0.5) for i in idx]
            heights = [v if v is not None else 0 for v in row]
            bars = ax.bar(xs, heights, width * 0.92, color=colour, zorder=3, label=series[k].name)
            if len(periods) * n <= 8:
                for rect, v in zip(bars, row):
                    if v is not None:
                        ax.text(rect.get_x() + rect.get_width() / 2,
                                v + (span * 0.015 if v >= 0 else -span * 0.015),
                                _fmt(v, unit), ha="center", va="bottom" if v >= 0 else "top",
                                fontsize=11, fontweight="bold", color=colour)
        ax.set_ylim(y_lo - (span * 0.1 if y_lo < 0 else 0), y_hi + span * 0.12)
        ax.set_xlim(-0.6, len(periods) - 0.4)
    else:
        for k, (row, colour) in enumerate(zip(values, _PALETTE)):
            pts = [(i, v) for i, v in zip(idx, row) if v is not None]
            ax.plot([i for i, _ in pts], [v for _, v in pts], lw=3.2, color=colour,
                    marker="o", ms=8, zorder=3, label=series[k].name)
        ax.set_ylim(y_lo - span * 0.1, y_hi + span * 0.12)
        ax.set_xlim(-0.4, len(periods) - 1 + (0.3 if n == 1 else 0.9))
        ends = []
        for row, s, colour in zip(values, series, _PALETTE):
            last = next((v for v in reversed(row) if v is not None), None)
            if last is not None:
                ends.append((last, _fmt(last, unit) if n == 1 else f"{s.name} {_fmt(last, unit)}", colour))
        lo_y, hi_y = ax.get_ylim()
        _end_labels(ax, len(periods) - 1 + 0.15, ends, lo_y, hi_y)
    if y_lo < 0:
        ax.axhline(0, color=_GREY, lw=1.2, zorder=2)
    keep = max(1, math.ceil(len(periods) / 6))                      # thin labels, always keep the latest
    shown = [i for i in idx if (len(idx) - 1 - i) % keep == 0]
    ax.set_xticks(shown)
    ax.set_xticklabels([labels[i] for i in shown])
    ax.yaxis.set_major_formatter(plt.FuncFormatter(
        lambda v, _: f"{v:.0f}%" if unit == "%" else f"₹{v:,.0f}" if unit == "₹" else f"{v:,.0f}"))
    if n > 1 and kind == "bar":
        ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.09), ncol=n, frameon=False, fontsize=12)
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    return fig, labels, values


def render_spec(args: dict, fetch_prices=None, get_tables=None, today: date | None = None) -> dict:
    """Line or bar chart of one or more series the tool fetches itself.

    Returns {"file", "summary"} like render_price. `args`: kind (line|bar),
    series [...], days / rebase (price series). See lex/chart_data.py.
    """
    from lex import chart_data
    kind = str(args.get("kind", "")).strip().lower()
    if kind not in ("line", "bar"):
        raise ChartError("kind must be price, line or bar")
    series, notes = chart_data.build_series(args, fetch_prices, get_tables, today)
    if kind == "bar" and series[0].kind != "fundamental":
        raise ChartError("bar charts are for reported figures (source fundamental); "
                         "use kind line for prices")
    plt, mdates = _pyplot()
    today = today or date.today()
    summary: dict = {"kind": kind, "series": []}
    if series[0].kind == "price":
        days = args.get("days", 365)
        fig = _draw_price_lines(plt, mdates, series, days, today)
        big = []
        for s in series:
            change = round(s.y[-1] / s.y[0] * 100 - 100, 1)
            entry = {"name": s.name, "change_pct": change,
                     "last_close": round((s.raw_first or s.y[0]) * s.y[-1] / s.y[0], 2)}
            summary["series"].append(entry)
            big += _big_moves(s.name, s.x, s.y)
        summary.update(window=f"{days}d", **{"from": f"{series[0].x[0]:%Y-%m-%d}",
                                             "to": f"{series[0].x[-1]:%Y-%m-%d}"})
        if len(series) == 2:
            a, b = summary["series"]
            summary["gap_pct_points"] = {"leader": a["name"] if a["change_pct"] >= b["change_pct"] else b["name"],
                                         "points": round(abs(a["change_pct"] - b["change_pct"]), 1)}
        if big:
            summary["large_one_day_moves"] = big
            notes.append(f"one-day move(s) of {_BIG_MOVE_PCT:.0f}%+ are in the data: mention them, and "
                         "say it could be a real event or an unadjusted split/bonus — don't assert which")
    else:
        fig, labels, values = _draw_figures(plt, series, kind, today)
        swings = []
        for s, row in zip(series, values):
            swings += _swings(s.name, labels, row, s.frequency) if s.unit != "%" else []
        for s, row in zip(series, values):
            got = [(lab, v) for lab, v in zip(labels, row) if v is not None]
            first, last = got[0][1], got[-1][1]
            entry = {"name": s.name, "unit": s.unit, "values": {lab: round(v, 2) for lab, v in got}}
            if s.unit != "%" and first:
                entry["change_pct"] = round((last / first - 1) * 100, 1) if first > 0 else None
            if s.frequency == "annual" and s.unit != "%":
                entry["cagr_pct"] = chart_data.cagr_pct(first, last, len(got) - 1)
            summary["series"].append(entry)
        summary.update(frequency=series[0].frequency, periods=[labels[0], labels[-1]],
                       basis="consolidated, from Screener")
        if swings:
            summary["unusual_swings"] = swings
            notes.append("a reported figure jumped sharply between periods: say which period and by "
                         "how much, and that one-offs (exceptional gains, demergers, write-offs) "
                         "can cause it; don't assert the cause")
        if any(v is None for row in values for v in row):
            notes.append("some periods are not reported for every series; they are gaps in the picture")
    if notes:
        summary["note"] = "; ".join(notes)
    stem = "-".join(dict.fromkeys(s.symbol for s in series))
    name = _save(fig, plt, f"{stem}_{kind}")
    return {"file": name, "summary": summary}
