import io
import json
from types import SimpleNamespace

from lex import imessage, sessions
from lex.tools import TOOLS


class FakeClient:
    """Scripted LLM: answers every request with `reply`, remembers the calls."""

    def __init__(self, reply="ok", fail=False):
        self.calls, self.reply, self.fail = [], reply, fail
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise RuntimeError("llm down")
        msg = SimpleNamespace(content=self.reply, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def _tools():
    return {k: v for k, v in TOOLS.items() if k in imessage.PHONE_TOOL_NAMES}


def test_phone_tools_exist_and_exclude_stateful_or_private_ones():
    assert imessage.PHONE_TOOL_NAMES <= set(TOOLS)
    for name in ("portfolio_status", "order_book", "thesis_note", "memory_save",
                 "watchlist_add", "watchlist_remove", "mf_watchlist_add",
                 "mf_watchlist_remove", "groww_quote", "groww_price_history"):
        assert name not in imessage.PHONE_TOOL_NAMES


def test_plain_strips_markdown():
    out = imessage.plain("## Verdict\n**Bearish** on `TCS`\n\n\n\n[src](https://x.in/a)")
    assert out == "Verdict\nBearish on TCS\n\nsrc (https://x.in/a)"


def test_trim_never_starts_on_assistant_turn():
    msgs = [{"role": r, "content": str(i)}
            for i, r in enumerate(["user", "assistant"] * 5)]
    out = imessage.trim(msgs, limit=5)
    assert out and out[0]["role"] == "user" and len(out) <= 5


def test_handle_answers_persists_and_uses_phone_channel(lex_home_tmp):
    state = imessage.open_state()
    client = FakeClient("**Nifty** is up")
    reply = imessage.handle(client, "m", state, _tools(), "how's the market?")
    assert reply == "Nifty is up"
    system = client.calls[0]["messages"][0]["content"]
    assert "iMessage on a phone" in system
    names = {t["function"]["name"] for t in client.calls[0]["tools"]}
    assert names == set(imessage.PHONE_TOOL_NAMES)
    assert [m["role"] for m in sessions.load(state.session)] == ["user", "assistant"]


def test_handle_failure_returns_generic_text_and_keeps_history_clean(lex_home_tmp):
    state = imessage.open_state()
    reply = imessage.handle(FakeClient(fail=True), "m", state, _tools(), "hi")
    assert "went wrong" in reply and "llm down" not in reply
    assert state.messages == [] and sessions.load(state.session) == []


def test_new_command_switches_session_and_pointer(lex_home_tmp):
    state = imessage.open_state()
    old = state.session
    assert "fresh" in imessage.handle(FakeClient(), "m", state, _tools(), "/new")
    assert state.session != old
    assert imessage.open_state().session == state.session


def test_open_state_resumes_previous_conversation(lex_home_tmp):
    state = imessage.open_state()
    imessage.handle(FakeClient("hello"), "m", state, _tools(), "hi")
    again = imessage.open_state()
    assert again.session == state.session
    assert [m["content"] for m in again.messages] == ["hi", "hello"]


def test_unknown_command_and_empty_text(lex_home_tmp):
    state = imessage.open_state()
    assert "/research" in imessage.handle(FakeClient(), "m", state, _tools(), "/wat")
    assert imessage.handle(FakeClient(), "m", state, _tools(), "   ") == ""


def test_serve_protocol_skips_garbage_and_echoes_ids(lex_home_tmp):
    state = imessage.open_state()
    lines = "\n".join([
        json.dumps({"id": "a", "text": "one"}),
        "not json",
        json.dumps({"text": "no id"}),
        json.dumps({"id": "b", "text": "two"}),
    ]) + "\n"
    out = io.StringIO()
    imessage.serve(FakeClient("r"), "m", state, _tools(), io.StringIO(lines), out)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert replies == [{"id": "a", "text": "r"}, {"id": "b", "text": "r"}]
