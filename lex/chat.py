"""One conversational turn, shared by every front end (terminal REPL, iMessage).

Persistence rules live here so no channel can get them wrong: agent.run works
on its own copy of the history, so tool-call/tool-result intermediates never
reach `state.messages` or the session JSONL — only the user turn and the final
assistant turn persist, and both are written together, only after a successful
reply. A failure rolls the user turn back, so a resumed session never holds a
question with no answer.
"""
from lex import agent, memory, prompt, sessions


def take_turn(client, model, state, line, tools, *, channel="",
              on_token=None, on_tool=None) -> str:
    """Answer `line`, update `state.messages`, append both turns to the session.

    `state` is anything with `.session` (a path) and `.messages` (a list).
    Raises whatever agent.run raises, after undoing the user turn.
    """
    system = {"role": "system",
              "content": prompt.build_system_prompt(memory.read(), channel=channel)}
    state.messages.append({"role": "user", "content": line})
    try:
        text = agent.run(client, model, [system] + state.messages, tools,
                         on_token=on_token, on_tool=on_tool)
    except Exception:
        state.messages.pop()
        raise
    state.messages.append({"role": "assistant", "content": text})
    sessions.append(state.session, state.messages[-2])
    sessions.append(state.session, state.messages[-1])
    return text
