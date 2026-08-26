"""Research subagents: nested agent.run() over a restricted tool dict.

Restriction rationale (carried from the old design): research verdicts must
not anchor on current holdings, and fetched web content must never reach
anything stateful — so no portfolio, memory, watchlist, or nested delegation.
"""
import logging
import time

logger = logging.getLogger(__name__)

RESEARCH_TOOL_NAMES = frozenset({
    "symbol_search", "market_quote", "price_history", "market_overview",
    "fundamentals", "market_events", "web_search", "web_fetch",
    # read-only market data, same as the rest: they expose company filings and
    # public market structure, nothing about the user. Saved-research tools
    # (research_history/research_get) stay out on purpose — a pass that can
    # read our previous verdict stops being an independent look.
    "corporate_actions", "ownership_signals", "peer_comparison", "technicals"})

# Same isolation rationale, fund side: read-only fund/web data only, no
# mf_watchlist, no fund_research_history/get, no recursive delegation.
RESEARCH_FUND_TOOL_NAMES = frozenset({
    "fund_search", "fund_quote", "fund_history", "web_search", "web_fetch"})


# Bounds worst-case completion time instead of leaving it open-ended
# (observed multi-minute single completions with nothing else running).
#
# Sized for a REASONING model, which the earlier 8000 was not. DeepSeek spends
# max_tokens on reasoning BEFORE emitting any answer — measured on a real TCS
# synthesis, reasoning alone ran 20-25k chars (~5-6k tokens) before the first
# content token. So 8000 left ~2-3k for the answer and cut it off mid-sentence:
# the 2026-08-26 TCS run's facts and bear passes both end without terminal
# punctuation, and nothing noticed, because truncated-but-present text still
# parses. A cap that silently eats the answer is not a latency fix.
#
# With llm.reasoning_effort() defaulting to "none" the budget is no longer
# contended, so 16000 is headroom rather than a number to tune. Turn reasoning
# back on via LEX_REASONING_EFFORT and this needs re-measuring, not reusing.
_PASS_MAX_TOKENS = 16000


# How often a running pass reports its size. Not tuned for the terminal, which
# would happily take 1s — Telegram's progress display edits one message per
# notify and has a per-chat edit limit, so the slowest consumer sets the floor.
# ponytail: one constant for both front ends; split it if the terminal ever
# feels sluggish enough to be worth two.
_TICK_SECONDS = 5.0


def ticker(progress, stage: str):
    """An `on_token` that reports how much `stage` has written, or None.

    The pipeline is output-bound — the passes spend their time generating, so
    words-so-far is the only honest progress bar available. A pass that says
    nothing for 2.5 minutes is indistinguishable from a hung one.
    """
    if progress is None:
        return None
    started = time.monotonic()
    state = {"chars": 0, "next": 0.0}

    def on_token(text: str) -> None:
        state["chars"] += len(text)
        elapsed = time.monotonic() - started
        if elapsed < state["next"]:
            return
        state["next"] = elapsed + _TICK_SECONDS
        words = state["chars"] // 5  # ~5 chars/word; it's a progress bar, not a count
        try:
            progress(f"{stage} · ~{words:,} words · {int(elapsed) // 60}m"
                     f"{int(elapsed) % 60:02d}s")
        except Exception:  # same rule as _note: a display must never kill a run
            logger.exception("progress tick failed during %s", stage)

    return on_token


def run_pass(brief: str, pass_type: str, tools: frozenset = RESEARCH_TOOL_NAMES,
             on_token=None) -> str:
    """Run one research-pipeline pass over `tools`; return its report text."""
    from lex import agent, llm, prompt
    from lex.tools import TOOLS
    sub_tools = {k: v for k, v in TOOLS.items() if k in tools}
    messages = [
        {"role": "system", "content": prompt.subagent_prompt(pass_type)},
        {"role": "user", "content": brief},
    ]
    return agent.run(llm.make_client(), llm.default_model(), messages, sub_tools,
                     max_tokens=_PASS_MAX_TOKENS, parallel_tools=True,
                     on_token=on_token)
