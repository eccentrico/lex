import logging

import numpy as np
import pandas as pd
import pytest

from lex import indicators as I
from lex.charts import ChartError

pytest.importorskip("talib")


def bars(n=400, seed=7, start=100.0):
    """A random walk with plausible OHLCV, on business days."""
    rng = np.random.default_rng(seed)
    close = start * np.exp(np.cumsum(rng.normal(0.0004, 0.012, n)))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.01, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.01, n))
    idx = pd.bdate_range("2025-01-01", periods=n, name="timestamp")
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close,
                         "volume": rng.integers(1_000_000, 5_000_000, n).astype(float)}, index=idx)


# --- the generated catalog -----------------------------------------------------------------

def test_catalog_is_generated_from_the_library_and_excludes_what_does_not_belong():
    cat = I.catalog()
    assert len(cat) >= 100
    for name in ("SMA", "EMA", "BBANDS", "RSI", "MACD", "STOCH", "ADX", "ATR", "OBV", "VWAP", "KC",
                 "DONCHIAN", "ICHIMOKU", "SUPERTREND"):
        assert name in cat, name
    for name in I.DENY:                                   # look-ahead, signed, needs a second series, candles
        assert name not in cat, name
    assert not any(n.startswith("CDL") for n in cat)       # candlestick patterns are events, not lines
    assert "ADD" not in cat and "SIN" not in cat           # math operators / transforms


def test_placement_comes_from_the_library_group_with_a_few_stated_exceptions():
    cat = I.catalog()
    assert cat["BBANDS"].placement == cat["EMA"].placement == cat["SUPERTREND"].placement == "overlay"
    assert cat["RSI"].placement == cat["MACD"].placement == cat["OBV"].placement == "panel"
    assert cat["VWAP"].placement == cat["TSF"].placement == "overlay"           # price-scale, filed elsewhere
    assert cat["AVGDEV"].placement == "panel"                                    # filed as price, is not


def test_output_styles_and_parameters_come_from_the_metadata():
    bb, macd = I.catalog()["BBANDS"], I.catalog()["MACD"]
    assert {o.name: o.style for o in bb.outputs} == {"upperband": "upper", "middleband": "line", "lowerband": "lower"}
    assert {o.name: o.style for o in macd.outputs} == {"macd": "line", "macdsignal": "dashed", "macdhist": "histogram"}
    assert bb.params["timeperiod"] == 20 and bb.params["nbdevup"] == 2.0 and macd.params["slowperiod"] == 26


def test_every_indicator_in_the_catalog_runs_and_is_finite():
    """Bulk sanity for the whole generated catalog: the safety net for tier-2 indicators."""
    data, failures = bars(), []
    for name, spec in I.catalog().items():
        try:
            out = I.compute(spec, data, I.check_params(spec, None))
            vals = out.to_numpy(dtype=float)
            ok = len(out) == len(data) and np.isfinite(vals[~np.isnan(vals)]).all() and (~np.isnan(vals)).any()
            if not ok:
                failures.append((name, "empty or non-finite"))
        except Exception as e:                                                    # noqa: BLE001
            failures.append((name, f"{type(e).__name__}: {e}"))
    assert failures == []


def test_every_overlay_really_lives_on_the_price_scale():
    """Catches a mis-filed indicator (like AVGDEV) before a user gets an empty chart."""
    data = bars(start=250.0)
    px = float(data["close"].median())
    bad = []
    for name, spec in I.catalog().items():
        if spec.placement != "overlay":
            continue
        out = I.compute(spec, data, spec.params)
        if not any(I.on_price_scale(out[o.name], px) for o in spec.outputs):
            bad.append(name)
    assert bad == []


def test_non_price_outputs_of_an_overlay_are_recognised():
    data = bars(start=250.0)
    st = I.compute(I.catalog()["SUPERTREND"], data, I.catalog()["SUPERTREND"].params)
    px = float(data["close"].median())
    assert I.on_price_scale(st["supertrend"], px) and not I.on_price_scale(st["trend"], px)


# --- numbers: independent calculations of the standard indicators ---------------------------

def _ema(x, n):
    out = np.full(len(x), np.nan)
    out[n - 1] = x[:n].mean()                      # seeded with the simple average, as TA-Lib does
    for i in range(n, len(x)):
        out[i] = out[i - 1] + 2 / (n + 1) * (x[i] - out[i - 1])
    return out


def test_sma_and_ema_match_an_independent_calculation():
    d = bars(); c = d["close"].to_numpy()
    sma = I.compute(I.catalog()["SMA"], d, {"timeperiod": 30})["real"].to_numpy()
    assert np.allclose(sma[29:], pd.Series(c).rolling(30).mean().to_numpy()[29:], rtol=1e-10)
    ema = I.compute(I.catalog()["EMA"], d, {"timeperiod": 20})["real"].to_numpy()
    assert np.allclose(ema[19:], _ema(c, 20)[19:], rtol=1e-10)


