import io
import json
from types import SimpleNamespace

import pytest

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


# --- charts (phone-only tool; images ride along with the reply) ----------------

def _fake_render(monkeypatch, files):
    made = iter(files)
    monkeypatch.setattr(imessage.charts, "render_price", lambda symbol, days=365: {
        "file": next(made), "summary": {"symbol": symbol, "change_pct": 4.2}})


def test_chart_tool_is_phone_only_and_not_a_research_tool():
    from lex import delegate
    assert "chart" not in TOOLS and "chart" not in imessage.PHONE_TOOL_NAMES
    assert "chart" not in delegate.RESEARCH_TOOL_NAMES
    assert "chart" in imessage.phone_only_tools(imessage.State(session=None))


def test_chart_tool_queues_the_file_and_returns_the_numbers(monkeypatch):
    _fake_render(monkeypatch, ["ITC-1.png"])
    state = imessage.State(session=None)
    out = json.loads(imessage.chart_tool(state)["chart"]["handler"](
        {"kind": "price", "symbol": "ITC", "days": 90}))
    assert out["success"] and state.images == ["ITC-1.png"]
    assert out["data"]["change_pct"] == 4.2 and out["data"]["queued"]


def test_chart_tool_caps_images_per_reply_and_rejects_unknown_kinds(monkeypatch):
    _fake_render(monkeypatch, [f"f{i}.png" for i in range(5)])
    state = imessage.State(session=None)
    handler = imessage.chart_tool(state)["chart"]["handler"]
    for _ in range(imessage.MAX_IMAGES):
        assert json.loads(handler({"kind": "price", "symbol": "ITC"}))["success"]
    over = json.loads(handler({"kind": "price", "symbol": "ITC"}))
    assert not over["success"] and len(state.images) == imessage.MAX_IMAGES
    assert not json.loads(handler({"kind": "pie", "symbol": "ITC"}))["success"]


def test_chart_tool_reports_failures_to_the_model_without_queueing(monkeypatch):
    def refuse(symbol, days=365):
        raise imessage.charts.ChartError("no price history for ZZZ")
    monkeypatch.setattr(imessage.charts, "render_price", refuse)
    state = imessage.State(session=None)
    out = json.loads(imessage.chart_tool(state)["chart"]["handler"]({"kind": "price", "symbol": "ZZZ"}))
    assert not out["success"] and "no price history" in out["error"] and state.images == []


def test_serve_sends_chart_file_names_then_clears_them(lex_home_tmp, monkeypatch):
    _fake_render(monkeypatch, ["ITC-1.png"])
    state = imessage.open_state()
    out = io.StringIO()
    imessage.serve(CallingClient("chart", {"kind": "price", "symbol": "ITC"}, reply="Up 4%."),
                   "m", state, _phone_tools(state),
                   io.StringIO(json.dumps({"id": "a", "text": "show ITC"}) + "\n"), out)
    assert json.loads(out.getvalue()) == {"id": "a", "text": "Up 4%.", "images": ["ITC-1.png"]}
    out2 = io.StringIO()
    imessage.serve(FakeClient("Sure"), "m", state, _phone_tools(state),
                   io.StringIO(json.dumps({"id": "b", "text": "and now?"}) + "\n"), out2)
    assert json.loads(out2.getvalue()) == {"id": "b", "text": "Sure"}


def test_a_failed_turn_never_carries_images(lex_home_tmp):
    state = imessage.open_state()
    state.images = ["stale.png"]
    out = io.StringIO()
    imessage.serve(FakeClient(fail=True), "m", state, _phone_tools(state),
                   io.StringIO(json.dumps({"id": "a", "text": "hi"}) + "\n"), out)
    assert "images" not in json.loads(out.getvalue())


def test_chart_tool_routes_line_and_bar_to_the_spec_renderer(monkeypatch):
    seen = []
    monkeypatch.setattr(imessage.charts, "render_spec", lambda args: seen.append(args) or {
        "file": "ITC_BAR-0123456789.png", "summary": {"kind": args["kind"], "note": "mind the FY25 jump"}})
    state = imessage.State(session=None)
    spec = {"kind": "bar", "series": [{"source": "fundamental", "symbol": "ITC", "metric": "net_profit"}]}
    out = json.loads(imessage.chart_tool(state)["chart"]["handler"](spec))
    assert out["success"] and seen == [spec] and state.images == ["ITC_BAR-0123456789.png"]
    assert "mind the FY25 jump" in out["data"]["note"] and "state the key figures" in out["data"]["note"]


def test_chart_tool_schema_lists_the_kinds_and_metrics_the_model_may_use():
    schema = imessage.chart_tool(imessage.State(session=None))["chart"]["schema"]
    props = schema["parameters"]["properties"]
    assert props["kind"]["enum"] == ["price", "line", "bar", "technical"]
    item = props["series"]["items"]["properties"]
    assert item["source"]["enum"] == ["price", "fundamental"]
    assert set(item["metric"]["enum"]) == set(imessage.chart_data.METRICS)
    assert "never supply data" in schema["description"]


def test_chart_refusals_reach_the_model_as_advice(monkeypatch):
    def refuse(args):
        raise imessage.charts.ChartError("series mix units; use one unit per chart")
    monkeypatch.setattr(imessage.charts, "render_spec", refuse)
    state = imessage.State(session=None)
    out = json.loads(imessage.chart_tool(state)["chart"]["handler"]({"kind": "line", "series": []}))
    assert not out["success"] and "one unit per chart" in out["error"] and state.images == []


def test_chart_tool_routes_technical_charts_and_the_catalog_is_phone_only(monkeypatch):
    from lex import delegate
    seen = []
    monkeypatch.setattr(imessage.chart_technical, "render_technical", lambda args: seen.append(args) or {
        "file": "ITC_BBANDS-0123456789.png", "summary": {"symbol": args["symbol"], "note": "not signals"}})
    state = imessage.State(session=None)
    spec = {"kind": "technical", "symbol": "ITC", "days": 90, "indicators": ["bollinger"]}
    out = json.loads(imessage.chart_tool(state)["chart"]["handler"](spec))
    assert out["success"] and seen == [spec] and state.images == ["ITC_BBANDS-0123456789.png"]
    assert "chart_catalog" not in TOOLS and "chart_catalog" not in imessage.PHONE_TOOL_NAMES
    assert "chart_catalog" not in delegate.RESEARCH_TOOL_NAMES
    assert "chart_catalog" in imessage.phone_only_tools(state)


def test_chart_schema_tells_the_model_to_use_the_catalog_and_never_calculate():
    schema = imessage.chart_tool(imessage.State(session=None))["chart"]["schema"]
    assert "chart_catalog" in schema["description"]
    assert "never calculate an indicator yourself" in schema["description"]
    assert {"start", "end", "indicators"} <= set(schema["parameters"]["properties"])


def test_catalog_tool_finds_indicators_by_name_alias_or_idea():
    pytest.importorskip("talib")
    handler = imessage.catalog_tool()["chart_catalog"]["handler"]
    boll = json.loads(handler({"query": "bollinger"}))["data"]["matches"][0]
    assert boll["name"] == "BBANDS" and boll["drawn"] == "on the price" and "timeperiod" in boll["parameters"]
    chan = {m["name"] for m in json.loads(handler({"query": "channel"}))["data"]["matches"]}
    assert {"KC", "DONCHIAN"} <= chan
    common = {m["name"] for m in json.loads(handler({}))["data"]["matches"]}
    assert {"RSI", "MACD", "BBANDS"} <= common
    assert json.loads(handler({"query": "elliott wave"}))["data"]["matches"] == []
