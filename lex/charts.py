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
import re
import time
import uuid
from datetime import date, timedelta
from pathlib import Path

from lex.paths import lex_home

logger = logging.getLogger(__name__)

MAX_POINTS_DAYS = (30, 1825)      # accepted `days` range for a price chart
MA_WINDOWS = (50, 200)
_STALE_AFTER_S = 24 * 3600
_FIG_INCHES = (5.4, 6.75)         # x 200 dpi = 1080 x 1350 px
_INK, _ORANGE, _PURPLE, _GREY = "#14233c", "#e08a00", "#7b3fa0", "#666666"
_BIG_MOVE_PCT = 10.0              # a one-day move this large is flagged, never drawn silently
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
    symbol = str(symbol or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9&_. -]{0,24}", symbol):
        raise ChartError("symbol must be a plain NSE symbol such as ITC")
    lo, hi = MAX_POINTS_DAYS
    if not isinstance(days, int) or isinstance(days, bool) or not lo <= days <= hi:
        raise ChartError(f"days must be a whole number between {lo} and {hi}")
    plt, mdates = _pyplot()
    today = today or date.today()
    warmup = int(max(MA_WINDOWS) * 1.5)   # calendar days, covers weekends/holidays
    try:
        df = fetch(symbol, today - timedelta(days=days + warmup), today)
    except Exception as e:
        raise ChartError(f"price data unavailable for {symbol}: {e}") from e
    if df is None or len(df) == 0 or "close" not in df.columns:
        raise ChartError(f"no price history for {symbol}: wrong symbol, or the data feed "
                         "returned nothing (see the log if the symbol is right)")
    close = df["close"].astype(float).dropna()
    close.index = close.index.tz_localize(None) if getattr(close.index, "tz", None) else close.index
    if len(close) > 1 and (close.index.to_series().diff().dt.days.max() or 0) > _MAX_GAP_DAYS:
        raise ChartError(f"price data for {symbol} has a gap longer than {_MAX_GAP_DAYS} days "
                         "(part of the history failed to load); not drawing a misleading line")
    shown = close[close.index >= close.index.max() - timedelta(days=days)]
    if len(shown) < 20:
        raise ChartError(f"only {len(shown)} trading days of data for {symbol}; too few to chart")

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
        short = days <= 90
        picked = _date_ticks(shown.index[0].date(), shown.index[-1].date(), short)
        ax.set_xticks([mdates.date2num(d) for d in picked])
        ax.set_xticklabels([
            d.strftime("%d %b" if short else "%b")
            + (d.strftime(" '%y") if not short and (d.month == 1 or i == 0 or days > 400) else "")
            for i, d in enumerate(picked)])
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
