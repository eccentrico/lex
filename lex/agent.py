"""The agent loop: messages -> LLM -> tool calls -> results -> repeat."""
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

logger = logging.getLogger(__name__)


def run(client, model, messages, tools, max_iters=20, on_token=None, on_tool=None,
        max_tokens=None, parallel_tools=False, on_progress=None) -> str:
    """One conversational turn. Appends to `messages` in place; returns final text.

    `on_token` is called with each text fragment as it streams in (only the
    text content, never tool-call args) — pass it to make replies render
    incrementally instead of appearing all at once. Omit it for the plain
    blocking call used by research passes and tests.

    `on_progress` is handed to the handlers whose TOOLS entry sets
    "progress": True — the research tools, which run for minutes inside a
    single tool call. `on_tool` alone leaves those showing one frozen "running
    deep_research…" for the whole run.

    `on_tool` is called with a tool's name right before it runs — a tool call
    is a network round trip the LLM streaming above gives no feedback on, so
    without this the UI goes silent (and looks hung) for however long the
    handler takes.

    `parallel_tools` runs one turn's tool calls concurrently instead of back
    to back. Off by default and opted into by the research passes only: the
    REPL's tool set includes watchlist/thesis writers that read-modify-write an
    unlocked JSON file, and "watch TCS and INFY" is one batch the model is free
    to emit as two calls. Research subagents get a read-only tool set
    (delegate.RESEARCH_TOOL_NAMES), so there is nothing there to race.

    `max_tokens` bounds each completion. Left unset for interactive chat
    (a reply shouldn't be cut off); the research pipeline passes an explicit
    value because an uncapped call asking for several sections of prose plus
    a verdict has no ceiling on how long the provider can take to generate it.
    """
    schemas = [{"type": "function", "function": t["schema"]}
               for t in tools.values()] or None
    from lex import llm
    extra = {"max_tokens": max_tokens} if max_tokens is not None else {}
    effort = llm.reasoning_effort()
    if effort:
        extra["reasoning_effort"] = effort
    for _ in range(max_iters):
        if on_token is None:
            choice = client.chat.completions.create(
                model=model, messages=messages, tools=schemas, **extra).choices[0]
            # getattr: only ever used to explain the failure below
            msg, finish = choice.message, getattr(choice, "finish_reason", None)
        else:
            msg = _stream(client, model, messages, schemas, on_token, extra)
            finish = getattr(msg, "finish_reason", None)
        if not msg.tool_calls:
            text = msg.content or ""
            if not text.strip():
                # No text and no tool call is not an answer, and it must not be
                # mistaken for one. Reasoning models spend max_tokens on
                # reasoning BEFORE any answer, so a tight cap can burn the whole
                # budget and return finish_reason="length" with empty content —
                # which lex.research then wrote into a saved report as
                # "unknown — synthesis returned unstructured output", success
                # and all. Fail loudly instead; the caller declines to save.
                raise RuntimeError(
                    f"model returned an empty completion (finish_reason={finish!r})"
                    + (" — max_tokens was consumed by reasoning before any answer"
                       " was produced; raise it" if finish == "length" else ""))
            messages.append({"role": "assistant", "content": text})
            return text
        messages.append({"role": "assistant", "content": msg.content or "",
                         "tool_calls": [tc.model_dump() for tc in msg.tool_calls]})
        results = _run_tools(tools, msg.tool_calls, on_tool, parallel_tools,
                             on_progress)
        for tc, content in zip(msg.tool_calls, results):
            messages.append({"role": "tool", "tool_call_id": tc.id,
                             "content": content})
    return "(stopped: hit max tool iterations — ask me to continue)"


def _run_tools(tools, tool_calls, on_tool, parallel, on_progress=None) -> list:
    """Every call's result, in tool_calls order (the API pairs them by position).

    A research pass routinely asks for 3-5 web searches in one turn and used to
    run them end to end at ~6s each. They're network waits, so threads are the
    whole fix; _call already turns a handler exception into an error string, so
    nothing escapes a worker.
    """
    if parallel and len(tool_calls) > 1:
        for tc in tool_calls:
            if on_tool is not None:
                on_tool(tc.function.name)
        with ThreadPoolExecutor(max_workers=min(len(tool_calls), 8)) as pool:
            return list(pool.map(lambda tc: _call(tools, tc, on_progress), tool_calls))
    results = []
    for tc in tool_calls:
        if on_tool is not None:
            on_tool(tc.function.name)
        results.append(_call(tools, tc, on_progress))
    return results


def _stream(client, model, messages, schemas, on_token, extra=None):
    """Consume an SSE stream, firing on_token per text delta, and return an
    object shaped like the non-streaming `.choices[0].message` (content +
    tool_calls), plus the finish_reason the caller needs to tell a real empty
    answer from a truncated one — tool-call fragments arrive keyed by index and
    have to be reassembled since a call's name/arguments can each split across
    chunks."""
    content = []
    calls: dict[int, dict] = {}
    finish = None
    for chunk in client.chat.completions.create(
            model=model, messages=messages, tools=schemas, stream=True,
            **(extra or {})):
        if not chunk.choices:      # usage-only trailer: no delta to read
            continue
        finish = chunk.choices[0].finish_reason or finish
        delta = chunk.choices[0].delta
        if delta.content:
            content.append(delta.content)
            on_token(delta.content)
        for tc in delta.tool_calls or []:
            slot = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
            slot["id"] = slot["id"] or tc.id or ""
            if tc.function:
                slot["name"] += tc.function.name or ""
                slot["arguments"] += tc.function.arguments or ""
    tool_calls = [_tool_call_ns(v) for _, v in sorted(calls.items())]
    return SimpleNamespace(content="".join(content), tool_calls=tool_calls or None,
                           finish_reason=finish)


def _tool_call_ns(v: dict) -> SimpleNamespace:
    dump = {"id": v["id"], "type": "function",
            "function": {"name": v["name"], "arguments": v["arguments"]}}
    return SimpleNamespace(id=v["id"], function=SimpleNamespace(
        name=v["name"], arguments=v["arguments"]), model_dump=lambda: dump)


def _call(tools, tc, on_progress=None) -> str:
    name = tc.function.name
    tool = tools.get(name)
    if tool is None:
        return json.dumps({"error": f"unknown tool '{name}'"})
    try:
        args = json.loads(tc.function.arguments or "{}")
    except json.JSONDecodeError as e:
        return json.dumps({"error": f"bad tool arguments: {e}"})
    try:
        # opt-in, declared next to the handler: a tool that runs for minutes
        # needs somewhere to report, and the other two dozen would just have to
        # grow a **kwargs to swallow it.
        if tool.get("progress"):
            return tool["handler"](args, progress=on_progress)
        return tool["handler"](args)
    except Exception as e:  # handlers shouldn't raise, but the loop never dies
        logger.exception("tool %s crashed", name)
        return json.dumps({"error": f"{name} crashed: {e}"})
