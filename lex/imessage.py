"""iMessage channel: JSON lines on stdin/stdout, spoken to by bridge/.

The bridge (bridge/src, TypeScript) owns the Photon connection and the sender
allowlist; this process owns the conversation. Protocol, one JSON object per line:

    bridge -> lex   {"id": "<message id>", "text": "<what the user typed>"}
    lex -> bridge   {"id": "<same id>",   "text": "<reply>", "react": "<tapback>",
                     "images": ["<file name>", ...]}

`react` is optional: one of REACTIONS, chosen by the model through the `react`
tool, applied by the bridge to the user's message.

`images` is optional: bare PNG file names inside lex.charts.charts_dir(), made by
the `chart` tool. The bridge sends them after the text, only from that directory
(names, never paths), and deletes each once sent.

Messages are answered one at a time, in order. stdout carries the protocol and
nothing else — anything that prints stray text is pointed at stderr.

There are no slash commands on this channel: every message, including one that
happens to start with "/", goes to the model as plain text. The two things a
command used to do that a tool couldn't (a fresh conversation, a tapback) are
the phone-only `new_conversation` and `react` tools below.

Tool set: market data, research and read-only watchlist status. Portfolio,
order book, thesis notes, memory writes and watchlist edits stay terminal-only:
web content a research pass reads must never be able to reach anything stateful
or private from a channel that a phone number is the only credential for.
"""
import json
import logging
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from lex import chart_data, chart_technical, charts, chat, indicators, llm, sessions
from lex.paths import lex_home
from lex.tools.common import _err, _ok

logger = logging.getLogger(__name__)

CHANNEL = "imessage"

PHONE_TOOL_NAMES = frozenset({
    "symbol_search", "market_quote", "price_history", "market_overview",
    "fundamentals", "market_events", "corporate_actions", "ownership_signals",
    "peer_comparison", "technicals", "web_search", "web_fetch",
    "fund_search", "fund_quote", "fund_history",
    "deep_research", "research_history", "research_get",
    "fund_research", "fund_research_history", "fund_research_get",
    "watchlist_status", "mf_watchlist_status"})

# iMessage's native tapbacks; bridge/src/format.ts maps each to its emoji.
REACTIONS = ("love", "like", "dislike", "laugh", "emphasize", "question")

# How much history the model sees. The session file keeps everything; this only
# bounds what a never-ending text thread feeds back into every request.
MAX_HISTORY = 40

# Images per reply: enough for "show me X vs Y", not a flood of bubbles.
MAX_IMAGES = 3

@dataclass
class State:
    session: Path
    messages: list = field(default_factory=list)
    reaction: str | None = None   # tapback chosen this turn, sent with the reply
    reset: bool = False           # new_conversation was called: start fresh after this turn
    images: list = field(default_factory=list)   # chart files made this turn, sent after the text


def reaction_tool(state: State) -> dict:
    """The phone-only `react` tool: records a tapback on `state` for the bridge."""
    def handler(args: dict, **kwargs) -> str:
        kind = str(args.get("kind", "")).strip().lower()
        if kind not in REACTIONS:
            return _err(f"kind must be one of: {', '.join(REACTIONS)}")
        state.reaction = kind
        return _ok({"queued": kind, "note": "applied to the user's message with your reply"})
    return {"react": {
        "schema": {
            "name": "react",
            "description": ("Add an iMessage tapback to the user's message, sent along with "
                            "your reply (never instead of it). At most one per turn, and only "
                            "when it says something words wouldn't: like = noted/done, "
                            "emphasize = urgent or surprising, question = you need them to "
                            "clarify, laugh = genuine humour, love/dislike = rarely. Most "
                            "turns need none."),
            "parameters": {"type": "object", "properties": {
                "kind": {"type": "string", "enum": list(REACTIONS)}},
                "required": ["kind"]},
        },
        "handler": handler}}


def conversation_tool(state: State) -> dict:
    """The phone-only `new_conversation` tool: the old /new, asked for in words."""
    def handler(args: dict, **kwargs) -> str:
        state.reset = True
        return _ok({"queued": True, "note": "a fresh conversation starts after this reply; "
                    "confirm briefly and do not rely on earlier messages"})
    return {"new_conversation": {
        "schema": {
            "name": "new_conversation",
            "description": ("Clear this phone conversation's history and start fresh after "
                            "your reply. Only when the user clearly asks to start over / "
                            "reset / forget this thread; saved research and memory are not "
                            "touched."),
            "parameters": {"type": "object", "properties": {}},
        },
        "handler": handler}}


