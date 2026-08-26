import json

import pytest

from lex.tools import web


class FakeDDGS:
    """Records the kwargs it was called with; returns whatever it was seeded."""
    last_kwargs = None

    def __init__(self, results=None):
        self.results = results if results is not None else [
            {"title": "t", "href": "http://x", "body": "b"}] * 10

    def text(self, q, max_results=5, timelimit=None, backend=None):
        FakeDDGS.last_kwargs = {"q": q, "max_results": max_results,
                                "timelimit": timelimit, "backend": backend}
        return self.results[:max_results]


def _search(monkeypatch, results=None, **args):
    monkeypatch.setattr(web, "_ddgs", lambda: FakeDDGS(results))
    out = json.loads(web.handle_web_search({"query": "nifty", **args}))
    assert out["success"], out
    return out["data"]


def test_web_search_respects_limit(monkeypatch):
    assert len(_search(monkeypatch, limit=3)) == 3


def test_web_search_pins_one_backend_per_call(monkeypatch):
    """ddgs's "auto" fans out across its whole pool (10+ requests per call),
    and a comma-list drops in-flight results when any engine raises — so one
    named engine per call. Regression guard for both."""
    _search(monkeypatch)
    assert FakeDDGS.last_kwargs["backend"] == web._BACKENDS[0]
    assert "," not in FakeDDGS.last_kwargs["backend"]


def test_web_search_falls_through_to_the_next_backend(monkeypatch):
    """The reason we hand-roll the loop: one blocked engine must not sink the
    call while a healthy one is sitting behind it in the list."""
    tried = []

    class FlakyDDGS:
        def text(self, q, max_results=5, timelimit=None, backend=None):
            tried.append(backend)
            if backend != web._BACKENDS[-1]:
                raise RuntimeError("No results found.")
            return [{"title": "t", "href": "https://nseindia.com/a"}]

    monkeypatch.setattr(web, "_ddgs", lambda: FlakyDDGS())
    out = json.loads(web.handle_web_search({"query": "x"}))
    assert out["success"] and tried == list(web._BACKENDS)


def test_web_search_says_unavailable_rather_than_empty(monkeypatch):
    """Every engine blocked reads identically to "nothing matched" out of ddgs;
    a pass that takes that for absence of evidence writes a silent hole."""
    class DeadDDGS:
        def text(self, q, **kw):
            raise RuntimeError("No results found.")

    monkeypatch.setattr(web, "_ddgs", lambda: DeadDDGS())
    out = json.loads(web.handle_web_search({"query": "x"}))
    assert not out["success"] and "un-researched" in out["error"]


@pytest.mark.parametrize("url,tier", [
    ("https://www.nseindia.com/companies/x", "primary"),
    ("https://sebi.gov.in/order.html", "primary"),
    ("https://www.moneycontrol.com/news/x.html", "press"),
    ("https://economictimes.indiatimes.com/markets/x", "press"),
    ("https://old.reddit.com/r/IndiaInvestments/x", "aggregator"),
    ("https://some-random-blog.in/post", "other"),
    ("not a url at all", "other"),
])
def test_source_classification(url, tier):
    assert web.classify_source(url)[0] == tier


def test_results_ranked_primary_first_and_annotated(monkeypatch):
    results = [
        {"title": "forum take", "href": "https://reddit.com/r/x"},
        {"title": "press", "href": "https://www.moneycontrol.com/news/y"},
        {"title": "filing", "href": "https://nseindia.com/z"},
        {"title": "blog", "href": "https://randomsite.co/p"},
    ]
    ranked = _search(monkeypatch, results, limit=4)
    assert [r["source_tier"] for r in ranked] == ["primary", "press", "other", "aggregator"]
    assert ranked[0]["domain"] == "nseindia.com"
    assert ranked[0]["source_rank"] < ranked[-1]["source_rank"]


def test_ranking_is_stable_within_a_tier(monkeypatch):
    results = [{"title": "first", "href": "https://livemint.com/a"},
               {"title": "second", "href": "https://moneycontrol.com/b"}]
    assert [r["title"] for r in _search(monkeypatch, results)] == ["first", "second"]


def test_date_hint_from_field_url_then_body(monkeypatch):
    results = [
        {"href": "https://nseindia.com/a", "date": "2026-07-01"},
        {"href": "https://moneycontrol.com/news/2026/07/11/story.html"},
        {"href": "https://moneycontrol.com/x", "body": "Published 3 Jul 2026 by staff"},
        {"href": "https://moneycontrol.com/y", "body": "no date anywhere"},
    ]
    hints = [r["date_hint"] for r in _search(monkeypatch, results, limit=4)]
    assert hints[0] == "2026-07-01"
    assert "2026-07-11" in hints and "3 Jul 2026" in hints
    assert None in hints


@pytest.mark.parametrize("days,bucket", [
    (1, "d"), (5, "w"), (30, "m"), (200, "y"), (5000, None), (None, None),
    ("garbage", None),
])
def test_recency_window_maps_to_a_ddgs_bucket(monkeypatch, days, bucket):
    _search(monkeypatch, days=days)
    assert FakeDDGS.last_kwargs["timelimit"] == bucket


