from datetime import date

import pandas as pd
import pytest

pytest.importorskip("talib")
pytest.importorskip("matplotlib")

from lex import chart_technical as T  # noqa: E402
from lex import charts  # noqa: E402
from lex.charts import ChartError  # noqa: E402
from tests.lex.test_indicators import bars  # noqa: E402

TODAY = date(2026, 12, 16)


@pytest.fixture
def feed():
    data = bars(n=700, start=250.0)
    data.index = pd.bdate_range(end="2026-12-16", periods=700, name="timestamp")
    calls = []

    def fetch(symbol, start, end):
        calls.append((symbol, start, end))
        return data[(data.index >= pd.Timestamp(start)) & (data.index <= pd.Timestamp(end))]
    fetch.calls, fetch.data = calls, data
    return fetch


def render(feed, **kw):
    args = {"symbol": "ITC", "days": 120, "indicators": ["bollinger", "rsi"], **kw}
    return T.render_technical(args, fetch=feed, today=TODAY)


def test_renders_an_image_and_the_readings_the_model_should_quote(feed, lex_home_tmp):
    out = render(feed, indicators=["bollinger", "rsi", "macd"])
    assert (charts.charts_dir() / out["file"]).stat().st_size > 5000
    s = out["summary"]
    assert [i["indicator"] for i in s["indicators"]] == ["Bollinger (20, 2σ)", "RSI 14", "MACD 12/26/9"]
    assert "percent_b" in s["indicators"][0]["reading"] and "not buy or sell" in s["note"]


def test_the_window_can_be_explicit_dates_and_warmup_is_fetched_before_it(feed, lex_home_tmp):
    out = render(feed, days=None, start="2026-09-01", end="2026-11-30", indicators=["sma"])
    assert out["summary"]["from"] >= "2026-09-01" and out["summary"]["to"] <= "2026-11-30"
    assert feed.calls[0][1] < date(2026, 9, 1)                       # history before the window
    assert feed.calls[0][2] == date(2026, 11, 30)


@pytest.mark.parametrize("kw,match", [
    ({"start": "2026-09-01"}, "either days or start"),
    ({"days": None, "start": "yesterday"}, "date like"),
    ({"days": None, "start": "2026-12-10"}, "must span"),
    ({"days": None, "start": "2026-09-01", "end": "2027-01-01"}, "future"),
    ({"indicators": []}, "1 to 4"),
    ({"indicators": ["bollinger", "ema", "sma", "kc"]}, "at most 3 overlays"),
    ({"indicators": ["rsi", "macd", "adx"]}, "2 panels"),
    ({"indicators": ["zigzag"]}, "future bars"),
    ({"indicators": ["fibonacci"]}, "chart_catalog"),
    ({"indicators": [{"name": "rsi", "params": {"period": 0}}]}, "1 to 500"),
    ({"indicators": [{"params": {}}]}, "needs a name"),
    ({"symbol": "../etc"}, "symbol"),
])
def test_bad_requests_are_refused_with_something_to_act_on(feed, lex_home_tmp, kw, match):
    args = {"symbol": "ITC", "days": 120, "indicators": ["rsi"]}
    args.update(kw)
    args = {k: v for k, v in args.items() if v is not None}
    with pytest.raises(ChartError, match=match):
        T.render_technical(args, fetch=feed, today=TODAY)


def test_an_indicator_longer_than_the_history_is_refused_plainly(feed, lex_home_tmp):
    short = feed.data.iloc[-150:]                      # a recent listing: 150 sessions in all
    with pytest.raises(ChartError, match="needs 499 bars of history"):
        T.render_technical({"symbol": "ITC", "days": 120,
                            "indicators": [{"name": "sma", "params": {"period": 500}}]},
                           fetch=lambda s, a, b: short, today=TODAY)


