# Guidance for Claude Code sessions in this repository

## What this is

A personal-use algorithmic trading system for Indian equities (NSE/BSE). It
handles real money. Treat every change to `execution/`, `common/config.py`, or
the strategy validation path as safety-critical.

Design documents are in `../Documents/`. **`MASTER_REFERENCE.md` is the entry
point** — read it first; it covers the whole system. The others go deeper on
specific areas. `PRE_LIVE_CHECKLIST.md` is the gate before real capital. **Read the relevant one before changing behaviour it specifies.** They
are not aspirational; they record decisions with reasoning, and the code is
expected to match.

## Non-negotiable invariants

Each is enforced in code and has a test in `tests/security/test_safety_invariants.py`.
If you find yourself wanting to relax one, stop and ask — you have probably
found a design conflict rather than an obstacle.

1. **`Recommendation` must never gain a sizing field.** No `quantity`, no
   rupee amounts, no executable stop price. It is the AI/deterministic
   boundary; sizing happens downstream in `execution/sizer.py` from config and
   live broker margin.

2. **Hard bounds in `common/config.py` are code, not config.** `MAX_ORDERS_PER_SECOND`,
   `MAX_RISK_PCT_PER_TRADE`, `MAX_DAILY_LOSS_PCT`, `require_human_approval`,
   `require_hypothesis`. Configuration tunes the system; it can never disable
   safety.

3. **No `eval`, `exec`, or dynamic import in the strategy path, ever.**
   Strategies are declarative data composed from the vetted primitive registry.
   If a feature seems to need code generation, it needs a new primitive instead
   — which is a reviewed change to `strategy/primitives/registry.py`.

4. **Secrets never render.** Use `SecretString`. Never log, prompt with, or put
   a credential in an exception message.

5. **Every position has a stop and a time exit.** The `ExitRules` schema requires
   both. A strategy that omits either does not parse.

6. **Fail closed.** AI timeout → skip the trade. Data stale → block entries.
   Component down → no new risk. Never fail open.

## Conventions

- **`Decimal` for all prices and money.** Never `float`. Convert only at the
  boundary of numerical libraries.
- **Timezone-aware UTC everywhere.** IST only at the display boundary and in
  market-hours logic. Ruff's DTZ rules are on and will catch naive datetimes.
- **Bars align to the session start (09:15 IST), not wall-clock hours.** A
  15-minute bar runs 09:15–09:30. Use `MarketCalendar.bar_open_time()`.
- **Square-off deadlines are per-stock**, not global — 15:10 CAS / 15:20
  non-CAS / 15:25 F&O, minus a buffer. Use `MarketCalendar.squareoff_deadline()`.
- **Session rules are dated.** NSE changed the closing auction on 7 Dec 2026
  (CAS stocks now trade continuously to 15:30; auction 15:30-15:40). Ask
  `MarketCalendar.is_continuous_for(moment, ...)` - it reads `CAS_SCHEDULE`
  for the moment's own IST day - never a fixed cutoff, or a replay of an
  earlier day is judged by today's rules (E04-S08).
- Pydantic models are `frozen=True, extra="forbid"` unless there is a reason.
- Strategies are pure functions over a `MultiTimeframeSnapshot` — no I/O, no
  randomness. This is what makes them backtestable by replay.

## Verifying your own work

**Static review does not catch behaviour.** Two real bugs shipped past a clean
code read in this repo:

- `Bar` used a Pydantic *field* validator for OHLC coherence. A field validator
  cannot see fields declared after it, so the `close > high` check was inert.
  A corrupt bar validated successfully and would have reached the indicator
  engine with no error raised.
- The log redactor's JWT pattern required a longer header than real tokens
  have, so short JWTs were logged in full.

Both read correctly. Both took under a minute to find by *running* them —
constructing a deliberately invalid bar, feeding a real token through the
redactor.

So when you add or change a safety-relevant claim, write the probe that would
catch it being false:

| Claim | Probe |
|---|---|
| "this validator rejects X" | Construct X; assert it raises |
| "secrets are redacted" | Pass a real-shaped secret; grep the output |
| "config rejects bad values" | Set the bad value; assert it fails |
| "the deadline is respected" | Compare against the real broker deadline |

Prefer a failing test over a comment asserting correctness.

