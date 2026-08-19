"""Telegram driver: allowlist, chunking, and at-most-once offset handling.

No network — `call` is stubbed everywhere, so a test can never reach Telegram
(and conftest blanks TELEGRAM_BOT_TOKEN anyway, via its _TOKEN suffix rule).
"""
import pytest

from lex import telegram


@pytest.fixture
def sent(monkeypatch):
    """Record every Bot API call; return canned results for the ones read back."""
    calls = []

    def call(token, method, **params):
        calls.append((method, params))
        return {"result": {"message_id": 99}}

    monkeypatch.setattr(telegram, "call", call)
    return calls


def _update(update_id, user_id=7, text="hi"):
    return {"update_id": update_id,
            "message": {"from": {"id": user_id}, "chat": {"id": 500}, "text": text}}


def _ran(monkeypatch, replies=("answer",)):
    """Stub reply_to; return the list of texts it was asked about."""
    seen = []

    def reply_to(client, model, state, text, notify):
        seen.append(text)
        return replies[0]

    monkeypatch.setattr(telegram, "reply_to", reply_to)
    return seen


# ── allowlist: the trust boundary ────────────────────────────────────────────

def test_allowlist_parses_ids(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_IDS", "123, 456 789")
    assert telegram.allowed_ids() == frozenset({123, 456, 789})


def test_empty_allowlist_refuses_to_start(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_IDS", "")
    with pytest.raises(SystemExit):
        telegram.allowed_ids()
    monkeypatch.delenv("TELEGRAM_ALLOWED_IDS")
    with pytest.raises(SystemExit):  # unset must not mean "allow everyone"
        telegram.allowed_ids()


def test_non_numeric_allowlist_refuses_to_start(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_IDS", "@agrim")
    with pytest.raises(SystemExit):
        telegram.allowed_ids()


def test_unauthorised_sender_reaches_no_agent(sent, monkeypatch, lex_home_tmp):
    asked = _ran(monkeypatch)
    telegram.handle("T", _update(1, user_id=999), frozenset({7}), {}, None, None)
    assert asked == [], "an unlisted id must never reach the agent"
    assert sent == [], "and must get no reply at all"


def test_authorised_sender_gets_an_answer(sent, monkeypatch, lex_home_tmp):
    asked = _ran(monkeypatch)
    telegram.handle("T", _update(1), frozenset({7}), {}, None, None)
    assert asked == ["hi"]
    assert ("sendMessage", {"chat_id": 500, "text": "answer"}) in sent


def test_sender_id_is_checked_not_chat_id(sent, monkeypatch, lex_home_tmp):
    """In a group, chat.id is the group's — only from.id identifies the human."""
    asked = _ran(monkeypatch)
    update = _update(1, user_id=999)
    update["message"]["chat"]["id"] = 7  # allowlisted value in the wrong field
    telegram.handle("T", update, frozenset({7}), {}, None, None)
    assert asked == [] and sent == []


# ── session state ────────────────────────────────────────────────────────────

def test_one_session_per_user_reused_across_messages(sent, monkeypatch,
                                                     lex_home_tmp):
    _ran(monkeypatch)
    states = {}
    telegram.handle("T", _update(1), frozenset({7}), states, None, None)
    first = states[7].session
    telegram.handle("T", _update(2), frozenset({7}), states, None, None)
    assert states[7].session == first
    telegram.handle("T", _update(3, user_id=8), frozenset({7, 8}), states,
                    None, None)
    assert states[8].session != first


# ── chunking ─────────────────────────────────────────────────────────────────

def test_chunks_split_on_line_boundaries_under_the_cap():
    text = "\n".join(f"line {i} " + "x" * 90 for i in range(200))
    pieces = telegram.chunks(text)
    assert len(pieces) > 1
    assert all(len(p) <= telegram._MAX_CHARS for p in pieces)
    assert "".join(pieces) == text
    for piece in pieces[:-1]:
        assert piece.endswith("\n"), "a chunk must not stop mid-line"


def test_a_single_overlong_line_is_hard_split():
    pieces = telegram.chunks("y" * (telegram._MAX_CHARS * 2 + 5))
    assert all(len(p) <= telegram._MAX_CHARS for p in pieces)
    assert "".join(pieces) == "y" * (telegram._MAX_CHARS * 2 + 5)


def test_short_text_is_one_chunk():
    assert telegram.chunks("hello") == ["hello"]


def test_empty_reply_is_never_sent_as_empty(sent):
    telegram.send("T", 500, "   ")
    assert sent == [("sendMessage", {"chat_id": 500, "text": "(no reply)"})]


# ── offset: at-most-once ─────────────────────────────────────────────────────

def test_offset_advances_past_processed_updates(monkeypatch, lex_home_tmp):
    monkeypatch.setattr(telegram, "call",
                        lambda t, m, **p: {"result": [_update(41), _update(42)]})
    monkeypatch.setattr(telegram, "handle", lambda *a: None)
    assert telegram.poll_once("T", None, frozenset({7}), {}, None, None) == 43


def test_offset_advances_even_when_the_turn_blows_up(monkeypatch, lex_home_tmp):
    """Acked before the turn runs, so a crash can't replay a deep_research."""
    monkeypatch.setattr(telegram, "call",
                        lambda t, m, **p: {"result": [_update(41)]})
    monkeypatch.setattr(telegram, "reply_to",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("LLM down")))
    sends = []
    monkeypatch.setattr(telegram, "send", lambda t, c, text: sends.append(text))
    assert telegram.poll_once("T", None, frozenset({7}), {}, None, None) == 42
    assert "LLM down" in sends[0], "the user should hear why it failed"


def test_getupdates_failure_keeps_the_offset_and_the_loop(monkeypatch):
    monkeypatch.setattr(telegram.time, "sleep", lambda s: None)
    monkeypatch.setattr(telegram, "call",
                        lambda t, m, **p: (_ for _ in ()).throw(OSError("no net")))
    assert telegram.poll_once("T", 12, frozenset({7}), {}, None, None) == 12


# ── commands ─────────────────────────────────────────────────────────────────

def test_quit_does_not_kill_the_bot(lex_home_tmp):
    from lex import repl
    state = repl.State(session=telegram.sessions.new_session())
    out = telegram.reply_to(None, None, state, "/quit", lambda t: None)
    assert "terminal" in out.lower()


def test_commands_come_back_as_plain_text(lex_home_tmp):
    from lex import repl
    state = repl.State(session=telegram.sessions.new_session())
    out = telegram.reply_to(None, None, state, "/help", lambda t: None)
    assert isinstance(out, str) and "/research" in out


def test_end_to_end_over_a_stubbed_transport(monkeypatch, lex_home_tmp):
    """update -> allowlist -> turn -> agent -> sendMessage, stubbing only the
    HTTP layer and the LLM. Catches wiring the unit tests each half-mock."""
    posted = []

    class _Response:
        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {"result": {"message_id": 1}}

    def post(url, json=None, timeout=None):
        posted.append((url.rsplit("/", 1)[-1], json))
        return _Response()

    monkeypatch.setattr(telegram.requests, "post", post)
    monkeypatch.setattr("lex.agent.run", lambda *a, **k: "NIFTY closed flat.")

    states = {}
    update = _update(7, text="how's the market?")
    telegram.handle("TOKEN", update, frozenset({7}), states, object(), "m")

    methods = [m for m, _ in posted]
    assert methods[0] == "sendMessage"                      # the "on it…" ping
    assert posted[0][1]["text"] == "on it…"
    assert ("sendMessage", {"chat_id": 500,
                            "text": "NIFTY closed flat."}) in posted
    # the exchange landed in the session JSONL, user + assistant, in order
    from lex import sessions as s
    assert [m["content"] for m in s.load(states[7].session)] == \
        ["how's the market?", "NIFTY closed flat."]


# ── cold start ───────────────────────────────────────────────────────────────

def test_backlog_is_skipped_not_replayed(monkeypatch):
    """Telegram holds undelivered updates ~24h; a restart must not re-run them."""
    monkeypatch.setattr(telegram, "call",
                        lambda t, m, **p: {"result": [_update(8), _update(9)]})
    assert telegram.skip_backlog("T") == 10


def test_backlog_probe_failure_is_survivable(monkeypatch):
    monkeypatch.setattr(telegram, "call",
                        lambda t, m, **p: (_ for _ in ()).throw(OSError("no net")))
    assert telegram.skip_backlog("T") is None


def test_empty_backlog_starts_from_the_queue_head(monkeypatch):
    monkeypatch.setattr(telegram, "call", lambda t, m, **p: {"result": []})
    assert telegram.skip_backlog("T") is None


def test_rendered_reports_come_back_as_plain_text(lex_home_tmp, monkeypatch):
    """_plain must unwrap the rich Markdown that /reports returns."""
    from lex import repl, reports
    reports.save({"symbol": "TCS", "generated_at": "2026-07-20T09:00:00+00:00",
                  "sections": {"verdict": {"stance": "bearish", "confidence": "high",
                                           "summary": "Cheap for a reason."}}})
    state = repl.State(session=telegram.sessions.new_session())
    out = telegram.reply_to(None, None, state, "/reports TCS -n 1", lambda t: None)
    assert isinstance(out, str) and "Cheap for a reason." in out
