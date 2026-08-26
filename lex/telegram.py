"""Telegram front end: the same turn loop as the REPL, over the Bot API.

Long polling on `requests`, which is already a dependency — the Bot API is
plain HTTPS JSON, and an async framework would be the wrong shape for a
codebase where agent.run, kite and requests all block. One turn at a time is
correct here: a single user, and messages sent mid-turn wait in Telegram's
queue rather than being dropped.

Run it with `python -m lex.telegram`, alongside or instead of the REPL.
Needs TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_IDS in .env.
"""
import logging
import os
import time

import requests
from rich.markdown import Markdown

from lex import llm, repl, sessions

logger = logging.getLogger(__name__)

_API = "https://api.telegram.org/bot{token}/{method}"
_POLL_TIMEOUT = 30          # seconds Telegram holds getUpdates open
_MAX_CHARS = 4000           # Telegram's hard cap is 4096; leave headroom


def allowed_ids() -> frozenset:
    """Telegram user ids permitted to talk to this bot. Fails closed.

    Lex can read the portfolio and order book and write memory, and anyone who
    learns the bot's handle can DM it — so an unset or unparseable allowlist is
    a misconfiguration, never "allow everyone".
    """
    raw = os.environ.get("TELEGRAM_ALLOWED_IDS", "")
    try:
        ids = frozenset(int(part) for part in raw.replace(",", " ").split())
    except ValueError:
        raise SystemExit(
            f"TELEGRAM_ALLOWED_IDS must be numeric Telegram user ids, got {raw!r}."
        ) from None
    if not ids:
        raise SystemExit(
            "TELEGRAM_ALLOWED_IDS is empty — refusing to start. Message "
            "@userinfobot on Telegram to get your numeric id, then set "
            "TELEGRAM_ALLOWED_IDS=<id> in .env.")
    return ids


def call(token: str, method: str, **params):
    """One Bot API call. Raises on transport or HTTP failure."""
    response = requests.post(
        _API.format(token=token, method=method),
        json={k: v for k, v in params.items() if v is not None},
        # must outlast the long poll itself, or every getUpdates times out
        timeout=_POLL_TIMEOUT + 15)
    response.raise_for_status()
    return response.json()


def chunks(text: str, limit: int = _MAX_CHARS) -> list:
    """Split `text` into <=limit pieces, breaking at line boundaries.

    Rendered research reports run well past Telegram's cap, and splitting them
    mid-line makes tables and bullets unreadable.
    """
    out: list[str] = []
    buf = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:  # one absurdly long line: nothing to break on
            if buf:
                out.append(buf)
                buf = ""
            out.append(line[:limit])
            line = line[limit:]
        if len(buf) + len(line) > limit:
            out.append(buf)
            buf = ""
        buf += line
    if buf:
        out.append(buf)
    return out


def send(token: str, chat_id, text) -> None:
    """Send `text`, chunked, as plain text.

    No parse_mode on purpose: reports are full of ##, - bullets, decimals and
    "(confidence: high)". MarkdownV2 requires every one of those escaped and
    answers a miss with a 400, not with ugly output. html.escape() + HTML mode
    is the safe upgrade if formatting is ever wanted.
    """
    for chunk in chunks(str(text).strip() or "(no reply)"):
        call(token, "sendMessage", chat_id=chat_id, text=chunk)


def progress_notifier(token: str, chat_id):
    """A notify(text) that edits one placeholder rather than spamming the chat.

    Research stages and tool calls are sparse enough to edit within Telegram's
    per-chat rate limit, and a message per step would leave the whole trace in
    the history for good. Never raises: losing a progress ping must not lose
    the turn behind it.
    """
    holder = {}

    def notify(text: str) -> None:
        try:
            if "id" in holder:
                call(token, "editMessageText", chat_id=chat_id,
                     message_id=holder["id"], text=text)
            else:
                holder["id"] = call(token, "sendMessage", chat_id=chat_id,
                                    text=text)["result"]["message_id"]
        except Exception:
            logger.warning("progress ping failed", exc_info=True)

    return notify


def _plain(reply) -> str:
    """handle_command returns rich Markdown for rendered reports, str elsewhere."""
    return reply.markup if isinstance(reply, Markdown) else str(reply)


def reply_to(client, model, state, text: str, notify) -> str:
    """Command or chat turn — whichever `text` is — as plain text."""
    if text.split()[0] == "/quit":
        # /quit raises SystemExit, which would kill the bot rather than a session
        return "/quit only makes sense in the terminal — I'm always here."
    command = repl.handle_command(text, state, notify=notify)
    if command is not None:
        return _plain(command)
    notify("on it…")
    return repl.turn(client, model, state, text,
                     on_tool=lambda name: notify(f"running {name}…"),
                     on_progress=lambda ping: notify(repl._stage_label(ping)))


def handle(token, update, allowed, states, client, model) -> None:
    """Process one update. Never raises — the poll loop must outlive a bad turn."""
    message = update.get("message") or {}
    user_id = (message.get("from") or {}).get("id")
    text = (message.get("text") or "").strip()
    chat_id = (message.get("chat") or {}).get("id")
    if user_id not in allowed:
        logger.warning("ignored message from unauthorised id %r", user_id)
        return
    if not text or chat_id is None:
        return
    if user_id not in states:
        states[user_id] = repl.State(session=sessions.new_session())
    try:
        send(token, chat_id,
             reply_to(client, model, states[user_id], text,
                      progress_notifier(token, chat_id)))
    except Exception as e:
        logger.exception("turn failed for %s", user_id)
        try:
            send(token, chat_id, f"That turn broke: {e} — try again.")
        except Exception:
            logger.exception("could not report the failure to %s", chat_id)


def poll_once(token, offset, allowed, states, client, model):
    """One getUpdates round trip. Returns the offset to poll from next."""
    try:
        updates = call(token, "getUpdates", offset=offset,
                       timeout=_POLL_TIMEOUT)["result"]
    except Exception:
        logger.exception("getUpdates failed")
        time.sleep(5)
        return offset
    for update in updates:
        # Ack before running, not after: at-most-once. Crashing mid-deep_research
        # and replaying on restart costs minutes of LLM spend and writes a
        # duplicate report. A dropped message is cheap — the user re-asks.
        offset = update["update_id"] + 1
        handle(token, update, allowed, states, client, model)
    return offset


def skip_backlog(token):
    """Offset past whatever queued up while the bot was down.

    Telegram retains undelivered updates for about a day, so a cold start with
    offset=None replays yesterday's messages — including any /research in them,
    at full LLM cost. Anything sent while Lex was off is stale by definition;
    the user re-asks. Returns None if the probe fails, which just means the
    first poll behaves as it would have anyway.
    """
    try:
        updates = call(token, "getUpdates", timeout=0)["result"]
    except Exception:
        logger.exception("backlog probe failed — starting from the queue head")
        return None
    if not updates:
        return None
    logger.info("skipping %d update(s) queued while offline", len(updates))
    return max(u["update_id"] for u in updates) + 1


def main(argv=None):
    from dotenv import load_dotenv
    load_dotenv()
    repl.configure_logging()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set — get one from @BotFather.")
    allowed = allowed_ids()
    client, model = llm.make_client(), llm.default_model()
    states: dict = {}
    offset = skip_backlog(token)
    logger.info("telegram bot up — %s, %d allowed user(s)", model, len(allowed))
    print(f"Lex on Telegram — {model}, {len(allowed)} allowed user(s). Ctrl-C to stop.")
    while True:
        try:
            offset = poll_once(token, offset, allowed, states, client, model)
        except KeyboardInterrupt:
            break


if __name__ == "__main__":
    main()
