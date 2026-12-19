# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

Lex is a conversational research/watchlist agent for the Indian financial
market — market pulse briefings, ask-me-anything market Q&A, security
research via subagents, portfolio view with thesis notes, and a watchlist
with on-demand "what changed" alerts. It's reactive: everything runs in
response to a question asked of it, in the turn it was asked. Lex researches
and advises; you place orders yourself in Kite.

`lex/` is the whole agent: a small, self-contained package with its own
REPL, agent loop, LLM client, prompt, memory, sessions, and subagent
delegation. It imports only `services/`, itself, and a short list of
third-party packages.

## Running Lex locally

```bash
# One-time / when token expires: headless Kite login (TOTP-based)
.venv/bin/python -m services.kite_auth        # writes ~/.lex/kite_tokens.json (mode 600)

# Start the REPL
.venv/bin/python -m lex
# or, once installed (pip install -e .):
lex
```

`.env` holds Kite creds (`KITE_API_KEY`, `KITE_SECRET_KEY`, `KITE_USER_ID`,
`KITE_PASSWORD`, `KITE_TOTP_SECRET`) and the LLM endpoint
(`OPENAI_API_KEY`/`OPENAI_BASE_URL`) — `lex/llm.py` talks to whatever
OpenAI-compatible endpoint `OPENAI_BASE_URL` points at (DeepSeek today).

## Tests

`pip install -e ".[dev]"` gets you `pytest`+`ruff` (not installed by a plain
`pip install -e .`).

```bash
pytest                                  # whole suite
pytest tests/lex/                       # the only suite there is
pytest tests/lex/test_repl.py -v        # single file
pytest -k 'pattern'
```

`tests/conftest.py` blanks any env var ending `_API_KEY`/`_TOKEN`/`_SECRET`/
`_PASSWORD`/`_SECRET_KEY` or starting `KITE_`, and points `LEX_HOME` at a
per-test tmp dir — no test can touch real credentials or `~/.lex`.
`tests/lex/conftest.py` adds one convenience fixture, `lex_home_tmp`, that
just reads back the `LEX_HOME` the root conftest already set.

Lint (only `PLW1514` unspecified-encoding is enforced):

```bash
ruff check .
```

## Layout

```
lex/
  __main__.py      # python -m lex -> REPL entry point
  repl.py          # readline loop, rich markdown, /new /resume /memory /sessions
                   #   /research /reports /quit
  chat.py          # take_turn(): one conversational turn + session persistence,
                   #   shared by the REPL and the iMessage channel
  imessage.py      # phone channel: JSON lines on stdin/stdout, restricted tool set
  agent.py         # messages -> LLM -> tool calls -> results -> repeat
  llm.py           # openai SDK client on OPENAI_BASE_URL
  prompt.py        # persona + market-pulse/research/analysis playbooks
  memory.py        # ~/.lex/memory.md read into the system prompt; memory_save tool
  sessions.py      # one JSONL file per session under ~/.lex/sessions/; list/resume
  paths.py         # lex_home() -- the one place LEX_HOME (default ~/.lex) is resolved
  delegate.py      # nested agent.run() over a restricted tool set (research subagents)
  research.py      # deep_research: facts -> narrative -> bear passes -> parent synthesis
  reports.py       # saved reports under ~/.lex/research/<SYMBOL>/ + brief/full renderers
  charts.py        # chart PNGs for the phone (matplotlib, optional `charts` extra):
                   #   price (+50/200d), line, bar
  chart_data.py    # what a chart spec may ask for: sources (price, fundamental),
                   #   units, validation -> Series
  indicators.py    # technical-indicator catalog GENERATED from TA-Lib metadata (~155 entries);
                   #   aliases, param validation, compute, per-indicator readings (facts)
  chart_technical.py  # kind=technical chart: price + overlays + sub-panels, explicit date windows
  quality.py       # structural score for a finished report; findings go to lex.log
  tools/
    __init__.py    # TOOLS = {name: {"schema": ..., "handler": ...}} -- plain dict, no registry
    market.py      # symbol search, quotes, price history, market overview, fundamentals, events
    technicals.py  # returns, 50/200 DMA + cross, drawdown, volume surge, excess return
    peers.py       # peer_comparison -- valuation/profitability vs sector peers + median
    ownership.py   # ownership_signals (insider/bulk/block) + corporate_actions
    portfolio.py   # portfolio/order-book view + thesis notes (flat JSON, no SQLite)
    watchlist.py   # add/remove/status -- the reactive "what changed" mechanism
    web.py         # keyless web_search (DuckDuckGo) + fetch-as-text
    common.py      # shared JSON envelope (_ok/_err) for tool handlers
bridge/            # TypeScript (Photon Spectrum) iMessage bridge -> spawns lex.imessage
deploy/systemd/    # user units: lex-bridge.service, daily lex-kite-refresh.timer
services/          # finance data layer -- Kite auth/data, NSE/BSE feeds, valuation
tests/lex/         # the test suite
```

