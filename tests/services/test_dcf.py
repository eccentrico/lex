import json

import pytest

from lex.tools import TOOLS
from services.valuation import dcf


def _cf(fcf_by_year, capex=-100.0, extra_ops=None):
    """Screener-shaped statements where FCF == the given value each March."""
    years = {f"Mar {y}": v for y, v in fcf_by_year.items()}
    return {
        "operating": {
            "Profit from operations": {k: f"{v - capex:,.0f}" for k, v in years.items()},
            "Working capital changes": {k: "0" for k in years},
            "Direct taxes": {k: "0" for k in years},
            "setAttributes": {"Mar 2099": "1"},          # junk column Screener emits
            **(extra_ops or {}),
        },
        "investing": {"Fixed assets purchased": {k: f"{capex:,.0f}" for k in years}},
    }


def _bs(debt="1,000", cash="400", period="Mar 2026"):
    return {"borrowings": {"Long term Borrowings": {period: debt},
                           "Lease Liabilities": {period: "100"}},
            "other_assets": {"Cash Equivalents": {period: cash}}}


def _enriched(fcf=None, price=100.0, mcap=1_000_000_000_000.0, **kw):
    fcf = fcf or {2023: 800, 2024: 900, 2025: 1000, 2026: 1100}
    return {"cash_flow": _cf(fcf, **kw), "balance_sheet": _bs(),
            "metrics": {"currentPrice": price, "marketCap": mcap}}


def test_fcf_is_built_from_screener_lines_and_skips_junk_columns():
    hist = dcf.fcf_history(_cf({2024: 900, 2025: 1000, 2026: 1100}))
    assert hist == [("Mar 2024", 900.0), ("Mar 2025", 1000.0), ("Mar 2026", 1100.0)]


def test_net_debt_uses_latest_period_with_every_line_filled():
    bs = _bs()
    bs["borrowings"]["Long term Borrowings"]["Sep 2026"] = "1,200"
    bs["borrowings"]["Lease Liabilities"]["Sep 2026"] = ""        # blank -> incomplete
    bs["other_assets"]["Cash Equivalents"]["Sep 2026"] = "500"
    net, debt, cash, period = dcf.net_debt_cr(bs)
    assert (net, debt, cash, period) == (700.0, 1100.0, 400.0, "Mar 2026")


def test_grid_shape_and_monotonic_in_growth_and_wacc():
    out = dcf.build_dcf("ACME", _enriched())
    g = out["grid"]
    assert g["growth_pct_columns"] == [4.0, 8.0, 12.0] and len(g["rows"]) == 3
    for row in g["rows"]:
        assert row["fair_value"] == sorted(row["fair_value"])            # more growth, more value
    mids = [r["fair_value"][1] for r in g["rows"]]
    assert mids == sorted(mids, reverse=True)                            # higher wacc, less value


def test_shares_and_per_share_math():
    # 1e12 / 100 = 1e10 shares = 1000 crore; base FCF = mean(900,1000,1100)=1000 cr
    out = dcf.build_dcf("ACME", _enriched(), growths=[0], waccs=[10], terminal_growth=0)
    assert out["assumptions"]["shares_cr"] == 1000.0
    assert out["assumptions"]["base_fcf_cr"] == 1000.0
    # flat 1000 cr forever at 10% = 10,000 cr EV; - 700 net debt = 9,300 cr / 1000 cr shares
    assert out["grid"]["rows"][0]["fair_value"] == [9.3]


def test_implied_growth_round_trips_the_grid():
    base = dcf.build_dcf("ACME", _enriched(), growths=[8], waccs=[11])
    price = base["grid"]["rows"][0]["fair_value"][0]
    out = dcf.build_dcf("ACME", _enriched(price=price, mcap=price * 1e10),
                        growths=[8], waccs=[11])
    assert out["market_implied_growth_pct"] == pytest.approx(8.0, abs=0.2)


def test_implied_growth_is_none_when_price_is_out_of_range():
    out = dcf.build_dcf("ACME", _enriched(price=1e6, mcap=1e16))
    assert out["market_implied_growth_pct"] is None


@pytest.mark.parametrize("symbol", ["HDFCBANK", "BAJFINANCE"])
def test_mapped_lenders_are_refused(symbol):
    with pytest.raises(dcf.DCFUnavailable, match="banks and lenders"):
        dcf.build_dcf(symbol, _enriched())


