"""The agent loop: messages -> LLM -> tool calls -> results -> repeat."""
import json
import logging
from types import SimpleNamespace

logger = logging.getLogger(__name__)


def run(client, model, messages, tools, max_iters=20, on_token=None, on_tool=None,
        max_tokens=None) -> str:
    """One conversational turn. Appends to `messages` in place; returns final text.

    `on_token` is called with each text fragment as it streams in (only the
    text content, never tool-call args) — pass it to make replies render
    incrementally instead of appearing all at once. Omit it for the plain
    blocking call used by research passes and tests.

    `on_tool` is called with a tool's name right before it runs — a tool call
    is a network round trip the LLM streaming above gives no feedback on, so
    without this the UI goes silent (and looks hung) for however long the
    handler takes.

    `max_tokens` bounds each completion. Left unset for interactive chat
    (a reply shouldn't be cut off); the research pipeline passes an explicit
    value because an uncapped call asking for several sections of prose plus
    a verdict has no ceiling on how long the provider can take to generate it.
    """
    extra = {"max_tokens": max_tokens} if max_tokens is not None else {}
    tainted = False  # untrusted text (web, research built on it) is in this turn's context
    for _ in range(max_iters):
        schemas = _schemas(tools, tainted)
        if on_token is None:
            choice = client.chat.completions.create(
                model=model, messages=messages, tools=schemas, **extra).choices[0]
            msg, finish = choice.message, getattr(choice, "finish_reason", None)
        else:
            msg = _stream(client, model, messages, schemas, on_token, extra)
            finish = getattr(msg, "finish_reason", None)
        if finish == "length":
            # A reasoning model spends the same budget on thinking and answering,
            # so a hit ceiling can mean a cut-off answer or none at all.
            logger.warning("completion hit max_tokens=%s — reply may be cut off or empty",
                           max_tokens)
        if not msg.tool_calls:
            text = msg.content or ""
            messages.append({"role": "assistant", "content": text})
            return text
        messages.append({"role": "assistant", "content": msg.content or "",
                         "tool_calls": [tc.model_dump() for tc in msg.tool_calls]})
        for tc in msg.tool_calls:
            tool = tools.get(tc.function.name) or {}
            if on_tool is not None:
                on_tool(tc.function.name)
            if tainted and tool.get("guarded"):
                logger.warning("blocked %s: untrusted content already read this turn",
                               tc.function.name)
                result = json.dumps({"success": False, "error": _BLOCKED.format(
                    name=tc.function.name)})
            else:
                result = _call(tools, tc)
            if tool.get("taints"):
                tainted = True
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
    return "(stopped: hit max tool iterations — ask me to continue)"


def _stream(client, model, messages, schemas, on_token, extra=None):
    """Consume an SSE stream, firing on_token per text delta, and return an
    object shaped like the non-streaming `.choices[0].message` (content +
    tool_calls) — tool-call fragments arrive keyed by index and have to be
    reassembled since a call's name/arguments can each split across chunks."""
    content = []
    finish = None
    calls: dict[int, dict] = {}
    for chunk in client.chat.completions.create(
            model=model, messages=messages, tools=schemas, stream=True,
            **(extra or {})):
        finish = getattr(chunk.choices[0], "finish_reason", None) or finish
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


_BLOCKED = (
    "{name} is unavailable for the rest of this turn: web content was read earlier "
    "in it, and a web page must never be able to trigger a write or a read of the "
    "user's private data. Tell the user plainly that you read the web this turn, so "
    "you can't do this until their next message, and ask them to repeat the request.")


def _schemas(tools, tainted):
    """Tool schemas the model may see; guarded tools disappear once tainted."""
    out = [{"type": "function", "function": t["schema"]}
           for t in tools.values() if not (tainted and t.get("guarded"))]
    return out or None


def _call(tools, tc) -> str:
    name = tc.function.name
    tool = tools.get(name)
    if tool is None:
        return json.dumps({"error": f"unknown tool '{name}'"})
    try:
        args = json.loads(tc.function.arguments or "{}")
    except json.JSONDecodeError as e:
        return json.dumps({"error": f"bad tool arguments: {e}"})
    try:
        return tool["handler"](args)
    except Exception as e:  # handlers shouldn't raise, but the loop never dies
        logger.exception("tool %s crashed", name)
        return json.dumps({"error": f"{name} crashed: {e}"})
