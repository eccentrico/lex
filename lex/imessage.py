"""iMessage channel: JSON lines on stdin/stdout, spoken to by bridge/.

The bridge (bridge/src, TypeScript) owns the Photon connection and the sender
allowlist; this process owns the conversation. Protocol, one JSON object per line:

    bridge -> lex   {"id": "<message id>", "text": "<what the user typed>"}
    lex -> bridge   {"id": "<same id>",   "text": "<reply>", "react": "<tapback>"}

`react` is optional: one of REACTIONS, chosen by the model through the `react`
tool, applied by the bridge to the user's message.

Messages are answered one at a time, in order. stdout carries the protocol and
nothing else — anything that prints stray text is pointed at stderr.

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

from lex import chat, llm, sessions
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

HELP = """Just ask me anything about the market, a stock or a fund.
/research SYMBOL — full research brief (add --full for every section, --quick for a faster one)
/reports SYMBOL — past reports for a symbol
/new — start a fresh conversation
/help — this message"""


@dataclass
class State:
    session: Path
    messages: list = field(default_factory=list)
    reaction: str | None = None   # tapback chosen this turn, sent with the reply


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


def _research(args: list) -> str:
    from lex import reports, research
    flags = {a for a in args if a.startswith("-")}
    symbols = [a for a in args if not a.startswith("-")]
    if not symbols:
        return "Usage: /research SYMBOL [--full] [--quick]"
    symbol = symbols[0].upper()
    try:
        report = research.run_and_save(
            symbol, depth="brief" if "--quick" in flags else "full")
    except Exception as e:
        logger.exception("/research failed for %s", symbol)
        return f"Research on {symbol} failed: {e}. Nothing was saved."
    return plain(reports.render(report, mode="full" if "--full" in flags else "brief"))


def _reports(args: list) -> str:
    from lex import reports
    if not args:
        symbols = reports.researched_symbols()
        return "\n".join(f"{s} ({len(reports.history(s))})" for s in symbols) \
            or "No saved reports yet — try /research SYMBOL."
    symbol = args[0].upper()
    history = reports.history(symbol)
    if not history:
        return f"No saved reports for {symbol}."
    return "\n".join(f"{h['n']}. {h['age']} — {h['stance'] or 'no verdict'} / "
                     f"{h['confidence'] or 'unknown'}" for h in history)


def handle(client, model, state: State, tools: dict, text: str) -> str:
    """One inbound message -> one reply string. Never raises."""
    text = (text or "").strip()
    state.reaction = None
    if not text:
        return ""
    try:
        if text.startswith("/"):
            cmd, *args = text.split()
            if cmd == "/new":
                fresh = _fresh()
                state.session, state.messages = fresh.session, []
                return "Started a fresh conversation."
            if cmd == "/research":
                return _research(args)
            if cmd == "/reports":
                return _reports(args)
            return HELP
        state.messages[:] = trim(state.messages)
        return plain(chat.take_turn(client, model, state, text, tools,
                                    channel=CHANNEL))
    except Exception:
        logger.exception("imessage turn failed")
        state.reaction = None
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
    tools.update(reaction_tool(state))
    serve(llm.make_client(), llm.default_model(), state, tools, sys.stdin, out)


if __name__ == "__main__":
    main()