## Architecture

Two layers:
1. **`lex/`** — the agent: REPL, agent loop, LLM client, prompt, memory,
   sessions, delegation, tools. No registry/toolsets indirection —
   `lex/tools/__init__.py` builds one plain `TOOLS` dict directly.
2. **`services/`** — the finance data layer it calls into:
   - `services/indian_data/` — NSE/BSE sessions, announcements, events,
     earnings calendar, FII/DII flows, sector indices, screener/fundamental
     service, `screener_tables.py` (the company page's P&L, quarterly, balance
     sheet, cash flow and shareholding tables as period-aligned rows), symbol
     mapping, analyst estimates
   - `services/valuation/dcf.py` (+ `sector_wacc_india.py`) — DCF
     scenario grid behind the `dcf_valuation` tool: growth x WACC fair values
     plus the growth the price implies, from Screener cash flows (FCF is built
     from the cash-flow lines; shares = market cap / price). Never a point
     estimate; refuses banks/lenders and non-positive base FCF; net debt
     excludes investments (the result says so)
   - `services/kite_auth.py`, `services/kite_data.py` — Kite Connect auth
     (TOTP, non-interactive) and data access
   - `services/market_calendar.py` — NSE trading calendar
   - `services/paths.py` — `lex_home()`, duplicated (not imported) from
     `lex/paths.py`: `services/` deliberately doesn't depend on the `lex/`
     package, keeping the dependency direction one-way (`lex/tools` ->
     `services`, never the reverse).

## Research pipeline

`deep_research` (and `/research`) is three subagent passes plus a parent
synthesis: **facts** gathers the record, **narrative** builds the business
picture on top of it, **bear** receives both as text it must attack, and the
synthesis runs with no tools and adjudicates them into the fixed section
schema in `lex/research.py`. Reports persist to
`~/.lex/research/<SYMBOL>/` as JSON plus rendered markdown; a second run on
the same symbol automatically becomes an update, with the prior verdict fed
into every pass. `lex/quality.py` scores each finished report for structure
(pillars filled or declared unknown, source tags present, bear pass engaged
with the earlier passes, verdict falsifiable) and logs findings to
`~/.lex/lex.log`. `tests/lex/test_quality_harness.py` runs five archetypes
(compounder, cyclical, contested governance, recent blow-up, boring PSU)
through the real pipeline against a scripted LLM — no network, no Kite.

Subagents spawned via `delegate_research` (`lex/delegate.py`) get a
restricted tool set — `RESEARCH_TOOL_NAMES` in `lex/delegate.py` — read-only
market data only (symbol search, quotes, history, overview, fundamentals,
events, corporate actions, ownership signals, peers, technicals, dcf_valuation,
web search/fetch): no portfolio/watchlist tools, no memory writes, no saved
research (a pass that can read our previous verdict is not an independent
look), no recursive delegation. This is what keeps prompt injection via a
subagent's web research from reaching anything stateful. If you add a new
read-only market tool, decide *consciously* whether research subagents
should get it too — `RESEARCH_TOOL_NAMES` doesn't grow automatically with
`TOOLS`.

## iMessage channel

Phone <-> Photon cloud <-> `bridge/` (Node, `spectrum-ts`, outbound connection
only — no open ports) <-> `python -m lex.imessage` over JSON lines. The bridge
owns the Photon connection and the **sender allowlist** (`ALLOWED_SENDERS` in
`bridge/.env.local`; it refuses to start with none, ignores groups and
non-text); Lex owns the conversation and persists one phone session across
restarts (`~/.lex/imessage_session`).

There are no slash commands on the phone: every message is plain text to the
model (the terminal REPL keeps its own). Three tools exist only on this channel
and act on per-turn state: `react` (a tapback on the user's message, applied by
the bridge), `new_conversation` (the old `/new`; the session switches after the
reply) and `chart` (renders a PNG with `lex/charts.py`; the reply line carries
`"images": [<bare file names>]` and the bridge sends them after the text, only
from `~/.lex/charts`, then deletes them). Charts are built from data the tool
fetches itself, never numbers the model supplies. Needs
`pip install -e ".[charts]"`. The model picks the form and the data: `kind`
price (one symbol, 50/200-day averages), line (2-4 series; prices rebased to 100,
or reported figures) or bar (reported figures by period, grouped). One unit per
chart; prices and reported figures never share one. Results carry flags the
model must voice: `large_one_day_moves`, `unusual_swings` (a reported figure
jumped, often a one-off), `averages_off_frame`. Reported figures are
consolidated, from Screener. Saved reports come from
`research_history`/`research_get`.

