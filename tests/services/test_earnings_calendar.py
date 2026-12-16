from datetime import date, timedelta

import pytest

from services.indian_data import earnings_calendar as ec


def _row(symbol, when, purpose="Financial Results", desc="consider results"):
    return {"bm_symbol": symbol, "bm_date": when.strftime("%d-%b-%Y"),
            "bm_purpose": purpose, "bm_desc": desc, "sm_name": f"{symbol} Ltd"}


@pytest.fixture(autouse=True)
def _fresh_cache():
    ec._CACHE.clear()
    ec._CACHE_DATE = None


def _feed(monkeypatch, data, calls=None):
    def fake(path, params=None, **kw):
        if calls is not None:
            calls.append((path, params))
        return data
    monkeypatch.setattr(ec, "nse_get", fake)


def test_keeps_only_results_meetings_and_dedupes(monkeypatch):
    d = date.today() + timedelta(days=3)
    _feed(monkeypatch, [
        _row("INFY", d, "Board Meeting Intimation", "approve the Audited Financial Results"),
        _row("INFY", d),                                   # same meeting, second row
        _row("ABC", d, "Fund Raising", "rights issue"),    # not results
    ])
    rows = ec.get_earnings_calendar()
    assert [(r["symbol"], r["date"]) for r in rows] == [("INFY", d)]
    assert rows[0]["date_str"] == d.isoformat() and rows[0]["eps_estimated"] is None


def test_sorted_and_bad_rows_skipped(monkeypatch):
    t = date.today()
    _feed(monkeypatch, [_row("B", t + timedelta(days=5)), _row("A", t + timedelta(days=1)),
                        {"bm_symbol": "X", "bm_date": "garbage", "bm_purpose": "Financial Results"},
                        {"bm_date": t.strftime("%d-%b-%Y"), "bm_purpose": "Financial Results"}])
    assert [r["symbol"] for r in ec.get_earnings_calendar()] == ["A", "B"]


def test_unavailable_feed_is_empty_and_not_cached(monkeypatch):
    calls = []
    _feed(monkeypatch, None, calls)
    assert ec.get_earnings_calendar() == []
    _feed(monkeypatch, [_row("INFY", date.today())], calls)
    assert len(ec.get_earnings_calendar()) == 1


def test_symbol_query_uses_wider_window_and_param(monkeypatch):
    calls = []
    _feed(monkeypatch, [], calls)
    ec.get_earnings_calendar(symbol="reliance")
    _, params = calls[0]
    assert params["symbol"] == "RELIANCE"
    t = date.today()
    assert params["to_date"] == (t + timedelta(days=90)).strftime("%d-%m-%Y")


def test_cache_is_keyed_by_range(monkeypatch):
    calls = []
    _feed(monkeypatch, [_row("INFY", date.today())], calls)
    ec.get_earnings_calendar()
    ec.get_earnings_calendar()
    ec.get_earnings_calendar(symbol="INFY")
    assert len(calls) == 2


def test_pre_earnings_flag(monkeypatch):
    t = date.today()
    _feed(monkeypatch, [_row("INFY", t + timedelta(days=2)), _row("TCS", t + timedelta(days=40))])
    flags = ec.get_earnings_flags(["INFY", "TCS"])
    assert flags["INFY"]["flag"] == "pre_earnings" and flags["INFY"]["days_to_earnings"] == 2
    assert "TCS" not in flags
