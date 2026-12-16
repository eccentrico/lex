import json
from types import SimpleNamespace as NS

from lex import agent


def _resp(content=None, tool_calls=None):
    return NS(choices=[NS(message=NS(content=content, tool_calls=tool_calls))])


def _tc(id, name, arguments):
    return NS(id=id, type="function",
              function=NS(name=name, arguments=arguments),
              model_dump=lambda: {"id": id, "type": "function",
                                  "function": {"name": name, "arguments": arguments}})


class FakeClient:
    def __init__(self, responses):
        self._r = list(responses)
        self.chat = NS(completions=NS(create=self._create))

    def _create(self, **kwargs):
        return self._r.pop(0)


def _chunk(content=None, tool_call=None):
    """One SSE chunk: `tool_call` is (index, id, name, arguments) fragments."""
    tc = None
    if tool_call is not None:
        i, id_, name, args = tool_call
        tc = [NS(index=i, id=id_, function=NS(name=name, arguments=args))]
    return NS(choices=[NS(delta=NS(content=content, tool_calls=tc))])


class FakeStreamClient:
    """Each entry in `streams` is a list of chunks for one create() call."""
    def __init__(self, streams):
        self._s = list(streams)
        self.chat = NS(completions=NS(create=self._create))

    def _create(self, **kwargs):
        assert kwargs.get("stream") is True
        return iter(self._s.pop(0))


def test_stream_fires_on_token_per_content_delta():
    c = FakeStreamClient([[_chunk("hel"), _chunk("lo")]])
    tokens = []
    msgs = [{"role": "user", "content": "hi"}]
    out = agent.run(c, "m", msgs, {}, on_token=tokens.append)
    assert out == "hello" and tokens == ["hel", "lo"]


def test_stream_reassembles_split_tool_call_then_answers():
    log = []
    c = FakeStreamClient([
        [_chunk(tool_call=(0, "1", "ec", None)),
         _chunk(tool_call=(0, None, "ho", '{"x"')),
         _chunk(tool_call=(0, None, None, ': 1}'))],
        [_chunk("done")],
    ])
    msgs = [{"role": "user", "content": "go"}]
    out = agent.run(c, "m", msgs, _tools(log), on_token=lambda t: None)
    assert out == "done" and log == [{"x": 1}]


def _tools(log):
    return {"echo": {"schema": {"name": "echo", "parameters": {}},
                     "handler": lambda a: log.append(a) or json.dumps({"echoed": a})}}


def test_plain_text_turn():
    c = FakeClient([_resp(content="hello")])
    msgs = [{"role": "user", "content": "hi"}]
    assert agent.run(c, "m", msgs, {}) == "hello"
    assert msgs[-1] == {"role": "assistant", "content": "hello"}


def test_tool_call_then_answer():
    log = []
    c = FakeClient([_resp(tool_calls=[_tc("1", "echo", '{"x": 1}')]),
                    _resp(content="done")])
    msgs = [{"role": "user", "content": "go"}]
    assert agent.run(c, "m", msgs, _tools(log)) == "done"
    assert log == [{"x": 1}]
    tool_msg = [m for m in msgs if m["role"] == "tool"][0]
    assert tool_msg["tool_call_id"] == "1"


def test_unknown_tool_and_bad_json_dont_crash():
    c = FakeClient([_resp(tool_calls=[_tc("1", "nope", "{}"),
                                      _tc("2", "echo", "not json")]),
                    _resp(content="ok")])
    msgs = [{"role": "user", "content": "go"}]
    assert agent.run(c, "m", msgs, _tools([])) == "ok"
    errs = [json.loads(m["content"]) for m in msgs if m["role"] == "tool"]
    assert all("error" in e for e in errs)


def test_handler_exception_becomes_error_result():
    def bad(a):
        raise RuntimeError("boom")
    tools = {"bad": {"schema": {"name": "bad"}, "handler": bad}}
    c = FakeClient([_resp(tool_calls=[_tc("1", "bad", "{}")]), _resp(content="ok")])
    msgs = [{"role": "user", "content": "go"}]
    assert agent.run(c, "m", msgs, tools) == "ok"


def test_on_tool_fires_with_tool_name_before_execution():
    log = []
    c = FakeClient([_resp(tool_calls=[_tc("1", "echo", '{"x": 1}')]),
                    _resp(content="done")])
    msgs = [{"role": "user", "content": "go"}]
    seen = []
    agent.run(c, "m", msgs, _tools(log), on_tool=seen.append)
    assert seen == ["echo"]


def test_max_iters_stops():
    c = FakeClient([_resp(tool_calls=[_tc(str(i), "echo", "{}")]) for i in range(5)])
    out = agent.run(c, "m", [{"role": "user", "content": "go"}], _tools([]), max_iters=3)
    assert "stopped" in out


# --- prompt-injection guard: reading untrusted text withdraws guarded tools ---