`kind` technical (`lex/chart_technical.py`): one symbol, `days` or `start`/`end`
(YYYY-MM-DD), and `indicators: [{name, params?}]` — at most 3 overlays on the price
and 2 panels under it. The catalog is generated from TA-Lib's own metadata
(`lex/indicators.py`), not hand-written; only what the metadata can't say is kept by
hand there: `DENY` (look-ahead/second-series/candle indicators), `OVERLAY_EXTRA`/
`PANEL_OVERRIDE` (placement), `GUIDES` (RSI 30/70 ...), `ALIASES`, parameter words
(`period`/`window`/`length` -> `timeperiod`, BBANDS `std`, `matype` names). A
non-price output of an overlay (SuperTrend's +/-1) is dropped by the scale guard and
reported as `outputs_not_drawn`. The tool returns each indicator's readings
(`percent_b`/bandwidth/squeeze for Bollinger, days beyond 70/30 for RSI, last cross
for MACD, generic last/low/high/percentile for the rest) so the model never does
rolling arithmetic. The phone-only read-only `chart_catalog(query)` tool lets the
model look indicators up; unknown names are refused with near matches and logged
(name only) at info level. Needs `TA-Lib` (in the `charts` extra; prebuilt wheels).
If you add an indicator rule, add a reference test against an independent calculation
in `tests/lex/test_indicators.py`; the bulk sanity test covers the whole catalog.

`PHONE_TOOL_NAMES` in `lex/imessage.py` is the phone's tool set: market data,
research, read-only watchlist status. Portfolio, order book, thesis notes,
memory writes and watchlist edits are terminal-only on purpose — a phone number
is the only credential on this channel and `web_fetch` is in the set. Widen it
consciously, like `RESEARCH_TOOL_NAMES`.

Credentials: `bridge/.env` holds `PROJECT_ID`/`PROJECT_SECRET` (don't read or
print it); the Lex `.env` is separate. Node lives in `~/.local/node` (pnpm too).

```bash
cp deploy/systemd/* ~/.config/systemd/user/ && systemctl --user daemon-reload
systemctl --user enable --now lex-bridge.service lex-kite-refresh.timer
journalctl --user -u lex-bridge -f           # bridge + Lex stderr
cd bridge && pnpm test && pnpm typecheck     # FAKE_LEX=<script> enables the process tests
```

Kite tokens: the timer logs in at 08:00 IST; a running Lex adopts the new token
from `~/.lex/kite_tokens.json` on its next auth error (`kite_data.authenticate`),
so nothing restarts. A failed Kite fetch must surface as an error — portfolio
uses `get_holdings(strict=True)` so it can never read as "no holdings".

## Notable gotchas

- Exchanges: a bare symbol is NSE if NSE lists it, else BSE (`kite_data.resolve`).
  `NSE:X`/`BSE:X` is taken as written. Kite labels all ~13,000 BSE rows `EQ`,
  bonds included, so only scrip codes 500000-599999 count as equities
  (`_get_bse_instruments`). A BSE-only company's Screener/BSE code is its Kite
  `exchange_token` (`bse_scrip_code`, used by `get_bse_token` after the static table);
  it is never borrowed for an NSE-listed name, because one symbol can be two
  companies (FOCUS). Search flags that as `same_symbol_different_company`. NSE-only
  feeds (NSE announcements, earnings calendar, FII flows) stay empty for BSE-only names.

- `market_events` "corporate_actions" is a real corporate-actions feed
  (`services/indian_data/corporate_actions.py`, NSE with a BSE-announcement
  fallback — check each row's `source`); insider (PIT) trades live under
  their own `insider_trades` key.
- Index history (`sector_indices.get_index_history`) comes from NSE, not
  Kite: `kite_data._symbol_to_token` filters `instrument_type == "EQ"`, so
  no index resolves through the instruments dump. An empty list means the
  endpoint was unavailable — `technicals` reports that as "unknown" rather
  than treating it as a flat index.
- The earnings calendar is NSE board-meeting intimations that mention financial
  results (`services/indian_data/earnings_calendar.py`): dates only, no EPS
  estimates/actuals, so only the pre-earnings flag can fire. FMP's plan here
  excludes Indian symbols (HTTP 402), so analyst estimates stay empty.
- Prompt-injection guard: `TAINTING` (web_search, web_fetch, deep_research,
  fund_research) and `GUARDED` (memory/thesis/watchlist writes, portfolio,
  order book) in `lex/tools/__init__.py`. Once a turn calls a tainting tool,
  `agent.run` withdraws the guarded tools until the next user message. New
  tool that writes state or reads private data -> add it to `GUARDED`; new tool
  that returns third-party text -> `TAINTING`. `web_fetch` also refuses
  non-public addresses (every redirect hop checked) and fences its output.
- Research subagents are tool-restricted by `RESEARCH_TOOL_NAMES` in
  `lex/delegate.py` — extend that set consciously, not automatically.
- No trade execution path — Lex is a research tool, not a broker client.