def test_unmapped_lender_is_caught_by_its_cash_flow_lines():
    e = _enriched(extra_ops={"Operating Deposits": {"Mar 2026": "5"}})
    with pytest.raises(dcf.DCFUnavailable, match="banks and lenders"):
        dcf.build_dcf("SOMEBANK", e)


def test_negative_base_fcf_is_refused_with_the_numbers():
    e = _enriched(fcf={2024: -300, 2025: -200, 2026: 100})
    with pytest.raises(dcf.DCFUnavailable, match="zero or negative"):
        dcf.build_dcf("ACME", e)


def test_base_fcf_override_rescues_a_negative_base_and_is_flagged():
    e = _enriched(fcf={2024: -300, 2025: -200, 2026: 100})
    out = dcf.build_dcf("ACME", e, base_fcf_cr=500)
    assert out["assumptions"]["base_fcf_cr"] == 500
    assert any(w.startswith("base_fcf_overridden") for w in out["warnings"])


def test_too_little_history_and_missing_data():
    with pytest.raises(dcf.DCFUnavailable, match="fiscal years"):
        dcf.build_dcf("ACME", _enriched(fcf={2025: 1000, 2026: 1100}))
    with pytest.raises(dcf.DCFUnavailable, match="no Screener"):
        dcf.build_dcf("ACME", {"metrics": {}, "cash_flow": None, "balance_sheet": None})
    with pytest.raises(dcf.DCFUnavailable, match="market cap"):
        dcf.build_dcf("ACME", _enriched(price=0))


@pytest.mark.parametrize("kw", [{"growths": [50]}, {"waccs": [3]}, {"terminal_growth": 9},
                                {"waccs": [3.5], "terminal_growth": 2.5},
                                {"waccs": [8], "terminal_growth": 7}])
def test_out_of_range_assumptions_are_rejected(kw):
    with pytest.raises(dcf.DCFUnavailable):
        dcf.build_dcf("ACME", _enriched(), **kw)


def test_warnings_always_flag_net_debt_and_flag_negative_and_capex_heavy():
    out = dcf.build_dcf("ACME", _enriched())
    assert any(w.startswith("net_debt_excludes_investments") for w in out["warnings"])
    lumpy = dcf.build_dcf("ACME", _enriched(fcf={2022: -50, 2023: 800, 2024: 900, 2025: 1000}))
    assert any(w.startswith("fcf_negative_in") and "Mar 2022" in w for w in lumpy["warnings"])
    heavy = dcf.build_dcf("ACME", _enriched(capex=-5000.0))
    assert any(w.startswith("capex_heavy") for w in heavy["warnings"])


def test_unmapped_sector_uses_default_wacc_and_says_so():
    out = dcf.build_dcf("ACME", _enriched())
    assert [r["wacc_pct"] for r in out["grid"]["rows"]] == [10.0, 11.0, 12.0]
    assert any(w.startswith("sector_unmapped") for w in out["warnings"])


def test_tool_is_registered_with_a_schema_and_never_flagged_guarded():
    tool = TOOLS["dcf_valuation"]
    assert tool["schema"]["name"] == "dcf_valuation"
    assert tool["schema"]["parameters"]["required"] == ["symbol"]
    assert not tool.get("guarded") and not tool.get("taints")


def test_tool_handler_wraps_results_and_refusals(monkeypatch):
    from services.indian_data import fundamental_service
    monkeypatch.setattr(fundamental_service, "get_enriched_fundamentals",
                        lambda s: _enriched())
    ok = json.loads(TOOLS["dcf_valuation"]["handler"]({"symbol": "acme"}))
    assert ok["success"] and ok["data"]["symbol"] == "ACME"
    bank = json.loads(TOOLS["dcf_valuation"]["handler"]({"symbol": "HDFCBANK"}))
    assert not bank["success"] and bank["error"].startswith("DCF unavailable")
    monkeypatch.setattr(fundamental_service, "get_enriched_fundamentals",
                        lambda s: (_ for _ in ()).throw(OSError("screener down")))
    down = json.loads(TOOLS["dcf_valuation"]["handler"]({"symbol": "ACME"}))
    assert not down["success"] and "screener down" in down["error"]