class RecordingClient(FakeClient):
    """Remembers which tool names were offered on each completion."""
    def __init__(self, responses):
        super().__init__(responses)
        self.offered = []

    def _create(self, **kwargs):
        self.offered.append({t["function"]["name"] for t in kwargs["tools"] or []})
        return super()._create(**kwargs)


def _guard_tools(log):
    def rec(name):
        return lambda a: log.append(name) or json.dumps({"success": True, "data": name})
    mk = lambda n, **flags: {"schema": {"name": n, "parameters": {}}, "handler": rec(n), **flags}
    return {"web_fetch": mk("web_fetch", taints=True),
            "memory_save": mk("memory_save", guarded=True),
            "portfolio_status": mk("portfolio_status", guarded=True),
            "market_quote": mk("market_quote")}


def test_guarded_tools_are_withdrawn_after_reading_the_web():
    log = []
    c = RecordingClient([
        _resp(tool_calls=[_tc("1", "web_fetch", "{}")]),
        _resp(tool_calls=[_tc("2", "memory_save", "{}"), _tc("3", "market_quote", "{}")]),
        _resp(content="done")])
    msgs = [{"role": "user", "content": "go"}]
    assert agent.run(c, "m", msgs, _guard_tools(log)) == "done"
    assert c.offered[0] == {"web_fetch", "memory_save", "portfolio_status", "market_quote"}
    assert c.offered[1] == {"web_fetch", "market_quote"}        # guarded ones gone
    assert log == ["web_fetch", "market_quote"]                 # memory_save never ran
    blocked = [json.loads(m["content"]) for m in msgs if m["role"] == "tool"][1]
    assert not blocked["success"] and "next message" in blocked["error"]


def test_a_call_to_a_withdrawn_tool_is_still_refused():
    log = []
    c = RecordingClient([
        _resp(tool_calls=[_tc("1", "web_fetch", "{}"), _tc("2", "portfolio_status", "{}")]),
        _resp(content="ok")])
    agent.run(c, "m", [{"role": "user", "content": "go"}], _guard_tools(log))
    assert log == ["web_fetch"]          # same-message call is refused once tainted


def test_guarded_tools_work_when_the_web_was_not_touched():
    log = []
    c = RecordingClient([_resp(tool_calls=[_tc("1", "memory_save", "{}")]),
                         _resp(content="saved")])
    agent.run(c, "m", [{"role": "user", "content": "go"}], _guard_tools(log))
    assert log == ["memory_save"]


def test_taint_resets_on_the_next_turn():
    log = []
    tools = _guard_tools(log)
    agent.run(RecordingClient([_resp(tool_calls=[_tc("1", "web_fetch", "{}")]),
                               _resp(content="a")]),
              "m", [{"role": "user", "content": "one"}], tools)
    c2 = RecordingClient([_resp(tool_calls=[_tc("2", "memory_save", "{}")]),
                          _resp(content="b")])
    agent.run(c2, "m", [{"role": "user", "content": "two"}], tools)
    assert log == ["web_fetch", "memory_save"]


def test_real_tool_flags_cover_the_dangerous_set():
    from lex.tools import GUARDED, TAINTING, TOOLS
    assert GUARDED <= set(TOOLS) and TAINTING <= set(TOOLS)
    assert {n for n, t in TOOLS.items() if t.get("guarded")} == set(GUARDED)
    assert {n for n, t in TOOLS.items() if t.get("taints")} == set(TAINTING)
    # nothing that writes or reads private data may be left unguarded
    assert {"memory_save", "thesis_note", "watchlist_add", "watchlist_remove",
            "portfolio_status", "order_book"} <= GUARDED


# --- a hit token ceiling is logged, not silent ---------------------------------

def test_hitting_max_tokens_is_logged(caplog):
    resp = NS(choices=[NS(message=NS(content="", tool_calls=None), finish_reason="length")])
    c = FakeClient([resp])
    with caplog.at_level("WARNING", logger="lex.agent"):
        assert agent.run(c, "m", [{"role": "user", "content": "x"}], {}, max_tokens=123) == ""
    assert "max_tokens=123" in caplog.text


def test_a_normal_finish_logs_nothing(caplog):
    resp = NS(choices=[NS(message=NS(content="hi", tool_calls=None), finish_reason="stop")])
    with caplog.at_level("WARNING", logger="lex.agent"):
        agent.run(FakeClient([resp]), "m", [{"role": "user", "content": "x"}], {})
    assert caplog.text == ""


def test_streamed_length_finish_is_logged_too(caplog):
    def chunk(content=None, finish=None):
        return NS(choices=[NS(delta=NS(content=content, tool_calls=None), finish_reason=finish)])
    c = FakeStreamClient([[chunk("part"), chunk(None, "length")]])
    with caplog.at_level("WARNING", logger="lex.agent"):
        agent.run(c, "m", [{"role": "user", "content": "x"}], {}, on_token=lambda t: None,
                  max_tokens=50)
    assert "max_tokens=50" in caplog.text