def test_non_price_overlay_outputs_are_left_off_and_reported(feed, lex_home_tmp):
    out = render(feed, indicators=["supertrend"])
    assert out["summary"]["outputs_not_drawn"] == ["SUPERTREND.trend"]
    assert "left off the price panel" in out["summary"]["note"]


def test_a_large_one_day_move_is_flagged_for_the_model_to_voice(feed, lex_home_tmp):
    data = feed.data.copy()
    data.iloc[-30:, data.columns.get_indexer(["open", "high", "low", "close"])] *= 1.3
    out = T.render_technical({"symbol": "ITC", "days": 120, "indicators": ["rsi"]},
                             fetch=lambda s, a, b: data[(data.index >= pd.Timestamp(a))], today=TODAY)
    assert out["summary"]["large_one_day_moves"] and "split" in out["summary"]["note"]


def test_a_hole_in_the_history_is_refused(feed, lex_home_tmp):
    data = feed.data.drop(feed.data.index[-200:-150])
    with pytest.raises(ChartError, match="gap"):
        T.render_technical({"symbol": "ITC", "days": 400, "indicators": ["rsi"]},
                           fetch=lambda s, a, b: data, today=TODAY)


def test_missing_talib_gives_an_install_hint(monkeypatch):
    from lex import indicators
    monkeypatch.setattr(indicators, "_CATALOG", None)
    monkeypatch.setitem(__import__("sys").modules, "talib", None)
    with pytest.raises(ChartError, match="pip install"):
        indicators.catalog()


def test_the_same_indicator_twice_is_refused(feed, lex_home_tmp):
    with pytest.raises(ChartError, match="listed twice"):
        render(feed, indicators=["rsi", {"name": "RSI", "params": {"period": 14}}])
    render(feed, indicators=[{"name": "ema", "params": {"period": 9}}, {"name": "ema", "params": {"period": 21}}])


def test_every_line_on_a_busy_chart_gets_its_own_colour(feed, lex_home_tmp, monkeypatch):
    plt, _ = charts._pyplot()
    seen = []
    real = plt.Axes.plot
    monkeypatch.setattr(plt.Axes, "plot", lambda self, *a, **k: seen.append(k.get("color")) or real(self, *a, **k))
    render(feed, indicators=["ichimoku", "supertrend", "donchian"])
    overlay_colours = [c for c in seen if c in T._OVERLAY_COLOURS]
    assert len(overlay_colours) == len(set(overlay_colours)) >= 5


def test_a_perfectly_flat_price_renders_and_reports_finite_numbers(feed, lex_home_tmp):
    import json
    data = feed.data.copy()
    data[["open", "high", "low", "close"]] = 100.0
    out = T.render_technical({"symbol": "ITC", "days": 120, "indicators": ["bollinger", "rsi", "adx"]},
                             fetch=lambda s, a, b: data[data.index >= pd.Timestamp(a)], today=TODAY)
    json.dumps(out["summary"], allow_nan=False)            # no NaN/Infinity may reach the model


@pytest.mark.parametrize("value,text", [(1.274, "₹1.27"), (9.99, "₹9.99"), (298.24, "₹298.2"),
                                        (79526.84, "₹79,526.8")])
def test_last_price_label_keeps_the_precision_a_cheap_stock_needs(value, text):
    assert T._price(value) == text


def test_an_index_without_volume_refuses_volume_indicators_but_draws_the_rest(feed, lex_home_tmp):
    data = feed.data.copy()
    data["volume"] = 0.0
    fetch = lambda s, a, b: data[data.index >= pd.Timestamp(a)]  # noqa: E731
    with pytest.raises(ChartError, match="needs traded volume"):
        T.render_technical({"symbol": "NIFTY 50", "days": 120, "indicators": ["rsi", "obv"]},
                           fetch=fetch, today=TODAY)
    T.render_technical({"symbol": "NIFTY 50", "days": 120, "indicators": ["rsi", "macd"]},
                       fetch=fetch, today=TODAY)
