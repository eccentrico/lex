"""Web tools with source discipline: keyless search, ranked, plus fetch-as-text.

A raw DuckDuckGo list treats a SEBI filing and a stock-tip blog as equals. The
research passes are told to weigh evidence, so they need to know which is
which — every result carries its domain, a source tier and any date we can
recover.
"""
import logging
import os
import re
import threading
import time
from html.parser import HTMLParser
from urllib.parse import urlparse

import requests

from lex.tools.common import _ok, _err

logger = logging.getLogger(__name__)

_UA = {"User-Agent": "Mozilla/5.0 (lex-agent)"}
_MAX_CHARS = 8000

# tier -> (rank, domains). Lower rank sorts first. Rank is also what the model
# sees, so it can say "this is a forum claim, not a filing" without guessing.
_TIERS = {
    "primary": (0, (
        "nseindia.com", "bseindia.com", "sebi.gov.in", "rbi.org.in",
        "mca.gov.in", "irdai.gov.in", "trai.gov.in", "pib.gov.in",
        "screener.in", "annualreports.com")),
    "press": (1, (
        "moneycontrol.com", "economictimes.indiatimes.com", "livemint.com",
        "business-standard.com", "thehindubusinessline.com",
        "financialexpress.com", "ndtvprofit.com", "cnbctv18.com",
        "bloomberg.com", "reuters.com", "ft.com", "business-today.in",
        "bqprime.com", "zeebiz.com", "thehindu.com")),
    "aggregator": (3, (
        "reddit.com", "quora.com", "tradingview.com", "stocktwits.com",
        "medium.com", "blogspot.com", "wordpress.com", "facebook.com",
        "x.com", "twitter.com", "youtube.com", "telegram.me", "t.me")),
}
_DEFAULT_TIER = ("other", 2)  # everything unrecognised sits between press and forums

# DDGS takes a coarse time bucket, not a day count.
_TIME_LIMITS = ((1, "d"), (7, "w"), (31, "m"), (366, "y"))

_DATE_IN_URL = re.compile(r"/(20\d{2})[/-](\d{1,2})(?:[/-](\d{1,2}))?")
_DATE_IN_TEXT = re.compile(
    r"\b(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+20\d{2}"
    r"|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+20\d{2}"
    r"|20\d{2}-\d{2}-\d{2})\b")


def _ddgs():
    from ddgs import DDGS
    return DDGS()