## Before you commit

```bash
python ../scripts/story_gate.py             # all of the below, plus the audit, secret scan, pins
ruff check . && ruff format --check .       # = make lint - CI's exact commands
mypy src                                    # = make types
pytest tests/ -q -n 4                       # = make test; four workers as CI, Docker up, 0 skipped
# make cov = the suite with --cov-report=json:coverage.json, then
python scripts/coverage_gate.py coverage.json   # risk/ + sizer.py fully covered (CI runs it)
python scripts/doctor.py                    # = make doctor; Datastores FAIL is expected without secrets
```

Direct forms, because `make` is not installed on the Windows development
machine. The venv must be the one CI builds: `pip install -c constraints.txt
-e ".[dev]"` then the autobahn override (`make install` does both). The full
procedure, including the audit and promotion, is the /sdlc skill.

Never commit a `.env`, a credential, or anything under `data/`.

## Things that will bite you

- **Blind retry after an order timeout creates duplicate positions.** The
  recovery path is always: query the broker by `client_order_id`, adopt its
  answer, resubmit only if genuinely absent. See `LOW_LEVEL_ARCHITECTURE.md §8.2`.
- **Indicator warm-up matters.** `IndicatorSnapshot.ready` is False until enough
  bars exist. Trading off a 20-EMA built from 3 bars is a real bug that looks
  like a working system.
- **Prompt caching is a prefix match.** A timestamp or UUID anywhere in the
  cached prefix silently costs 10× on every call. Verify with
  `usage.cache_read_input_tokens` — if it is zero across repeated calls,
  something is invalidating the cache.
- **News content is untrusted input.** It goes through sanitization, then a
  structured-output AI call with bounded fields. Never concatenate article text
  into a prompt, and never let a free-form field from news reach a downstream
  prompt.
- **Every strategy backtest counts as a trial**, including parameter sweeps.
  Testing one strategy at 20 settings is 20 trials. The trial registry is
  append-only because deleting failures corrupts the Deflated Sharpe denominator.

## AI layer specifics

**The client is built (E10-S01, `ai/client.py`); nothing calls it yet.** The
prompts, schemas, budget and callers are E10-S02..S08 and E13-S03, and no live
call has been made: there is no API key here.

- Every model call goes through `AIClient.call`. It returns `AISuccess` or
  `AIFailure`, never raises, and an `AIFailure` has no output to read: a caller
  that gets one skips the trade. A test refuses a second import of the SDK.
- Model tiers (owner, OQ-15; checked against Anthropic's published list on 24
  Dec 2026): `claude-opus-5-6` (pre-market deep synthesis, once daily),
  `claude-sonnet-5-6` (in-session confirmation), `claude-haiku-5-5` (news
  triage). An ID that is not in `PUBLISHED_MODEL_IDS` (`common/config.py`) does
  not load. To use a newer model, read the published list that day and move the
  date beside it.
- Structured outputs always, and **never `messages.parse()`**: it validates the
  text before its caller can see `stop_reason`, so a refusal or a cut-off reply
  raises. Pass the Pydantic model to `AIClient.call`, which checks
  `stop_reason` first.
- The tier's limit covers the whole call, retries included. Add no other timer
  under it: one that ends together with the limit takes the cancellation for its
  own, and the SDK tries again past it (E10-S01).
- Redact text from the API or a model BEFORE it is cut: half a key does not look
  like one.
- `null` in `ai.timeouts_sec` means not measured, never "no limit": the call is
  refused unless the caller passes `finish_by`. A value comes from a timing
  test and goes to the owner before it goes into the file.
- Current models reject `temperature`/`top_p`. Steer with the prompt.
- `anthropic` stays below 1.0 until its own upgrade story: 1.x changes the HTTP
  library, 2.x the API version.

## Current state

**The one authoritative status is `Documents/MASTER_REFERENCE.md` §2** - per
package: empty, entrypoint only, components, or composed. This file carries no
test counts (ENG-037): the latest CI run is the count. What the code alone
will not tell you:

- **Nothing has ever placed a real order.** That needs credentials (B5), a
  static IP (B6) and two written answers from Zerodha - B1, the Algo-ID
  tagging (reopened 16 Nov 2026 by audit LEG-001), and B10, hosting (HAL-001).
  See Blockers, below.