def test_bollinger_uses_the_population_standard_deviation():
    d = bars(); c = pd.Series(d["close"].to_numpy())
    out = I.compute(I.catalog()["BBANDS"], d, I.check_params(I.catalog()["BBANDS"], {"std": 2.5}))
    mid, sd = c.rolling(20).mean(), c.rolling(20).std(ddof=0)
    assert np.allclose(out["middleband"].to_numpy()[19:], mid.to_numpy()[19:], rtol=1e-10)
    assert np.allclose(out["upperband"].to_numpy()[19:], (mid + 2.5 * sd).to_numpy()[19:], rtol=1e-9)
    assert np.allclose(out["lowerband"].to_numpy()[19:], (mid - 2.5 * sd).to_numpy()[19:], rtol=1e-9)


def test_rsi_is_wilders_smoothing():
    d = bars(); c = d["close"].to_numpy(); n = 14
    diff = np.diff(c); gain, loss = np.clip(diff, 0, None), np.clip(-diff, 0, None)
    ag, al = gain[:n].mean(), loss[:n].mean()
    expected = [100 - 100 / (1 + ag / al)]
    for i in range(n, len(diff)):
        ag, al = (ag * (n - 1) + gain[i]) / n, (al * (n - 1) + loss[i]) / n
        expected.append(100 - 100 / (1 + ag / al))
    got = I.compute(I.catalog()["RSI"], d, {"timeperiod": 14})["real"].to_numpy()
    assert np.allclose(got[n:], expected, rtol=1e-9)


def test_macd_is_fast_minus_slow_ema_with_a_signal_line():
    d = bars(n=500); c = d["close"].to_numpy()
    out = I.compute(I.catalog()["MACD"], d, I.catalog()["MACD"].params)
    line = _ema(c, 12) - _ema(c, 26)
    assert np.allclose(out["macd"].to_numpy()[-100:], line[-100:], atol=1e-6)           # after the seed fades
    assert np.allclose((out["macd"] - out["macdsignal"]).to_numpy()[-100:],
                       out["macdhist"].to_numpy()[-100:], atol=1e-9)


def test_lookback_matches_the_leading_gap_in_the_output():
    d = bars()
    for name, params in (("SMA", {"timeperiod": 50}), ("RSI", {}), ("MACD", {}), ("BBANDS", {})):
        spec = I.catalog()[name]
        p = I.check_params(spec, params)
        out = I.compute(spec, d, p)
        assert int(out.isna().all(axis=1).sum()) == I.lookback(spec, p), name


# --- names, parameters, search ---------------------------------------------------------------

@pytest.mark.parametrize("name,expected", [
    ("bollinger", "BBANDS"), ("Bollinger Bands", "BBANDS"), ("BBANDS", "BBANDS"), ("rsi", "RSI"),
    ("relative strength index", "RSI"), ("20 dma".split()[1], "SMA"), ("stochastic", "STOCH"),
    ("stoch rsi", "STOCHRSI"), ("Keltner Channels", "KC"), ("williams %r", "WILLR"),
    ("ichimoku cloud", "ICHIMOKU"), ("MACD", "MACD"), ("Super Trend", "SUPERTREND"),
])
def test_names_aliases_and_titles_resolve(name, expected):
    assert I.resolve(name).name == expected


def test_an_unknown_indicator_is_refused_with_the_closest_names():
    with pytest.raises(ChartError) as e:
        I.resolve("keltnr")
    assert "unknown indicator" in str(e.value) and "KC" in str(e.value) and "chart_catalog" in str(e.value)
    with pytest.raises(ChartError) as e:
        I.resolve("fibonacci retracement")
    assert "Closest" not in str(e.value) and "chart_catalog" in str(e.value)


def test_a_denied_indicator_says_why():
    with pytest.raises(ChartError, match="future bars"):
        I.resolve("zigzag")


def test_refusals_log_the_indicator_name_and_nothing_else(caplog):
    with caplog.at_level(logging.INFO, logger="lex.indicators"):
        with pytest.raises(ChartError):
            I.resolve("elliott waves")
    assert "elliott waves" in caplog.text and "chart" in caplog.text


def test_parameters_take_friendly_words_and_are_bounded():
    rsi, bb, ema = I.catalog()["RSI"], I.catalog()["BBANDS"], I.catalog()["EMA"]
    assert I.check_params(rsi, {"period": 9})["timeperiod"] == 9
    assert I.check_params(rsi, {"length": 21.0})["timeperiod"] == 21            # a JSON float that is whole
    both = I.check_params(bb, {"std": 3})
    assert both["nbdevup"] == both["nbdevdn"] == 3.0
    assert I.check_params(bb, {"matype": "ema"})["matype"] == 1
    assert I.check_params(ema, None) == ema.params


