from services.indian_data import screener_tables as st

PAGE = """
<section id="profit-loss"><table>
 <tr><th></th><th>Mar 2024</th><th>Mar 2025</th><th>TTM</th></tr>
 <tr><td class="text">Sales&nbsp;+</td><td>67,932</td><td>75,323</td><td>77,255</td></tr>
 <tr><td>Sales growth</td><td>-4%</td><td>+11%</td><td></td></tr>
 <tr><td>OPM %</td><td>37%</td><td>34%</td><td>32%</td></tr>
 <tr><td>Net Profit+</td><td>20,751</td><td>35,052</td><td>21,018</td></tr>
 <tr><td>Raw PDF</td><td></td><td></td><td></td></tr>
</table></section>
<section id="shareholding"><table>
 <tr><th></th><th>Dec 2023</th><th>Mar 2024</th></tr>
 <tr><td>FIIs+</td><td>43.26%</td><td>42.1%</td></tr>
 <tr><td>No. of Shareholders</td><td>38,00,000</td><td>39,10,000</td></tr>
</table></section>
<section id="ratios"><p>no table here</p></section>
"""


def test_parse_keeps_labels_clean_and_values_aligned_to_periods():
    t = st.parse_tables(PAGE)
    pl = t["profit-loss"]
    assert pl["periods"] == ["Mar 2024", "Mar 2025", "TTM"]
    assert pl["rows"]["Sales"] == [67932.0, 75323.0, 77255.0]          # "+" and nbsp gone, commas gone
    assert pl["rows"]["Sales growth"] == [-4.0, 11.0, None]            # signs, % and blanks
    assert pl["rows"]["OPM %"] == [37.0, 34.0, 32.0]
    assert "Raw PDF" not in pl["rows"]                                 # rows with no numbers are dropped
    assert t["shareholding"]["rows"]["FIIs"] == [43.26, 42.1]
    assert t["shareholding"]["rows"]["No. of Shareholders"] == [3800000.0, 3910000.0]


def test_missing_or_tableless_sections_are_simply_absent():
    t = st.parse_tables(PAGE)
    assert "ratios" not in t and "quarters" not in t and st.parse_tables("<html></html>") == {}


def test_a_ragged_row_is_skipped_not_misaligned():
    html = ('<section id="quarters"><table><tr><th></th><th>Jun 2026</th><th>Sep 2026</th></tr>'
            '<tr><td>Sales+</td><td>1</td></tr><tr><td>EPS in Rs</td><td>2</td><td>3</td></tr></table></section>')
    assert st.parse_tables(html)["quarters"]["rows"] == {"EPS in Rs": [2.0, 3.0]}


def _stub(monkeypatch, html=PAGE, token="500875", fail=False):
    calls = []
    monkeypatch.setattr(st, "get_bse_token", lambda s: token)

    def fake(url, **kw):
        calls.append(url)
        if fail:
            raise RuntimeError("429")
        return type("R", (), {"text": html})()
    monkeypatch.setattr(st._screener, "_request_with_429_retry", fake)
    st._CACHE.clear()
    return calls


def test_get_tables_fetches_the_consolidated_page_once_then_caches(monkeypatch):
    calls = _stub(monkeypatch)
    assert st.get_tables("itc")["profit-loss"]["rows"]["Net Profit"][1] == 35052.0
    st.get_tables("ITC")
    assert len(calls) == 1 and calls[0].endswith("company/500875/consolidated/")


def test_failures_and_unknown_symbols_are_none_and_never_cached(monkeypatch):
    _stub(monkeypatch, fail=True)
    assert st.get_tables("ITC") is None and "ITC" not in st._CACHE
    _stub(monkeypatch, token=None)
    assert st.get_tables("NOPE") is None
    _stub(monkeypatch, html="<html></html>")
    assert st.get_tables("ITC") is None and "ITC" not in st._CACHE