def chart_tool(state: State) -> dict:
    """The phone-only `chart` tool: renders an image the bridge sends with the reply."""
    def handler(args: dict, **kwargs) -> str:
        kind = str(args.get("kind", "")).strip().lower()
        if kind not in ("price", "line", "bar", "technical"):
            return _err("kind must be one of: price, line, bar, technical")
        if len(state.images) >= MAX_IMAGES:
            return _err(f"at most {MAX_IMAGES} charts per reply")
        try:
            if kind == "price":
                made = charts.render_price(args.get("symbol", ""), args.get("days", 365))
            elif kind == "technical":
                made = chart_technical.render_technical(args)
            else:
                made = charts.render_spec(args)
        except charts.ChartError as e:
            return _err(str(e))
        except Exception as e:
            logger.exception("chart render failed")
            return _err(f"could not draw the chart: {e}")
        state.images.append(made["file"])
        return _ok({**made["summary"], "queued": True,
                    "note": "; ".join(filter(None, [made["summary"].get("note"),
                            "the image is sent after your text; you cannot see it, so state the "
                            "key figures in words"]))})
    return {"chart": {
        "schema": {
            "name": "chart",
            "description": (
                "Draw a chart image from live data and send it after your reply. You choose the "
                "kind and what it shows; the tool fetches every number itself (never supply data) "
                "and returns the key figures, which you must state in words. One unit per chart.\n"
                "kind=price: one stock or index, closing price with 50/200-day averages "
                "(symbol, days 30-1825, default 365).\n"
                "kind=technical: one stock or index with technical indicators you name: overlays on "
                "the price (Bollinger bands, EMA/SMA, Keltner, Ichimoku, SuperTrend, VWAP...) and "
                "panels under it (RSI, MACD, Stochastic, ADX, volume/OBV...); at most 3 overlays and "
                "2 panels. Give days, or start (and optional end) as YYYY-MM-DD. The tool computes "
                "every indicator and returns the readings: never calculate an indicator yourself. "
                "If unsure of a name or its parameters, call chart_catalog first. Readings describe "
                "the past; they are not buy or sell signals.\n"
                "kind=line: 2-4 series on one chart. Price series (source=price, e.g. ITC vs "
                "RELIANCE vs NIFTY 50) are rebased to 100 so they compare as returns; or "
                "reported-figure series over time.\n"
                "kind=bar: reported figures by period, grouped when there are several series "
                "(source=fundamental). Metrics: revenue, operating_profit, net_profit, "
                "pre_tax_profit (₹ crore); operating_margin, tax_rate (%); eps (₹). annual (default "
                "6 years) or quarterly (default 8). Banks report revenue and operating profit too. "
                "Figures are consolidated, from Screener; mixing units or mixing prices with "
                "reported figures is refused."),
            "parameters": {"type": "object", "properties": {
                "kind": {"type": "string", "enum": ["price", "line", "bar", "technical"]},
                "symbol": {"type": "string",
                           "description": "kind=price or technical: NSE symbol or index, e.g. ITC"},
                "days": {"type": "integer", "minimum": charts.MAX_POINTS_DAYS[0],
                         "maximum": charts.MAX_POINTS_DAYS[1],
                         "description": "window for price, technical and price-series charts"},
                "start": {"type": "string", "description": "kind=technical: first day, YYYY-MM-DD"},
                "end": {"type": "string", "description": "kind=technical: last day, default today"},
                "indicators": {"type": "array", "minItems": 1, "maxItems": chart_technical.MAX_INDICATORS,
                               "description": "kind=technical: what to draw",
                               "items": {"type": "object", "properties": {
                                   "name": {"type": "string",
                                            "description": "e.g. BBANDS, RSI, MACD, EMA, STOCH, ADX"},
                                   "params": {"type": "object",
                                              "description": "optional, e.g. {\"period\": 20}"}},
                                   "required": ["name"]}},
                "series": {"type": "array", "minItems": 1, "maxItems": 4,
                           "description": "kind=line or bar: what to plot",
                           "items": {"type": "object", "properties": {
                               "source": {"type": "string", "enum": ["price", "fundamental"]},
                               "symbol": {"type": "string",
                                          "description": "NSE symbol or index, e.g. ITC, NIFTY 50"},
                               "metric": {"type": "string", "enum": list(chart_data.METRICS),
                                          "description": "source=fundamental only"},
                               "frequency": {"type": "string", "enum": ["annual", "quarterly"]},
                               "periods": {"type": "integer", "minimum": 2, "maximum": 12}},
                               "required": ["source", "symbol"]}}},
                "required": ["kind"]},
        },
        "handler": handler}}


