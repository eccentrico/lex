import json
import threading

import pytest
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


def _chunk(content=None, tool_call=None, finish=None):
    """One SSE chunk: `tool_call` is (index, id, name, arguments) fragments."""
    tc = None
    if tool_call is not None:
        i, id_, name, args = tool_call
        tc = [NS(index=i, id=id_, function=NS(name=name, arguments=args))]
    return NS(choices=[NS(delta=NS(content=content, tool_calls=tc),
                          finish_reason=finish)])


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


def _barrier_tools(barrier, log, timeout=5):
    """Two handlers that each wait for the other. Serial execution can only
    ever reach the barrier once, so it times out — no sleeps, no flakiness."""
    def handler(args):
        try:
            barrier.wait(timeout=timeout)
        except threading.BrokenBarrierError:
            return "alone"
        log.append("together")
        return "together"
    return {n: {"schema": {"name": n, "parameters": {}}, "handler": handler}
            for n in ("a", "b")}


def test_parallel_tools_run_a_turns_calls_concurrently():
    log = []
    tools = _barrier_tools(threading.Barrier(2), log)
    c = FakeClient([_resp(tool_calls=[_tc("1", "a", "{}"), _tc("2", "b", "{}")]),
                    _resp(content="done")])
    agent.run(c, "m", [], tools, parallel_tools=True)
    assert log == ["together", "together"]


def test_serial_is_still_the_default():
    """The REPL's tool set has unlocked read-modify-write writers in it, so
    opting in has to stay the research path's decision."""
    # short timeout: serial can never clear the barrier however long it waits
    tools = _barrier_tools(threading.Barrier(2), [], timeout=0.5)
    c = FakeClient([_resp(tool_calls=[_tc("1", "a", "{}"), _tc("2", "b", "{}")]),
                    _resp(content="done")])
    msgs = []
    agent.run(c, "m", msgs, tools)
    assert [m["content"] for m in msgs if m["role"] == "tool"] == ["alone", "alone"]


def test_parallel_results_keep_tool_call_order():
    """The API pairs results to calls by position, so order is not cosmetic."""
    tools = {n: {"schema": {"name": n, "parameters": {}},
                 "handler": (lambda n: lambda args: n)(n)} for n in "abcd"}
    calls = [_tc(str(i), n, "{}") for i, n in enumerate("abcd")]
    c = FakeClient([_resp(tool_calls=calls), _resp(content="done")])
    msgs = []
    agent.run(c, "m", msgs, tools, parallel_tools=True)
    assert [m["content"] for m in msgs if m["role"] == "tool"] == list("abcd")


def test_progress_channel_reaches_only_the_tools_that_declare_it():
    """A minutes-long tool needs somewhere to report; the other two dozen would
    have to grow a **kwargs just to swallow the argument."""
    got = {}

    def slow(args, progress=None):
        got["progress"] = progress
        return "s"

    tools = {
        "slow": {"schema": {"name": "slow", "parameters": {}}, "progress": True,
                 "handler": slow},
        "quick": {"schema": {"name": "quick", "parameters": {}},
                  "handler": lambda args: "q"},   # no **kwargs — must not be passed one
    }
    c = FakeClient([_resp(tool_calls=[_tc("1", "slow", "{}"), _tc("2", "quick", "{}")]),
                    _resp(content="done")])
    msgs, pings = [], []
    agent.run(c, "m", msgs, tools, on_progress=pings.append)
    assert [m["content"] for m in msgs if m["role"] == "tool"] == ["s", "q"]
    got["progress"]("bear · ~10 words · 0m05s")
    assert pings == ["bear · ~10 words · 0m05s"]


def test_an_empty_completion_raises_instead_of_becoming_an_answer():
    """A reasoning model spends max_tokens on reasoning BEFORE any answer, so a
    tight cap returns finish_reason="length" with no content. That used to be
    saved as a finished report whose every section read "unknown"."""
    c = FakeClient([_resp(content="")])
    with pytest.raises(RuntimeError) as e:
        agent.run(c, "m", [], {})
    assert "empty completion" in str(e.value)


def test_a_truncated_stream_says_the_budget_was_the_problem():
    c = FakeStreamClient([[_chunk(content=""), _chunk(finish="length")]])
    with pytest.raises(RuntimeError) as e:
        agent.run(c, "m", [], {}, on_token=lambda t: None)
    assert "finish_reason='length'" in str(e.value) and "raise it" in str(e.value)


def test_a_usage_only_trailer_chunk_is_skipped():
    """Providers end a stream with a chunk carrying usage and no choices."""
    c = FakeStreamClient([[_chunk(content="hi"), NS(choices=[])]])
    assert agent.run(c, "m", [], {}, on_token=lambda t: None) == "hi"


def test_reasoning_is_off_by_default_and_env_overridable(monkeypatch):
    """Measured, not stylistic: deepseek-v4-flash reasons out of the same
    max_tokens budget as the answer, so leaving it on cost 7.6x the wall clock
    and still crowded the report out of the budget entirely."""
    seen = {}

    class Recorder(FakeClient):
        def _create(self, **kw):
            seen.update(kw)
            return super()._create(**kw)

    monkeypatch.delenv("LEX_REASONING_EFFORT", raising=False)
    agent.run(Recorder([_resp(content="hi")]), "m", [], {})
    assert seen["reasoning_effort"] == "none"

    monkeypatch.setenv("LEX_REASONING_EFFORT", "")
    seen.clear()
    agent.run(Recorder([_resp(content="hi")]), "m", [], {})
    assert "reasoning_effort" not in seen   # endpoints that 400 on it opt out
