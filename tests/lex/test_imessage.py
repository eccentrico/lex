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


def test_open_state_resumes_previous_conversation(lex_home_tmp):
    state = imessage.open_state()
    imessage.handle(FakeClient("hello"), "m", state, _tools(), "hi")
    again = imessage.open_state()
    assert again.session == state.session
    assert [m["content"] for m in again.messages] == ["hi", "hello"]


def test_empty_text_is_ignored_and_slash_text_is_just_text(lex_home_tmp):
    state = imessage.open_state()
    client = FakeClient("on it")
    assert imessage.handle(client, "m", state, _tools(), "   ") == ""
    assert client.calls == []
    # no slash commands: "/new" and "/research TCS" reach the model as ordinary messages
    for text in ("/new", "/research TCS", "/help"):
        assert imessage.handle(client, "m", state, _tools(), text) == "on it"
    last_user = [[m for m in c["messages"] if m["role"] == "user"][-1]["content"]
                 for c in client.calls]
    assert last_user == ["/new", "/research TCS", "/help"]
    assert not hasattr(imessage, "HELP")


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


# --- tapback reactions -------------------------------------------------------

class ReactingClient:
    """Turn 1: the model calls react(kind); turn 2: it answers `reply`."""
    def __init__(self, kind, reply="Noted."):
        self.kind, self.reply, self.n = kind, reply, 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.n += 1
        if self.n % 2 == 1:
            call = SimpleNamespace(
                id=f"c{self.n}", type="function",
                function=SimpleNamespace(name="react", arguments=json.dumps({"kind": self.kind})),
                model_dump=lambda: {"id": f"c{self.n}", "type": "function",
                                    "function": {"name": "react",
                                                 "arguments": json.dumps({"kind": self.kind})}})
            msg = SimpleNamespace(content="", tool_calls=[call])
        else:
            msg = SimpleNamespace(content=self.reply, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def _phone_tools(state):
    return {**_tools(), **imessage.phone_only_tools(state)}


def test_react_tool_is_phone_only_and_lists_the_native_tapbacks():
    assert "react" not in TOOLS and "react" not in imessage.PHONE_TOOL_NAMES
    state = imessage.State(session=None)
    schema = imessage.reaction_tool(state)["react"]["schema"]
    assert schema["parameters"]["properties"]["kind"]["enum"] == list(imessage.REACTIONS)
    assert set(imessage.REACTIONS) == {"love", "like", "dislike", "laugh", "emphasize", "question"}


def test_react_tool_records_valid_kinds_and_rejects_others():
    state = imessage.State(session=None)
    handler = imessage.reaction_tool(state)["react"]["handler"]
    assert json.loads(handler({"kind": "Like"}))["success"] and state.reaction == "like"
    bad = json.loads(handler({"kind": "heart-eyes"}))
    assert not bad["success"] and "one of" in bad["error"] and state.reaction == "like"


def test_serve_sends_the_reaction_with_the_reply_then_clears_it(lex_home_tmp):
    state = imessage.open_state()
    out = io.StringIO()
    imessage.serve(ReactingClient("like"), "m", state, _phone_tools(state),
                   io.StringIO(json.dumps({"id": "a", "text": "ok, thanks"}) + "\n"), out)
    assert json.loads(out.getvalue()) == {"id": "a", "text": "Noted.", "react": "like"}
    # the next turn starts clean: no stale reaction
    out2 = io.StringIO()
    imessage.serve(FakeClient("Sure"), "m", state, _phone_tools(state),
                   io.StringIO(json.dumps({"id": "b", "text": "and now?"}) + "\n"), out2)
    assert json.loads(out2.getvalue()) == {"id": "b", "text": "Sure"}


def test_a_failed_turn_never_carries_a_reaction(lex_home_tmp):
    state = imessage.open_state()
    state.reaction = "love"
    out = io.StringIO()
    imessage.serve(FakeClient(fail=True), "m", state, _phone_tools(state),
                   io.StringIO(json.dumps({"id": "a", "text": "hi"}) + "\n"), out)
    assert "react" not in json.loads(out.getvalue())


def test_phone_prompt_tells_the_model_when_to_react(lex_home_tmp):
    state = imessage.open_state()
    client = FakeClient("ok")
    imessage.handle(client, "m", state, _phone_tools(state), "hello")
    system = client.calls[0]["messages"][0]["content"]
    assert "react tool" in system and "Never react to every message" in system
    assert "react" in {t["function"]["name"] for t in client.calls[0]["tools"]}


# --- new_conversation (the old /new, asked for in words) ----------------------

class CallingClient:
    """First completion calls `tool`; the next answers `reply`."""
    def __init__(self, tool, args=None, reply="Fresh start."):
        self.tool, self.args, self.reply, self.n = tool, args or {}, reply, 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.n += 1
        if self.n == 1:
            arguments = json.dumps(self.args)
            call = SimpleNamespace(
                id="c1", type="function",
                function=SimpleNamespace(name=self.tool, arguments=arguments),
                model_dump=lambda: {"id": "c1", "type": "function",
                                    "function": {"name": self.tool, "arguments": arguments}})
            msg = SimpleNamespace(content="", tool_calls=[call])
        else:
            msg = SimpleNamespace(content=self.reply, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def test_new_conversation_tool_switches_session_after_the_reply(lex_home_tmp):
    state = imessage.open_state()
    old = state.session
    imessage.handle(FakeClient("hello"), "m", state, _phone_tools(state), "hi")
    reply = imessage.handle(CallingClient("new_conversation"), "m", state,
                            _phone_tools(state), "let's start over")
    assert reply == "Fresh start."
    assert state.session != old and state.messages == [] and not state.reset
    assert imessage.open_state().session == state.session          # pointer moved too
    assert [m["content"] for m in sessions.load(old)][-2:] == ["let's start over", "Fresh start."]


def test_conversation_is_not_reset_unless_the_model_asks(lex_home_tmp):
    state = imessage.open_state()
    old = state.session
    imessage.handle(FakeClient("ok"), "m", state, _phone_tools(state), "start over please")
    assert state.session == old and len(state.messages) == 2


def test_new_conversation_is_phone_only_and_takes_no_arguments():
    assert "new_conversation" not in TOOLS
    tool = imessage.conversation_tool(imessage.State(session=None))["new_conversation"]
    assert tool["schema"]["parameters"]["properties"] == {}