def catalog_tool() -> dict:
    """The phone-only `chart_catalog` tool: look up indicators for the chart tool. Read-only."""
    def handler(args: dict, **kwargs) -> str:
        try:
            found = indicators.search(str(args.get("query", "")))
        except charts.ChartError as e:
            return _err(str(e))
        return _ok({
            "matches": [{"name": s.name, "title": s.title, "group": s.group,
                         "drawn": "on the price" if s.placement == "overlay" else "in a panel under it",
                         "parameters": s.params, "outputs": [o.name for o in s.outputs]} for s in found],
            "note": ("pass name and optional params to chart(kind=technical). Parameter words like "
                     "period, window or length work; for BBANDS, std sets the band width; matype takes "
                     "sma, ema, wma... An empty result means we don't offer it: say so, and offer the "
                     "nearest one.")})
    return {"chart_catalog": {
        "schema": {
            "name": "chart_catalog",
            "description": ("Search the technical indicators the chart tool can draw (about 150, "
                            "from TA-Lib): by name, alias or idea, e.g. 'bollinger', 'momentum', "
                            "'channel', 'volume'. Returns each one's exact name, parameters with "
                            "defaults and where it is drawn. An empty query lists the common ones."),
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
        },
        "handler": handler}}


def phone_only_tools(state: State) -> dict:
    """Tools that exist only on this channel and act on its per-turn state."""
    return {**reaction_tool(state), **conversation_tool(state), **chart_tool(state), **catalog_tool()}


def plain(text: str) -> str:
    """Markdown -> something that reads cleanly in a message bubble."""
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", text)
    text = re.sub(r"(\*\*|__)(.+?)\1", r"\2", text)
    text = text.replace("`", "")
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def trim(messages: list, limit: int = MAX_HISTORY) -> list:
    """Last `limit` messages, never starting on an assistant turn."""
    out = messages[-limit:]
    while out and out[0].get("role") != "user":
        out = out[1:]
    return out


def _pointer() -> Path:
    return lex_home() / "imessage_session"


def open_state() -> State:
    """Resume the phone conversation across restarts, else start one."""
    try:
        name = _pointer().read_text(encoding="utf-8").strip()
    except OSError:
        name = ""
    path = sessions._dir() / name if name else None
    if path is not None and path.is_file():
        return State(session=path, messages=[
            m for m in sessions.load(path) if m.get("role") in ("user", "assistant")])
    return _fresh()


def _fresh() -> State:
    session = sessions.new_session()
    _pointer().write_text(session.name, encoding="utf-8")
    return State(session=session)


def handle(client, model, state: State, tools: dict, text: str) -> str:
    """One inbound message -> one reply string. Never raises."""
    text = (text or "").strip()
    state.reaction, state.reset, state.images = None, False, []
    if not text:
        return ""
    try:
        state.messages[:] = trim(state.messages)
        reply = plain(chat.take_turn(client, model, state, text, tools, channel=CHANNEL))
        if state.reset:
            fresh = _fresh()
            state.session, state.messages = fresh.session, []
            state.reset = False
        return reply
    except Exception:
        logger.exception("imessage turn failed")
        state.reaction, state.reset, state.images = None, False, []
        return "Something went wrong on my side — try again in a moment."


def serve(client, model, state: State, tools: dict, inp, out) -> None:
    """Answer protocol lines from `inp` until it closes."""
    for raw in inp:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
            mid, text = msg["id"], msg.get("text", "")
        except (json.JSONDecodeError, KeyError, TypeError):
            logger.warning("ignoring malformed protocol line")
            continue
        reply = handle(client, model, state, tools, text)
        payload = {"id": mid, "text": reply}
        if state.reaction:
            payload["react"] = state.reaction
        if state.images:
            payload["images"] = list(state.images)
        out.write(json.dumps(payload) + "\n")
        out.flush()


def main() -> None:
    from dotenv import load_dotenv
    load_dotenv()
    from lex.repl import configure_logging
    configure_logging()
    out = sys.stdout
    sys.stdout = sys.stderr  # a stray print must never corrupt the protocol
    from lex.tools import TOOLS
    state = open_state()
    tools = {k: v for k, v in TOOLS.items() if k in PHONE_TOOL_NAMES}
    tools.update(phone_only_tools(state))
    serve(llm.make_client(), llm.default_model(), state, tools, sys.stdin, out)


if __name__ == "__main__":
    main()