- **Three processes run.** `python -m algotrader.execution` (E23-S08) builds the
  execution service from validated configuration, trades paper, and refuses
  LIVE until a broker session can reach it (E02-S01). `python -m algotrader.api`
  (E17-S01) serves the dashboard's login and shell, and refuses without its
  certificate, secrets and WireGuard address. `python -m algotrader.notifier`
  (E19-S01) is the Telegram bot; it refuses without its token and chat id, and its
  heartbeat says DEGRADED until E19-S03 sends alerts. Every other service's
  `__main__` exits 69, naming the story that builds it.
- **To write to the owner, add a `Template`** in `notifier/messages.py`: it redacts,
  bounds and escapes each value. **To end a task, use `end_task`**
  (`common/tasks.py`): one `cancel()` can be lost.
- **A dashboard route is private by doing nothing**: `api/gate.py` wraps the
  application and lets through a live session, or a path in `gate.PUBLIC`. It
  asks once, when a request starts, so a stream must ask again and end with the
  session; `api/connections.py` cuts any answer after 30 s. No inline script or
  style: the policy blocks it, and a test looks.
- **A gateway is not a trading system**, and E15-S04's rule is the one to hold
  onto: a position without a live stop must not survive a cycle.

How each package came to be, story by story, and every belief that turned out
false on the way, is in `Documents/ENGINEERING_HISTORY.md`. **Grep it for the
component before changing one**: each entry there is a trap already stepped in.

### The architectural fact to keep in mind

**Built is not running.** The strategy loop (`signals/loop.py`, E13-S01)
composes ingestion, indicators and strategies in code, but no process runs the
feed or the loop: both entrypoints refuse, naming E23-S10. The tests and the
SIT suites under `tests/sit/` assemble components in-process;
`tests/integration/test_tick_to_trigger.py`, the first test written to find
what component tests cannot, found a HIGH-severity defect on its first run.
Until the feed and the loop run as processes, treat every "it works" as scoped
to what the test assembled.

### Lessons that apply everywhere

Each is a pattern that recurred. The quoted beliefs are the entries in
`Documents/ENGINEERING_HISTORY.md` that taught it.

