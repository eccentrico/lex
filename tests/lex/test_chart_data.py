from datetime import date

import pandas as pd
import pytest

from lex import chart_data as cd
from lex.charts import ChartError

TODAY = date(2026, 12, 16)

TABLES = {
    "profit-loss": {"periods": ["Mar 2022", "Mar 2023", "Mar 2024", "Mar 2025", "TTM"], "rows": {
        "Sales": [100.0, 120.0, 150.0, 160.0, 170.0],
        "Net Profit": [10.0, 12.0, 15.0, 30.0, 18.0],
        "OPM %": [20.0, 21.0, 22.0, 21.0, 19.0],
        "EPS in Rs": [1.0, 1.2, 1.5, 3.0, 1.8]}},
    "quarters": {"periods": ["Jun 2025", "Sep 2025", "Dec 2025", "Mar 2026"], "rows": {
        "Sales": [40.0, 41.0, 42.0, 43.0], "Net Profit": [4.0, None, 5.0, 5.5]}},
}
BANK = {"profit-loss": {"periods": ["Mar 2024", "Mar 2025"], "rows": {
    "Revenue": [900.0, 1000.0], "Financing Profit": [300.0, 340.0], "Net Profit": [100.0, 120.0]}}}


def tables(by_symbol=None):
    by_symbol = by_symbol or {}
    return lambda sym: by_symbol.get(sym, TABLES)


def prices(n=120, start=100.0, step=1.0):
    idx = pd.bdate_range(end=TODAY, periods=n, name="timestamp")
    return lambda sym, a, b: pd.DataFrame({"close": [start + step * i for i in range(n)]}, index=idx)


def fund(sym="ITC", metric="net_profit", frequency="annual", periods=None):
    return {"source": "fundamental", "symbol": sym, "metric": metric, "frequency": frequency,
            "periods": periods}


def test_period_labels():
    assert cd.period_label("Mar 2022", "annual") == "FY22"
    assert cd.period_label("Dec 2023", "annual") == "Dec '23"          # non-March year-end
    assert cd.period_label("Sep 2026", "quarterly") == "Sep '26"
    assert cd.period_label("TTM", "annual") == "TTM"


def test_annual_series_drops_ttm_and_takes_the_latest_periods():
    s = cd.fundamental_series("ITC", "net_profit", "annual", 3, tables())
    assert s.x == ["Mar 2023", "Mar 2024", "Mar 2025"] and s.y == [12.0, 15.0, 30.0] and s.unit == "₹ cr"


def test_quarterly_uses_the_quarters_table_and_keeps_unreported_gaps():
    s = cd.fundamental_series("ITC", "net_profit", "quarterly", 4, tables())
    assert s.y == [4.0, None, 5.0, 5.5]


def test_banks_use_their_own_row_labels():
    s = cd.fundamental_series("HDFCBANK", "revenue", "annual", 2, tables({"HDFCBANK": BANK}))
    assert s.y == [900.0, 1000.0]
    assert cd.fundamental_series("HDFCBANK", "operating_profit", "annual", 2,
                                 tables({"HDFCBANK": BANK})).y == [300.0, 340.0]


@pytest.mark.parametrize("kwargs,match", [
    ({"metric": "ebitda"}, "metric must be"),
    ({"frequency": "weekly"}, "annual or quarterly"),
    ({"periods": 1}, "periods"), ({"periods": 13}, "periods"), ({"periods": True}, "periods"),
    ({"metric": "eps", "sym": "NOPE"}, "no annual figures"),
])
def test_fundamental_series_refuses_bad_requests(kwargs, match):
    kw = {"symbol": kwargs.pop("sym", "ITC"), "metric": "net_profit", "frequency": "annual",
          "periods": 4, "get_tables": tables({"NOPE": {}})}
    kw.update(kwargs)
    with pytest.raises(ChartError, match=match):
        cd.fundamental_series(**kw)


def test_a_metric_the_company_does_not_report_is_named():
    with pytest.raises(ChartError, match="doesn't report tax rate"):
        cd.fundamental_series("ITC", "tax_rate", "annual", 4, tables())


def test_two_price_series_are_rebased_to_100_at_the_first_shared_date():
    series, notes = cd.build_series({"series": [{"source": "price", "symbol": "ITC"},
                                                {"source": "price", "symbol": "NIFTY 50"}],
                                     "days": 90}, prices(), None, TODAY)
    assert [s.name for s in series] == ["ITC", "NIFTY 50"]
    assert all(s.y[0] == pytest.approx(100.0) and s.unit.startswith("index") for s in series)
    assert series[0].x[0] == series[1].x[0] and "rebased" in notes[0]


def test_one_price_series_stays_in_rupees_unless_rebase_is_asked_for():
    (s,), _ = cd.build_series({"series": [{"source": "price", "symbol": "ITC"}]}, prices(start=250.0), None, TODAY)
    assert s.unit == "₹" and s.y[0] == 250.0
    (r,), _ = cd.build_series({"series": [{"source": "price", "symbol": "ITC"}], "rebase": True},
                              prices(), None, TODAY)
    assert r.y[0] == pytest.approx(100.0)


def test_series_names_say_what_differs():
    two_cos, _ = cd.build_series({"series": [fund("ITC", "revenue"), fund("TCS", "revenue")]},
                                 None, tables(), TODAY)
    assert [s.name for s in two_cos] == ["ITC", "TCS"]
    two_metrics, _ = cd.build_series({"series": [fund("ITC", "revenue"), fund("ITC", "net_profit")]},
                                     None, tables(), TODAY)
    assert [s.name for s in two_metrics] == ["revenue", "net profit"]


@pytest.mark.parametrize("args,match", [
    ({}, "series must be"),
    ({"series": []}, "series must be"),
    ({"series": [fund()] * 5}, "series must be"),
    ({"series": ["ITC"]}, "source"),
    ({"series": [{"source": "web", "symbol": "ITC"}]}, "source"),
    ({"series": [{"source": "price", "symbol": "ITC"}, fund()]}, "can't mix"),
    ({"series": [fund("ITC", "net_profit"), fund("ITC", "operating_margin")]}, "mix units"),
    ({"series": [fund(), fund()]}, "twice"),
    ({"series": [fund(frequency="annual"), fund("TCS", frequency="quarterly")]}, "same frequency"),
    ({"series": [{"source": "price", "symbol": "ITC"}, {"source": "price", "symbol": "ITC"}]}, "different symbol"),
    ({"series": [{"source": "price", "symbol": "../x"}]}, "plain NSE symbol"),
    ({"series": [{"source": "price", "symbol": "ITC"}], "days": 5}, "days"),
])
def test_build_series_refuses_with_advice(args, match):
    with pytest.raises(ChartError, match=match):
        cd.build_series(args, prices(), tables(), TODAY)


def test_the_unit_error_tells_the_model_what_would_work():
    with pytest.raises(ChartError) as e:
        cd.build_series({"series": [fund(metric="net_profit"), fund(metric="eps")]}, None, tables(), TODAY)
    assert "₹ cr" in str(e.value) and "operating_margin" in str(e.value)


def test_cagr():
    assert cd.cagr_pct(100, 200, 5) == 14.9
    assert cd.cagr_pct(-1, 5, 3) is None and cd.cagr_pct(100, 50, 0) is None