def domain_of(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def classify_source(url: str) -> tuple[str, int]:
    """(tier, rank) for a URL — matches on domain suffix so subdomains count."""
    host = domain_of(url)
    if not host:
        return _DEFAULT_TIER
    for tier, (rank, domains) in _TIERS.items():
        if any(host == d or host.endswith("." + d) for d in domains):
            return tier, rank
    return _DEFAULT_TIER


def _date_hint(result: dict) -> str | None:
    """Best-effort publication date: the feed's own field, the URL, then the text."""
    for key in ("date", "published", "publishedDate"):
        if result.get(key):
            return str(result[key])
    url_match = _DATE_IN_URL.search(str(result.get("href") or result.get("url") or ""))
    if url_match:
        year, month, day = url_match.groups()
        return f"{year}-{int(month):02d}" + (f"-{int(day):02d}" if day else "")
    text_match = _DATE_IN_TEXT.search(str(result.get("body") or ""))
    return text_match.group(1) if text_match else None


def _time_limit(days) -> str | None:
    if not days:
        return None
    try:
        days = int(days)
    except (TypeError, ValueError):
        return None
    for threshold, bucket in _TIME_LIMITS:
        if days <= threshold:
            return bucket
    return None


def rank_results(results: list) -> list:
    """Annotate with domain/tier/date and sort primary sources first.

    Sort is stable, so within a tier DuckDuckGo's own relevance order survives.
    """
    annotated = []
    for result in results or []:
        if not isinstance(result, dict):
            continue
        url = str(result.get("href") or result.get("url") or "")
        tier, rank = classify_source(url)
        annotated.append({**result, "domain": domain_of(url), "source_tier": tier,
                          "source_rank": rank, "date_hint": _date_hint(result)})
    return sorted(annotated, key=lambda r: r["source_rank"])


# ddgs defaults to backend="auto", which fans a single query out across its
# whole engine pool hunting for max_results — 8-12 sequential HTTP round trips
# and 10-20s for one call. A comma-separated list looks like the fix and isn't:
# ddgs runs those engines concurrently and waits with
# return_when="FIRST_EXCEPTION", so one fast-failing engine discards whatever
# the others still had in flight ("yahoo" and "bing" each return results where
# "yahoo,bing" returns none). So: one engine per call, ours in order. The
# healthy path is still a single round trip; the list only costs anything when
# an engine is blocking us, which is exactly when we want the next one.
#
# Every name here must be a real ddgs engine. An unrecognised one does not
# raise — ddgs silently resolves it to the ENTIRE engine pool, which is the
# "auto" cascade this pinning exists to avoid ("bing" is not a ddgs engine and
# did exactly that). test_web.py guards the list against that.
_BACKENDS = ("yahoo", "duckduckgo", "startpage")


# One dead engine can hold the whole call open. ddgs gives up on a straggler
# after its own 5s wait, but the ThreadPoolExecutor still joins the thread when
# its `with` block exits, so we pay the full stalled connect and get nothing for
# it (measured: 75s on startpage, 2026-08-26). We cannot cancel that thread —
# we can decline to start the next one. ponytail: a whole-call budget, not a
# per-engine one, because the per-engine cost is exactly what we don't control.
_SEARCH_BUDGET_SECONDS = 25.0


# The keyless engines rate-limit per IP, and agent.run now fires a turn's tool
# calls concurrently — so a research pass asking for five searches hit them all
# at once and got five misses. Measured 2026-08-26: two sequential probes
# returned 5 results each; the same engines inside a live run missed 73 of 73.
# One search at a time, spaced, is the price of a keyless backend.
#
# ponytail: a process-global gate, so it does not help two `lex` processes, and
# it serialises search against itself but NOT against other tools — quotes and
# fundamentals still overlap it. A keyed API (SERPER_API_KEY) is the real fix
# and would let this go back to full concurrency.
# Read per call, not frozen at import: the test suite sets it to 0 (see
# tests/conftest.py) so 250-odd tests don't sit through a real second each.
_DEFAULT_MIN_INTERVAL = 1.0
_rate_lock = threading.Lock()
_last_search = 0.0


def _min_interval() -> float:
    return float(os.environ.get("LEX_SEARCH_MIN_INTERVAL", _DEFAULT_MIN_INTERVAL))


def _rate_limit() -> None:
    global _last_search
    with _rate_lock:
        wait = _last_search + _min_interval() - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_search = time.monotonic()


def _search(query: str, n: int, limit: str | None) -> list:
    """First engine that answers wins; raise the last failure if none do."""
    _rate_limit()   # once per logical search; the backends are separate hosts
    deadline = time.monotonic() + _SEARCH_BUDGET_SECONDS
    last = None
    for backend in _BACKENDS:
        try:
            return _ddgs().text(query, max_results=n, backend=backend,
                                **({"timelimit": limit} if limit else {}))
        except TypeError:  # older ddgs without timelimit/backend kwargs
            logger.warning("ddgs rejected timelimit/backend kwarg; retrying without it")
            return _ddgs().text(query, max_results=n)
        except Exception as e:
            logger.info("web_search backend %s answered nothing: %s", backend, e)
            last = e
            if time.monotonic() >= deadline:
                logger.info("web_search budget spent after %s; skipping the rest",
                            backend)
                break
    raise last or RuntimeError("no search backends configured")


def handle_web_search(args: dict) -> str:
    try:
        raw = _search(args["query"], int(args.get("limit", 5)),
                      _time_limit(args.get("days")))
        return _ok(rank_results(raw))
    except Exception as e:
        # ddgs raises the same "No results found." whether an engine blocked us
        # or the query genuinely matched nothing, and we can't tell them apart.
        # Say so: a research pass that reads a bare error as "the web is silent
        # on this" writes a report with a hole it never declares.
        return _err(f"web search unavailable ({e}) — no engine answered. Treat "
                    "this topic as un-researched and say so; it is not evidence "
                    "of absence.")


class _Text(HTMLParser):
    _SKIP = {"script", "style", "noscript"}
    _DATE_META = {"article:published_time", "og:published_time",
                  "publishdate", "date", "dc.date", "pubdate"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self._skip = [], 0
        self.published = None

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        elif tag == "meta" and self.published is None:
            attrs = dict(attrs)
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            if key in self._DATE_META and attrs.get("content"):
                self.published = attrs["content"]
        elif tag == "time" and self.published is None:
            datetime_attr = dict(attrs).get("datetime")
            if datetime_attr:
                self.published = datetime_attr

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data.strip())


def handle_web_fetch(args: dict) -> str:
    try:
        url = args["url"]
        r = requests.get(url, headers=_UA, timeout=15)
        r.raise_for_status()
        p = _Text()
        p.feed(r.text)
        text = " ".join(p.parts)
        tier, rank = classify_source(url)
        return _ok({"url": url, "domain": domain_of(url), "source_tier": tier,
                    "source_rank": rank, "published": p.published,
                    "truncated": len(text) > _MAX_CHARS,
                    "text": text[:_MAX_CHARS]})
    except Exception as e:
        return _err(e)
