"""kite_data's re-auth path and quote keys — no network, no real Kite."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from services import kite_data as kd_module
from services.kite_data import _qkey, kite_data


class FakeKite:
    def __init__(self, quotes=None):
        self.token, self._quotes, self.asked = None, quotes or {}, []

    def set_access_token(self, token):
        self.token = token

    def quote(self, keys):
        self.asked = list(keys)
        return {k: self._quotes[k] for k in keys if k in self._quotes}


@pytest.fixture
def kd(tmp_path, monkeypatch):
    monkeypatch.setattr(kite_data, "_kite", FakeKite())
    monkeypatch.setattr(kite_data, "_access_token", "old")
    monkeypatch.setattr(kite_data, "_token_saved_at", datetime.now())
    monkeypatch.setattr(kite_data, "_token_file", str(tmp_path / "kite_tokens.json"))
    return kite_data


def _save_token(kd, token):
    ist = timezone(timedelta(hours=5, minutes=30))
    with open(kd._token_file, "w", encoding="utf-8") as f:
        json.dump({"access_token": token, "saved_at": datetime.now(ist).isoformat()}, f)


def _no_full_login(monkeypatch):
    def boom():
        raise AssertionError("full login should not have run")
    monkeypatch.setattr("services.kite_auth.get_or_renew_access_token", boom)


def test_qkey_keeps_exchange_qualified_symbols():
    assert _qkey("RELIANCE") == "NSE:RELIANCE"
    assert _qkey(" NIFTY 50 ") == "NSE:NIFTY 50"
    assert _qkey("NSE:TCS") == "NSE:TCS"
    assert _qkey("BSE:SENSEX") == "BSE:SENSEX"


def test_get_quotes_looks_sensex_up_on_bse(kd):
    kd._kite = FakeKite({"NSE:TCS": {"last_price": 100.0, "ohlc": {"close": 100.0}},
                         "BSE:SENSEX": {"last_price": 80000.0, "ohlc": {"close": 79000.0}}})
    out = kd.get_quotes(["TCS", "BSE:SENSEX"])
    assert kd._kite.asked == ["NSE:TCS", "BSE:SENSEX"]
    assert set(out) == {"TCS", "BSE:SENSEX"}
    assert out["BSE:SENSEX"]["last_price"] == 80000.0


def test_authenticate_adopts_a_token_another_process_saved(kd, monkeypatch):
    _no_full_login(monkeypatch)
    _save_token(kd, "refreshed")
    assert kd.authenticate() == "refreshed"
    assert kd._access_token == "refreshed" and kd._kite.token == "refreshed"


def test_authenticate_does_a_full_login_when_the_file_has_nothing_newer(kd, monkeypatch):
    _save_token(kd, "old")  # same token we already hold: it is the one that failed
    monkeypatch.setattr("services.kite_auth.get_or_renew_access_token", lambda: "fresh")
    assert kd.authenticate() == "fresh"
    assert kd._access_token == "fresh" and kd._kite.token == "fresh"


def test_authenticate_failure_is_reported_not_swallowed(kd, monkeypatch):
    def fail():
        raise RuntimeError("TOTP rejected")
    monkeypatch.setattr("services.kite_auth.get_or_renew_access_token", fail)
    with pytest.raises(RuntimeError, match="Authentication failed: TOTP rejected"):
        kd.authenticate()


def test_get_holdings_strict_raises_where_default_hides_the_failure(kd, monkeypatch):
    monkeypatch.setattr(kd, "_access_token", None)
    monkeypatch.setattr(kd, "authenticate", lambda: (_ for _ in ()).throw(RuntimeError("no login")))
    assert kd.get_holdings() == []
    with pytest.raises(RuntimeError, match="no login"):
        kd.get_holdings(strict=True)


def test_module_imports_the_real_auth_path():
    # authenticate() once imported a module that does not exist (auth.kite_auth)
    import importlib
    assert importlib.util.find_spec("services.kite_auth") is not None
    assert kd_module.kite_data is kite_data
