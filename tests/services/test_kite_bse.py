"""BSE fallback in kite_data: NSE first, BSE only when NSE doesn't list the name."""
from datetime import datetime

import pytest

from services.kite_data import kite_data

NSE = [
    {"tradingsymbol": "RELIANCE", "name": "RELIANCE INDUSTRIES", "exchange": "NSE",
     "instrument_type": "EQ", "instrument_token": 1, "exchange_token": "1"},
    {"tradingsymbol": "FOCUS", "name": "FOCUS LIGHTG & FIXTRS", "exchange": "NSE",
     "instrument_type": "EQ", "instrument_token": 2, "exchange_token": "2"},
]
BSE = [  # Kite labels everything EQ; only the 5xxxxx band is a real equity
    {"tradingsymbol": "RELIANCE", "name": "RELIANCE INDUSTRIES", "exchange": "BSE", "segment": "BSE",
     "instrument_type": "EQ", "instrument_token": 11, "exchange_token": "500325"},
    {"tradingsymbol": "NSE", "name": "NATIONAL STOCK EXCHANGE OF IND", "exchange": "BSE", "segment": "BSE",
     "instrument_type": "EQ", "instrument_token": 12, "exchange_token": "544937"},
    {"tradingsymbol": "FOCUS", "name": "FOCUS BUSINESS SOLUTION LIMITE", "exchange": "BSE", "segment": "BSE",
     "instrument_type": "EQ", "instrument_token": 13, "exchange_token": "539201"},
    {"tradingsymbol": "765TNSDL27", "name": "765TNSDL27", "exchange": "BSE", "segment": "BSE",
     "instrument_type": "EQ", "instrument_token": 14, "exchange_token": "810626"},
    {"tradingsymbol": "SENSEX", "name": "SENSEX", "exchange": "BSE", "segment": "INDICES",
     "instrument_type": "EQ", "instrument_token": 15, "exchange_token": "265"},
    {"tradingsymbol": "9DEBT", "name": "9 PCT DEBENTURE", "exchange": "BSE", "segment": "BSE",
     "instrument_type": "EQ", "instrument_token": 16, "exchange_token": "570001"},
]


class FakeKite:
    def __init__(self, quotes=None):
        self.asked, self._q, self.history_token, self.ltp_asked = [], quotes or {}, None, None

    def instruments(self, exchange):
        return {"NSE": NSE, "BSE": BSE}[exchange]

    def quote(self, keys):
        self.asked = list(keys)
        return {k: self._q[k] for k in keys if k in self._q}

    def ltp(self, key):
        self.ltp_asked = key
        return {key: {"last_price": 12.5}}

    def historical_data(self, instrument_token, **kw):
        self.history_token = instrument_token
        return [{"date": datetime(2026, 12, 1), "open": 1, "high": 2, "low": 1, "close": 2, "volume": 5}]


@pytest.fixture
def kd(monkeypatch):
    fake = FakeKite()
    monkeypatch.setattr(kite_data, "_kite", fake)
    monkeypatch.setattr(kite_data, "_access_token", "tok")
    for attr in ("_instruments_cache", "_instruments_cache_time", "_bse_cache", "_bse_cache_time"):
        monkeypatch.setattr(kite_data, attr, None)
    return kite_data


def test_a_name_on_both_exchanges_stays_on_nse(kd):
    assert kd.resolve("reliance") == ("NSE", "RELIANCE")
    assert kd._symbol_to_token("RELIANCE") == 1


def test_a_bse_only_name_resolves_to_bse(kd):
    assert kd.resolve("NSE") == ("BSE", "NSE")
    assert kd._symbol_to_token("NSE") == 12
    assert kd.exchange_of("NSE") == "BSE" and kd.exchange_of("RELIANCE") == "NSE"


def test_explicit_exchange_prefix_is_taken_as_written(kd):
    assert kd.resolve("BSE:RELIANCE") == ("BSE", "RELIANCE")
    assert kd._symbol_to_token("BSE:RELIANCE") == 11
    assert kd.resolve("NSE:RELIANCE") == ("NSE", "RELIANCE")


def test_bonds_and_indices_in_the_bse_list_are_not_equities(kd):
    assert kd.resolve("765TNSDL27") is None
    assert kd.resolve("9DEBT") is None
    assert kd.resolve("SENSEX") is None
    assert len(kd._get_bse_instruments()) == 3


def test_unknown_names_resolve_to_nothing(kd):
    assert kd.resolve("NOPE") is None and kd._symbol_to_token("NOPE") is None
    assert kd.exchange_of("NOPE") is None


def test_quotes_for_a_bse_only_name_use_the_bse_key_and_say_so(kd):
    kd._kite = FakeKite({"BSE:NSE": {"last_price": 2692.85, "ohlc": {"close": 2613.7}},
                         "NSE:RELIANCE": {"last_price": 1246.0, "ohlc": {"close": 1244.0}}})
    out = kd.get_quotes(["NSE", "RELIANCE", "NIFTY 50"])
    assert kd._kite.asked == ["BSE:NSE", "NSE:RELIANCE", "NSE:NIFTY 50"]
    assert out["NSE"]["exchange"] == "BSE" and out["NSE"]["last_price"] == 2692.85
    assert out["RELIANCE"]["exchange"] == "NSE"


def test_ltp_for_a_bse_only_name(kd):
    assert kd.get_ltp("NSE") == 12.5 and kd._kite.ltp_asked == "BSE:NSE"
    assert kd.get_ltp("RELIANCE") == 12.5 and kd._kite.ltp_asked == "NSE:RELIANCE"


def test_history_uses_the_bse_instrument(kd):
    df = kd.get_historical_data("NSE", "2026-11-01", "2026-12-01")
    assert len(df) == 1 and kd._kite.history_token == 12


def test_scrip_code_only_for_bse_only_names(kd):
    assert kd.bse_scrip_code("NSE") == "544937"
    assert kd.bse_scrip_code("RELIANCE") is None  # NSE-listed: never borrowed from BSE
    assert kd.bse_scrip_code("FOCUS") is None     # a different company on BSE


def test_an_unreachable_bse_list_leaves_nse_behaviour_alone(kd, monkeypatch):
    def boom(exchange):
        if exchange == "BSE":
            raise RuntimeError("down")
        return NSE
    monkeypatch.setattr(kd._kite, "instruments", boom)
    assert kd.resolve("RELIANCE") == ("NSE", "RELIANCE")
    assert kd.resolve("NSE") is None


def test_screener_code_falls_back_to_kites_bse_list(kd):
    from services.indian_data.symbol_mapping import get_bse_token
    assert get_bse_token("NSE") == "544937"
    assert get_bse_token("BSE:NSE") == "544937"
    assert get_bse_token("RELIANCE") is not None  # static table still wins
