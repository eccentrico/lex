"""Research subagents: nested agent.run() over a restricted tool dict.

Restriction rationale (carried from the old design): research verdicts must
not anchor on current holdings, and fetched web content must never reach
anything stateful — so no portfolio, memory, watchlist, or nested delegation.
"""
import logging

logger = logging.getLogger(__name__)

RESEARCH_TOOL_NAMES = frozenset({
    "symbol_search", "market_quote", "price_history", "market_overview",
    "fundamentals", "market_events", "web_search", "web_fetch",
    # read-only market data, same as the rest: they expose company filings and
    # public market structure, nothing about the user. Saved-research tools
    # (research_history/research_get) stay out on purpose — a pass that can
    # read our previous verdict stops being an independent look.
    "corporate_actions", "ownership_signals", "peer_comparison", "technicals",
    # scenario grid from public financials + the model's own assumptions: no
    # user data, no saved verdicts, no web, nothing stateful.
    "dcf_valuation"})

# Same isolation rationale, fund side: read-only fund/web data only, no
# mf_watchlist, no fund_research_history/get, no recursive delegation.
RESEARCH_FUND_TOOL_NAMES = frozenset({
    "fund_search", "fund_quote", "fund_history", "web_search", "web_fetch"})


# Bounds worst-case completion time instead of leaving it open-ended. The model
# is a reasoning model: thinking and the answer share this budget, so a ceiling
# sized to the written report (~3-6k tokens) can be eaten by reasoning and leave
# the pass with a cut-off report or none at all — one saved bear pass came back
# empty at 8000. 16000 leaves room for both.
_PASS_MAX_TOKENS = 16000


def run_pass(brief: str, pass_type: str, tools: frozenset = RESEARCH_TOOL_NAMES) -> str:
    """Run one research-pipeline pass over `tools`; return its report text."""
    from lex import agent, llm, prompt
    from lex.tools import TOOLS
    sub_tools = {k: v for k, v in TOOLS.items() if k in tools}
    messages = [
        {"role": "system", "content": prompt.subagent_prompt(pass_type)},
        {"role": "user", "content": brief},
    ]
    client, model = llm.make_client(), llm.default_model()
    for attempt in (1, 2):
        text = agent.run(client, model, list(messages), sub_tools,
                         max_tokens=_PASS_MAX_TOKENS)
        if text.strip():
            return text
        logger.warning("%s pass returned nothing (attempt %d)", pass_type, attempt)
    # Say so in the text: later passes and the synthesis read this, and a blank
    # would pass for "nothing to report".
    return (f"(the {pass_type} pass returned no output — treat everything it was "
            "meant to cover as unknown)")
