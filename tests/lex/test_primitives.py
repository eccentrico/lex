"""Primitives cache: slow accounting figures kept long, ratios repriced live."""
from services.indian_data import primitives

# TCS as Screener reports it (2026-08-26): the numbers this was derived against.
_TCS = {"currentPrice": 2270.0, "trailingPE": 16.50, "marketCap": 8.213e12,
        "bookValue": 303.0, "returnOnEquity": 0.477, "roce": 0.565,
        "dividendYield": 0.016, "as_of": "2026-06-30"}


def test_primitives_recover_eps_and_share_count():
    p = primitives.from_metrics(_TCS, "TCS")
    assert abs(p["epsTTM"] - 2270.0 / 16.50) < 1e-6
    assert abs(p["sharesOutstanding"] - 8.213e12 / 2270.0) < 1
    assert p["currency"] == "INR"          # required, never inferred
    assert p["derivation"] == "inverted-from-reported-ratios"


def test_repricing_moves_only_the_price_dependent_ratios():
    """The whole point: PE and market cap track the live quote, ROE does not."""
    p = primitives.from_metrics(_TCS, "TCS")
    at_old = primitives.ratios(p, 2270.0)
    at_new = primitives.ratios(p, 2497.0)          # +10%
    assert abs(at_old["trailingPE"] - 16.50) < 0.05
    assert abs(at_new["trailingPE"] / at_old["trailingPE"] - 1.10) < 0.01
    assert abs(at_new["marketCap"] / at_old["marketCap"] - 1.10) < 0.01
    assert at_new["returnOnEquity"] == at_old["returnOnEquity"] == 0.477
    assert at_new["_financials_as_of"] == "2026-06-30"


def test_a_currency_mismatch_is_caught_before_it_is_cached():
    """The INFY failure: statements in USD, price in INR, PE comes out ~94x too
    high and looks entirely plausible. EPS/BVPS vs reported ROE catches it."""
    infy_usd = {"currentPrice": 1120.0, "trailingPE": 1364.0,   # PE from USD earnings
                "marketCap": 4.536e12, "bookValue": 236.0,
                "returnOnEquity": 0.32}
    p = primitives.from_metrics(infy_usd, "INFY")
    problems = primitives.check(p, "INFY")
    assert problems and "apart" in problems[0]


def test_a_healthy_payload_passes_the_same_check():
    assert primitives.check(primitives.from_metrics(_TCS, "TCS"), "TCS") == []


def test_no_price_means_no_primitives_rather_than_wrong_ones():
    assert primitives.from_metrics({"trailingPE": 16.5}, "X") is None


def test_ratios_without_a_price_omit_the_priced_half():
    p = primitives.from_metrics(_TCS, "TCS")
    out = primitives.ratios(p, None)
    assert "returnOnEquity" in out
    assert not any(k in out for k in ("trailingPE", "marketCap", "currentPrice"))