- **Present is not enforced.** Grep for a field's readers before believing it
  binds ("Every strategy declaration is enforced", "A validated config key is
  a control", "A guardrail that exists, guards").
- **Unknown is never zero, false or empty.** `or 0`, a `false` default on a
  hazard flag and "no rows" each turned unknown into fine ("`or 0` is a
  harmless default", "A missing row is an unknown row", "No rows means
  unknown").
- **Test the path the caller takes**, not the helper it delegates to ("Coverage
  means the tests would catch it").
- **A test can pass for the wrong reason.** Build the fixture so the check under
  test is the only thing that can refuse, assert the reason rather than the
  exit code, and assert what should be true rather than what the code does
  ("`match=` checks the refusal's reason", "A test that X is ignored proves X
  is ignored", "A unit test for the path is a regression test for the path").
- **Any untrusted string reaching a log or a message is forgery and a size
  risk.** Bound it and redact it where it is written ("Validating the untrusted
  field fixes log forgery", "Capping the count bounds the output").
- **When the vocabulary is the broker's, list what you accept**, never what you
  reject ("An unrecognised order status is handled").
- **A market constant comes from the exchange's own publication, dated** ("0.05
  is the NSE tick", "Every stock has a price band", the session rules above).
- **A fake is not neutral.** One that accepts every call or fills everything
  hides the failure path ("A fake account is a neutral stand-in", "A fake that
  accepts every call is a safe fake").
- **The local gate is CI's commands in the constrained venv**, and an audit can
  turn red with no dependency change ("The local gate runs what CI runs", "A
  clean audit stays clean until the dependencies change").
- **What the database does is learned from the database** - an integration
  test - not from the models, the driver or a stand-in store ("The models
  describe the database", "`rowcount` counts the rows", "`None` in a JSONB
  column is NULL").
- **After an ambiguous failure, query - never retry - and never trust our row
  over the broker's**: every exit is `min(book, broker)` ("A restored position
  is one the broker holds").
- **A correction lands where the claim is read**, not only where it is enforced
  ("The code is corrected, so the record is").
- **A lesson written down is not a lesson learned** until a test or the type
  checker holds it ("A lesson written down is a lesson learned").

### Corporate actions — read before touching `ohlcv`

- **Raw OHLC is immutable (BR-15).** Adjusted price = `raw * price_adj_factor`,
  applied by the repository on read. Never adjust a stored price in place — the
  second corporate action compounds the first with no error and no failing test.
- **Only `recompute_factors` writes the factor columns.** The ingest path omits
  them from both its column list and its `ON CONFLICT` set on purpose; adding
  them "for symmetry" would reset every adjusted bar on the next backfill.
- **BR-16 is structural.** `BarRepository` has no method returning raw prices.
  `raw_bars_for_audit()` is the deliberate exception and nothing in the trading
  path may call it.

### Blockers

| | State |
|---|---|
| B2 `market_protection` | ✅ Closed — present in kiteconnect 5.2.1 |
| B4 historical data pricing | ✅ Closed — Connect ₹500/mo bundles WebSocket + historical |
| B7 `autobahn` CVE-2020-35678 | ✅ Closed 24 Aug 2026 — upgraded to 26.7.1; 26.10.2 since 29 Oct 2026 (CVE-2026-116579) |
| B3 NSE holiday list | ✅ Closed 24 Aug 2026 — 2026 verified, 245 sessions. **Renew each December** |
| B1 Algo-ID tagging | ❌ **Reopened 16 Nov 2026 (audit LEG-001).** Closed 9 Sep 2026 as not applicable on the SEBI text alone; the NSE standard tags sub-threshold API algo orders with a generic algo ID and who sends it is unconfirmed. Live mode refuses to load without `broker.algo_tagging_confirmation` (Zerodha's written answer). **Researched 21 Nov 2026** (`Documents/RESEARCH_ALGO_TAGGING_AND_HOSTING.md`): the broker sends the generic ID (`"99999"`, NSE/INVG/69255 8.2.4) and Zerodha staff say the client passes none - keep `algo_id` unset; only the written answer is missing |
| B10 hosting | ⚠️ **Open (HAL-001); researched 21 Nov 2026 - self-hosting supported.** NSE standard I(h) ("hosted on brokers' cloud servers") is a broker obligation; NSE's FAQ (3 Nov 2025, Q5) has a tech-savvy client host "at their end", Zerodha staff allow any cloud from the registered IP, and no text puts a client's server in India. Residual: NSE/INVG/73992 restates I(h) without Q5. India-region hosting is this system's own rule. Needs Zerodha in writing; B6 need not wait |
| B5 daily login | ⚠️ Needs real credentials |
| B6 static IP | 🔍 **Order endpoints only** — does not block development |
| B8 NSE data access | 🔍 **Not a VPS question for development** (23 Nov 2026): from the dev host, an Indian ISP, NSE's home page answers 403 but every endpoint the data stories need answers with browser headers and no cookie - bhavcopy (UDiFF), ASM/GSM, F&O ban, price bands, equity master, index closes, corporate actions, event calendar, FII/DII. `scripts/check_data_reachability.py` re-checks it on the production host |

`make doctor` reports all of this at runtime.

### How to do the work

**`/sdlc` is the driver.** Invoked with no argument it means: find the next
item, take it through business analysis, research, architecture, development,
four rounds of QA, promotion to the QA branch and SIT — then stop. With an
argument (`/sdlc E14-S02`) it means that item; `/sdlc batch N` and `/sdlc lanes`
take several. See `.claude/skills/sdlc/SKILL.md`.

**`Documents/ENGINEERING_STANDARD.md` is the reference** it calls into: the
invariants, the verification ladder, and the anti-pattern catalogue that
encodes the failures recorded in `Documents/ENGINEERING_HISTORY.md`.

**This file holds standing guidance only.** A story's lessons go into
`Documents/ENGINEERING_HISTORY.md`; a lesson that changes how every story is
done also earns a line under "Lessons that apply everywhere" above.
`tests/unit/test_doc_claims.py` keeps this file under 300 lines, because it is
loaded into every session and it reached 1,854 by accretion.

**PROD is never promoted without explicit permission**, asked for and given in
the conversation. `promote.yml` carries an unconditional `exit 1` on that path;
it stays.