def test_search_survives_a_ddgs_without_timelimit(monkeypatch):
    class OldDDGS:
        def text(self, q, max_results=5):
            return [{"title": "t", "href": "https://nseindia.com/a"}]
    monkeypatch.setattr(web, "_ddgs", lambda: OldDDGS())
    out = json.loads(web.handle_web_search({"query": "x", "days": 7}))
    assert out["success"] and out["data"][0]["source_tier"] == "primary"


def test_search_error_is_enveloped(monkeypatch):
    monkeypatch.setattr(web, "_ddgs", lambda: (_ for _ in ()).throw(OSError("offline")))
    assert not json.loads(web.handle_web_search({"query": "x"}))["success"]


def _fetch(monkeypatch, html, url="https://www.moneycontrol.com/news/x"):
    class R:
        text = html
        def raise_for_status(self): pass
    monkeypatch.setattr(web.requests, "get", lambda *a, **k: R())
    out = json.loads(web.handle_web_fetch({"url": url}))
    assert out["success"], out
    return out["data"]


def test_web_fetch_strips_html(monkeypatch):
    data = _fetch(monkeypatch,
                  "<html><script>x=1</script><body><h1>Hi</h1>"
                  "<p>News &amp; views</p></body></html>")
    assert "Hi" in data["text"] and "News & views" in data["text"]
    assert "script" not in data["text"] and "x=1" not in data["text"]


def test_web_fetch_reports_source_and_published_date(monkeypatch):
    data = _fetch(monkeypatch,
                  '<html><head><meta property="article:published_time" '
                  'content="2026-07-11T08:00:00Z"></head><body>Story</body></html>')
    assert data["published"] == "2026-07-11T08:00:00Z"
    assert data["source_tier"] == "press" and data["domain"] == "moneycontrol.com"
    assert data["truncated"] is False


def test_web_fetch_falls_back_to_a_time_element(monkeypatch):
    data = _fetch(monkeypatch,
                  '<html><body><time datetime="2026-06-02">June 2</time>Story</body></html>')
    assert data["published"] == "2026-06-02"


def test_web_fetch_flags_truncation(monkeypatch):
    data = _fetch(monkeypatch, "<html><body>" + ("word " * 5000) + "</body></html>")
    assert data["truncated"] is True and len(data["text"]) == web._MAX_CHARS


def test_web_fetch_error(monkeypatch):
    def boom(*a, **k):
        raise OSError("no network")
    monkeypatch.setattr(web.requests, "get", boom)
    assert not json.loads(web.handle_web_fetch({"url": "http://x"}))["success"]


def test_every_configured_backend_is_a_real_single_engine():
    """The failure this catches is silent: ddgs resolves an unknown backend
    name to its whole engine pool rather than raising, turning one pinned
    request into the 8-12 engine "auto" cascade. Reaches into ddgs internals
    on purpose — there is no public way to ask.
    """
    from ddgs.ddgs import DDGS
    ddgs = DDGS()
    known = {e.name for e in ddgs._get_engines("text", "auto")}
    for backend in web._BACKENDS:
        assert backend in known, f"{backend} is not a ddgs engine"
        resolved = [e.name for e in ddgs._get_engines("text", backend)]
        assert resolved == [backend], f"{backend} resolved to {resolved}"


def test_a_stalled_engine_does_not_drag_the_whole_chain(monkeypatch):
    """ddgs cannot be made to abandon a hung engine, so the guard is to stop
    starting new ones once the call has already spent its budget.

    Budget of 0 stands in for "the first engine already burned it" — patching
    time.monotonic would reach the stdlib module every thread shares.
    """
    tried = []

    class SlowDDGS:
        def text(self, q, max_results=5, timelimit=None, backend=None):
            tried.append(backend)
            raise RuntimeError("ConnectError")

    monkeypatch.setattr(web, "_SEARCH_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(web, "_ddgs", lambda: SlowDDGS())
    assert not json.loads(web.handle_web_search({"query": "x"}))["success"]
    assert tried == [web._BACKENDS[0]], "should not have started the others"


def test_concurrent_searches_are_spaced_not_bursted(monkeypatch):
    """agent.run runs a pass's tool calls concurrently, so five searches used to
    hit one keyless engine simultaneously and all five missed. Gate is per
    logical search — the fallback backends are separate hosts.

    Real (tiny) sleeps: web.time is the stdlib module, so patching monotonic or
    sleep on it would reach every thread in the process, pytest included.
    """
    import time as _t
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("LEX_SEARCH_MIN_INTERVAL", "0.05")
    monkeypatch.setattr(web, "_last_search", 0.0)
    starts = []

    class OneShot:
        def text(self, q, max_results=5, timelimit=None, backend=None):
            starts.append(_t.monotonic())
            return [{"title": "t", "href": "https://nseindia.com/a"}]

    monkeypatch.setattr(web, "_ddgs", lambda: OneShot())
    with ThreadPoolExecutor(max_workers=4) as pool:   # the burst that broke it
        outs = list(pool.map(lambda _: web.handle_web_search({"query": "x"}), range(4)))

    assert all(json.loads(o)["success"] for o in outs)
    gaps = [b - a for a, b in zip(sorted(starts), sorted(starts)[1:])]
    assert all(g >= 0.04 for g in gaps), gaps      # spaced, not simultaneous
