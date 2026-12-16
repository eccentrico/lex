import struct
from datetime import date, timedelta

import pandas as pd
import pytest

from lex import charts

pytest.importorskip("matplotlib")

TODAY = date(2026, 12, 16)


def _prices(n=600, start=100.0, step=0.1):
    """n business days ending TODAY, a steady climb."""
    idx = pd.bdate_range(end=TODAY, periods=n, name="timestamp")
    return pd.DataFrame({"close": [start + step * i for i in range(n)]}, index=idx)


def _fetch(df):
    calls = []

    def fetch(symbol, start, end):
        calls.append((symbol, start, end))
        return df[df.index >= pd.Timestamp(start)]
    fetch.calls = calls
    return fetch


def _png_size(path):
    head = path.read_bytes()[:24]
    assert head[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", head[16:24])


def test_price_chart_is_a_portrait_png_in_the_charts_dir_with_a_bare_name(lex_home_tmp):
    out = charts.render_price("itc", 365, fetch=_fetch(_prices()), today=TODAY)
    name = out["file"]
    assert "/" not in name and name.startswith("ITC-") and name.endswith(".png")
    assert _png_size(charts.charts_dir() / name) == (1080, 1350)


def test_summary_is_computed_from_the_fetched_data_only(lex_home_tmp):
    df = _prices()
    out = charts.render_price("ITC", 365, fetch=_fetch(df), today=TODAY)["summary"]
    shown = df["close"][df.index >= df.index.max() - timedelta(days=365)]
    assert out["last_close"] == round(shown.iloc[-1], 2)
    assert out["first_close"] == round(shown.iloc[0], 2)
    assert out["change_pct"] == round((shown.iloc[-1] / shown.iloc[0] - 1) * 100, 1)
    assert out["moving_averages_drawn"] == ["50-day", "200-day"]


def test_averages_use_history_before_the_window(lex_home_tmp):
    fetch = _fetch(_prices())
    charts.render_price("ITC", 90, fetch=fetch, today=TODAY)
    _, start, end = fetch.calls[0]
    assert (end - start).days >= 90 + 200          # warm-up so the 200-day starts at the left edge
    out = charts.render_price("ITC", 365, fetch=_fetch(_prices()), today=TODAY)["summary"]
    assert "200-day" in out["moving_averages_drawn"]


def test_short_history_drops_the_long_average_and_says_so(lex_home_tmp):
    out = charts.render_price("NEWCO", 365, fetch=_fetch(_prices(n=120)), today=TODAY)["summary"]
    assert out["moving_averages_drawn"] == ["50-day"] and "note" in out


@pytest.mark.parametrize("df", [None, pd.DataFrame(), _prices(n=10)])
def test_refuses_when_data_cannot_support_a_chart(lex_home_tmp, df):
    with pytest.raises(charts.ChartError):
        charts.render_price("ITC", 365, fetch=lambda *a: df, today=TODAY)


def test_fetch_failure_becomes_a_chart_error(lex_home_tmp):
    def boom(*a):
        raise RuntimeError("kite down")
    with pytest.raises(charts.ChartError, match="kite down"):
        charts.render_price("ITC", 365, fetch=boom, today=TODAY)


@pytest.mark.parametrize("symbol", ["", "../etc/passwd", "A/B", "IT\nC", "x" * 40, "ITC;rm"])
def test_symbol_must_be_plain_so_it_can_never_shape_a_path(lex_home_tmp, symbol):
    with pytest.raises(charts.ChartError):
        charts.render_price(symbol, 365, fetch=_fetch(_prices()), today=TODAY)
    assert list(charts.charts_dir().iterdir()) == []


@pytest.mark.parametrize("days", [0, 29, 1826, "365", True, 365.5])
def test_days_must_be_in_range(lex_home_tmp, days):
    with pytest.raises(charts.ChartError):
        charts.render_price("ITC", days, fetch=_fetch(_prices()), today=TODAY)


def test_symbols_with_punctuation_get_a_safe_file_name(lex_home_tmp):
    name = charts.render_price("M&M", 365, fetch=_fetch(_prices()), today=TODAY)["file"]
    assert name.startswith("M_M-") and (charts.charts_dir() / name).is_file()


def test_prune_removes_only_stale_files(lex_home_tmp):
    import os
    import time
    old, new = charts.charts_dir() / "old.png", charts.charts_dir() / "new.png"
    old.write_bytes(b"x"), new.write_bytes(b"x")
    os.utime(old, (time.time() - 3 * 86400,) * 2)
    charts.prune()
    assert not old.exists() and new.exists()


def test_an_average_that_never_enters_the_frame_is_not_drawn_but_reported(lex_home_tmp):
    # price re-rated from 100 to a flat 150 before the window: the 200-day sits far
    # below the narrow band the price now trades in, so it never appears
    df = _prices(n=600, step=0.0)
    df.iloc[-90:, 0] = [150 + (i % 2) * 0.5 for i in range(90)]
    out = charts.render_price("ITC", 90, fetch=_fetch(df), today=TODAY)["summary"]
    assert "200-day" not in out["moving_averages_drawn"]
    assert set(out["averages_off_frame"]) == {"200-day"}
    assert out["averages_off_frame"]["200-day"] < 125 and "averages_off_frame" in out["note"]


def test_the_price_alone_sets_the_frame():
    lo, hi = charts._frame(255.0, 310.0)
    assert lo == pytest.approx(255 - 55 * 0.12) and hi == pytest.approx(310 + 55 * 0.12)
    flat_lo, flat_hi = charts._frame(100.0, 100.0)
    assert flat_lo < 100 < flat_hi                      # a flat price still gets a frame


def test_title_and_summary_share_one_rounding(lex_home_tmp, monkeypatch):
    seen = []
    plt, _ = charts._pyplot()
    real = plt.subplots

    def spy(*a, **k):
        fig, ax = real(*a, **k)
        seen.append(ax)
        return fig, ax
    monkeypatch.setattr(plt, "subplots", spy)
    idx = pd.bdate_range(end=TODAY, periods=300, name="timestamp")
    close = [100.0] * 299 + [101.95]                   # +1.95% exactly: 2dp and 1dp must not disagree
    df = pd.DataFrame({"close": close}, index=idx)
    out = charts.render_price("ITC", 365, fetch=_fetch(df), today=TODAY)["summary"]
    assert out["change_pct"] == 1.9 or out["change_pct"] == 2.0
    assert f"{out['change_pct']:+.1f}%" in seen[0].get_title(loc="left")


def test_a_large_one_day_move_is_flagged_for_the_model(lex_home_tmp):
    df = _prices(step=0.0)
    df.iloc[-40:, 0] = 130.0                       # +30% jump 40 sessions back, then flat
    out = charts.render_price("ITC", 365, fetch=_fetch(df), today=TODAY)["summary"]
    assert [m["change_pct"] for m in out["large_one_day_moves"]] == [30.0]
    assert "split/bonus" in out["note"]


def test_ordinary_data_carries_no_flags(lex_home_tmp):
    out = charts.render_price("ITC", 365, fetch=_fetch(_prices()), today=TODAY)["summary"]
    assert "large_one_day_moves" not in out and "note" not in out


def test_end_labels_never_overlap():
    assert charts._spread([0.50, 0.51, 0.52], 0.055) == pytest.approx([0.50, 0.555, 0.61])
    assert charts._spread([0.1, 0.9], 0.055) == [0.1, 0.9]


def test_windows_tile_the_range_without_overlap_or_gaps():
    ws = charts._windows(date(2018, 1, 1), date(2026, 12, 16), size=1900)
    assert ws[0][0] == date(2018, 1, 1) and ws[-1][1] == date(2026, 12, 16)
    for (a_lo, a_hi), (b_lo, b_hi) in zip(ws, ws[1:]):
        assert b_lo == a_hi + timedelta(days=1)
    assert all((hi - lo).days + 1 <= 1900 for lo, hi in ws)
    assert charts._windows(date(2026, 1, 1), date(2026, 1, 31)) == [(date(2026, 1, 1), date(2026, 1, 31))]


def _fake_kite(df, limit=2000):
    """Like Kite: refuses a request spanning more than `limit` days (returns empty)."""
    calls = []

    def get(symbol, lo, hi, interval="day"):
        calls.append((lo, hi))
        if (date.fromisoformat(hi) - date.fromisoformat(lo)).days + 1 > limit:
            return pd.DataFrame()
        return df[(df.index >= pd.Timestamp(lo)) & (df.index <= pd.Timestamp(date.fromisoformat(hi) + timedelta(days=1)))]
    get.calls = calls
    return get


def test_a_five_year_chart_is_fetched_in_chunks_the_feed_accepts(lex_home_tmp):
    df = _prices(n=2400)                                  # ~9 years of sessions
    get = _fake_kite(df)
    out = charts.render_price("ITC", 1825, fetch=lambda s, a, b: charts._fetch_prices(s, a, b, get=get),
                              today=TODAY)["summary"]
    assert len(get.calls) >= 2 and out["trading_days"] > 1200
    assert out["window"] == "5y" and out["from"] <= "2021-12-20"


def test_joined_chunks_have_no_duplicate_or_missing_sessions():
    df = _prices(n=2400)
    got = charts._fetch_prices("ITC", date(2019, 1, 1), TODAY, get=_fake_kite(df))
    assert got.index.is_unique and got.index.is_monotonic_increasing
    assert len(got) == len(df[df.index >= pd.Timestamp("2019-01-01")])


def test_a_stock_listed_inside_the_window_just_has_a_shorter_history():
    df = _prices(n=300)                                   # listed ~1.2 years ago
    got = charts._fetch_prices("NEWCO", TODAY - timedelta(days=2200), TODAY, get=_fake_kite(df))
    assert len(got) == 300


def test_no_data_for_the_latest_span_means_no_data_at_all():
    assert len(charts._fetch_prices("ZZZ", date(2019, 1, 1), TODAY, get=_fake_kite(_prices().iloc[0:0]))) == 0


def test_a_missing_chunk_is_refused_not_drawn_as_a_straight_line(lex_home_tmp):
    df = _prices(n=600)
    hole = df.drop(df.index[200:320])                     # ~6 months vanish mid-history
    with pytest.raises(charts.ChartError, match="gap"):
        charts.render_price("ITC", 730, fetch=_fetch(hole), today=TODAY)


@pytest.mark.parametrize("first,last,short", [
    (date(2026, 11, 16), date(2026, 12, 16), True),
    (date(2026, 6, 19), date(2026, 12, 16), False),
    (date(2025, 12, 16), date(2026, 12, 16), False),
    (date(2023, 12, 18), date(2026, 12, 16), False),
    (date(2021, 12, 20), date(2026, 12, 16), False),
])
def test_date_ticks_are_few_ordered_and_inside_the_data(first, last, short):
    ticks = charts._date_ticks(first, last, short)
    assert 2 <= len(ticks) <= 5 and ticks == sorted(ticks)
    assert all(first <= t <= last for t in ticks)
    if not short:
        assert all(t.day == 1 for t in ticks)


def test_long_windows_pick_coarser_steps():
    five_y = charts._date_ticks(date(2021, 12, 20), date(2026, 12, 16), False)
    six_m = charts._date_ticks(date(2026, 6, 19), date(2026, 12, 16), False)
    gap = lambda t: (t[1].year - t[0].year) * 12 + t[1].month - t[0].month
    assert gap(five_y) > gap(six_m)


# --- line and bar from named sources ---------------------------------------------------

TABLES = {
    "profit-loss": {"periods": ["Mar 2021", "Mar 2022", "Mar 2023", "Mar 2024", "Mar 2025", "Mar 2026", "TTM"],
                    "rows": {"Sales": [100.0, 120.0, 140.0, 150.0, 160.0, 170.0, 175.0],
                             "Net Profit": [10.0, 12.0, 14.0, 15.0, 30.0, 18.0, 17.0],
                             "OPM %": [20.0, 21.0, 22.0, 21.0, 20.0, 19.0, 19.0]}},
    "quarters": {"periods": ["Sep 2025", "Dec 2025", "Mar 2026", "Jun 2026"],
                 "rows": {"Sales": [40.0, 41.0, 42.0, 43.0], "Net Profit": [4.0, 4.0, 4.0, 9.5]}},
}


def _tables(sym):
    return TABLES


def _spec(kind, *series, **extra):
    return {"kind": kind, "series": list(series), **extra}


def _fund(sym="ITC", metric="net_profit", **kw):
    return {"source": "fundamental", "symbol": sym, "metric": metric, **kw}


def _px(sym="ITC"):
    return {"source": "price", "symbol": sym}


def test_comparison_line_is_rebased_and_says_who_led(lex_home_tmp):
    def fetch(sym, a, b):
        step = 1.0 if sym == "ITC" else 0.2
        idx = pd.bdate_range(end=TODAY, periods=300, name="timestamp")
        return pd.DataFrame({"close": [200 + step * i for i in range(300)]}, index=idx)
    out = charts.render_spec(_spec("line", _px("ITC"), _px("NIFTY 50"), days=180),
                             fetch_prices=fetch, today=TODAY)
    s = out["summary"]
    assert [e["name"] for e in s["series"]] == ["ITC", "NIFTY 50"]
    assert s["gap_pct_points"]["leader"] == "ITC" and s["gap_pct_points"]["points"] > 0
    assert "rebased" in s["note"]
    assert _png_size(charts.charts_dir() / out["file"]) == (1080, 1350)


def test_a_comparison_flags_a_large_move_in_either_series(lex_home_tmp):
    idx = pd.bdate_range(end=TODAY, periods=300, name="timestamp")

    def fetch(sym, a, b):
        close = [100.0] * 300
        if sym == "ITC":
            close[-50:] = [130.0] * 50
        return pd.DataFrame({"close": close}, index=idx)
    s = charts.render_spec(_spec("line", _px("ITC"), _px("TCS"), days=365), fetch_prices=fetch,
                           today=TODAY)["summary"]
    assert [m["series"] for m in s["large_one_day_moves"]] == ["ITC"] and "split/bonus" in s["note"]


def test_bar_chart_reports_values_change_and_cagr_from_the_data(lex_home_tmp):
    out = charts.render_spec(_spec("bar", _fund(metric="revenue", periods=6)),
                             get_tables=_tables, today=TODAY)
    e = out["summary"]["series"][0]
    assert e["values"] == {"FY21": 100.0, "FY22": 120.0, "FY23": 140.0, "FY24": 150.0,
                           "FY25": 160.0, "FY26": 170.0}               # TTM is not a fiscal year
    assert e["change_pct"] == 70.0 and e["cagr_pct"] == 11.2
    assert out["summary"]["basis"].startswith("consolidated")
    assert _png_size(charts.charts_dir() / out["file"]) == (1080, 1350)


def test_percentage_series_get_no_growth_rates(lex_home_tmp):
    e = charts.render_spec(_spec("line", _fund(metric="operating_margin")), get_tables=_tables,
                           today=TODAY)["summary"]["series"][0]
    assert "change_pct" not in e and "cagr_pct" not in e


def test_a_sharp_jump_in_a_reported_figure_is_flagged_not_explained(lex_home_tmp):
    s = charts.render_spec(_spec("bar", _fund(periods=6)), get_tables=_tables, today=TODAY)["summary"]
    assert [(w["period"], w["change_pct"]) for w in s["unusual_swings"]] == [("FY25", 100.0)]
    assert "don't assert the cause" in s["note"]


def test_quarterly_jumps_need_to_be_bigger_to_count(lex_home_tmp):
    s = charts.render_spec(_spec("bar", _fund(frequency="quarterly", periods=4)), get_tables=_tables,
                           today=TODAY)["summary"]
    assert [w["period"] for w in s["unusual_swings"]] == ["Jun '26"]     # 4.0 -> 9.5 (+137%)
    flat = charts.render_spec(_spec("bar", _fund(metric="revenue", frequency="quarterly", periods=4)),
                              get_tables=_tables, today=TODAY)["summary"]
    assert "unusual_swings" not in flat


def test_gaps_in_reported_data_are_noted(lex_home_tmp):
    gappy = {"quarters": {"periods": ["Sep 2025", "Dec 2025", "Mar 2026"],
                          "rows": {"Net Profit": [4.0, None, 5.0]}}}
    s = charts.render_spec(_spec("bar", _fund(frequency="quarterly", periods=3)),
                           get_tables=lambda sym: gappy, today=TODAY)["summary"]
    assert "gaps" in s["note"]


@pytest.mark.parametrize("spec,match", [
    (_spec("bar", _px()), "reported figures"),
    (_spec("pie", _fund()), "kind must be"),
    (_spec("line", _fund(metric="net_profit"), _fund(metric="operating_margin")), "mix units"),
    (_spec("line", _px(), _fund()), "can't mix"),
])
def test_unsupported_charts_are_refused_and_nothing_is_written(lex_home_tmp, spec, match):
    with pytest.raises(charts.ChartError, match=match):
        charts.render_spec(spec, fetch_prices=_fetch(_prices()), get_tables=_tables, today=TODAY)
    assert list(charts.charts_dir().iterdir()) == []


def test_every_chart_kind_gets_a_bridge_safe_file_name(lex_home_tmp):
    import re
    for spec in (_spec("bar", _fund("M&M")), _spec("line", _fund("TCS", periods=4)),
                 _spec("line", _px("NIFTY 50"), _px("ITC"), days=90)):
        name = charts.render_spec(spec, fetch_prices=_fetch(_prices()), get_tables=_tables,
                                  today=TODAY)["file"]
        assert re.fullmatch(r"[A-Za-z0-9_]+-[0-9a-f]{10}\.png", name), name


def test_the_rebase_baseline_stops_at_the_data_so_it_cannot_strike_through_labels(lex_home_tmp, monkeypatch):
    plt, mdates = charts._pyplot()
    seen, real = [], plt.subplots

    def spy(*a, **k):
        fig, ax = real(*a, **k)
        seen.append(ax)
        return fig, ax
    monkeypatch.setattr(plt, "subplots", spy)
    idx = pd.bdate_range(end=TODAY, periods=300, name="timestamp")
    fetch = lambda sym, a, b: pd.DataFrame({"close": [100.0 + i for i in range(300)]}, index=idx)  # noqa: E731
    charts.render_spec(_spec("line", _px("ITC"), _px("NIFTY 50"), days=180), fetch_prices=fetch, today=TODAY)
    ax = seen[0]
    last_x = mdates.date2num(idx[-1])
    right_edge = ax.get_xlim()[1]
    (segments,) = [c.get_segments() for c in ax.collections]
    assert segments[0][1][0] <= last_x + 1e-6 < right_edge        # ends at the data, well short of the labels