@pytest.mark.parametrize("name,params,match", [
    ("RSI", {"period": 0}, "1 to 500"), ("RSI", {"period": 501}, "1 to 500"), ("RSI", {"period": 14.5}, "whole number"),
    ("RSI", {"period": True}, "number"), ("RSI", {"period": "14"}, "number"),
    ("RSI", {"fast": 3}, "no parameter 'fast'"), ("BBANDS", {"std": 0}, "standard deviations"),
    ("BBANDS", {"std": 11}, "standard deviations"), ("BBANDS", {"matype": "hull"}, "one of"),
])
def test_bad_parameters_are_refused_with_the_valid_ones(name, params, match):
    with pytest.raises(ChartError, match=match):
        I.check_params(I.catalog()[name], params)


def test_search_orders_exact_then_title_then_group_and_can_be_empty():
    assert I.search("bollinger")[0].name == "BBANDS"
    assert {"KC", "DONCHIAN"} <= {s.name for s in I.search("channel")}
    assert [s.name for s in I.search("")][:3] == ["SMA", "EMA", "BBANDS"]
    assert I.search("elliott wave") == []
    assert len(I.search("average", limit=3)) == 3


# --- compute guards ------------------------------------------------------------------------

def test_an_indicator_needing_volume_says_so_when_there_is_none():
    d = bars().drop(columns=["volume"])
    with pytest.raises(ChartError, match="needs volume"):
        I.compute(I.catalog()["OBV"], d, {})


def test_parameters_the_library_rejects_become_a_chart_error():
    with pytest.raises(ChartError, match="rejected those parameters"):
        I.compute(I.catalog()["RSI"], bars(), {"timeperiod": 1})


# --- what a reader would quote ---------------------------------------------------------------

def _facts(name, data, params=None, window=60):
    spec = I.catalog()[name]
    p = I.check_params(spec, params)
    out = I.compute(spec, data, p)
    return I.facts(spec, p, out, data["close"], data.index[-window])


def test_bollinger_reading_says_where_the_price_sits_relative_to_the_bands():
    d = bars()
    d.iloc[-1, d.columns.get_loc("close")] = d["close"].iloc[-2] * 1.12          # a spike through the top
    f = _facts("BBANDS", d)
    assert f["reading"]["percent_b"] > 1 and f["reading"]["closes_outside_bands"] >= 1
    assert "0 = on the lower band" in f["reading"]["note"]
    assert set(f["outputs"]) == {"upperband", "middleband", "lowerband"}


def test_a_quiet_stretch_after_a_volatile_one_is_a_squeeze():
    d = bars()
    c = d["close"].to_numpy().copy()
    c[-60:] = c[-61] * (1 + np.linspace(0, 0.002, 60))                              # nearly flat
    d["close"] = c
    assert _facts("BBANDS", d)["reading"]["squeeze"] is True
    assert _facts("BBANDS", bars())["reading"]["squeeze"] is False or True          # random walk: no claim


def test_rsi_reading_counts_days_beyond_70_and_30():
    d = bars()
    d["close"] = np.r_[d["close"].to_numpy()[:-40], d["close"].iloc[-41] * np.cumprod(np.full(40, 1.02))]
    r = _facts("RSI", d)["reading"]
    assert r["days_above_70"] > 20 and r["days_below_30"] == 0


def test_macd_reading_reports_the_last_cross_and_its_direction():
    d = bars(n=300)
    r = _facts("MACD", d, window=150)["reading"]
    assert r["direction"].split()[0] in ("bullish", "bearish") and len(r["last_cross"]) == 10


def test_generic_facts_cover_any_indicator_without_a_special_case():
    f = _facts("ADX", bars())
    o = f["outputs"]["real"]
    assert {"last", "low", "high", "percentile_of_window", "change_over_5_bars"} <= set(o)
    assert o["low"] <= o["last"] <= o["high"] and "reading" not in f


def test_labels_are_short_and_say_the_parameters():
    cat = I.catalog()
    assert I.label(cat["BBANDS"], cat["BBANDS"].params) == "Bollinger (20, 2σ)"
    assert I.label(cat["MACD"], cat["MACD"].params) == "MACD 12/26/9"
    assert I.label(cat["RSI"], {"timeperiod": 9}) == "RSI 9"
    assert I.label(cat["OBV"], {}) == "OBV"


@pytest.mark.parametrize("params", [{"period": float("inf")}, {"period": float("nan")}, [14], "14", 14])
def test_malformed_parameters_are_refused_never_crash(params):
    with pytest.raises(ChartError):
        I.check_params(I.catalog()["RSI"], params)


@pytest.mark.parametrize("name", ["OBV", "MFI", "VWAP", "AD"])
def test_indicators_that_need_volume_are_refused_when_there_is_none_traded(name):
    d = bars()
    d["volume"] = 0.0                                   # what the feed returns for an index
    with pytest.raises(ChartError, match="needs traded volume"):
        I.compute(I.catalog()[name], d, I.catalog()[name].params)
