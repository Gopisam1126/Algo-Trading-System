# Engineering history - what was built, and what turned out false

Moved here from `Code/CLAUDE.md` on 22 Dec 2026 (E23-S12 part 4), word for
word, from commit 586e05b. `Code/CLAUDE.md` is loaded into every Claude Code
session, and by then most of its 1,854 lines were this record. That file now
holds the standing guidance - invariants, conventions, traps, blockers - and a
short index of the lessons below; this one holds the record itself.

- **This is history, not status.** `Documents/MASTER_REFERENCE.md` §2 is the one
  authoritative status. Each statement below is as it was written at the time;
  where one and §2 disagree, §2 is right.
- **A story's lessons are added here**, under its own heading at the end of
  "Things that turned out to be false". A lesson that changes how every story
  is done also earns a line in `Code/CLAUDE.md`'s index.
- **The doc-claims checks hold this file** (`scripts/hooks/doc_claims.py`): no
  hand-written test count, no denial of built code, B1 shown as reopened, India
  hosting not cited as a regulation.

## Current state (as it stood on 21 Dec 2026)

**The one authoritative status is `Documents/MASTER_REFERENCE.md` §2** - per
package: empty, components, or composed. This section is history and lessons;
where it and §2 disagree, §2 is right (audit ENG-038: this section said in one
paragraph that the stop, book and reconciliation exist and in another that they
do not). It carries no test counts (ENG-037): the latest CI run is the count.

**The deterministic path runs from tick to an approved `RiskDecision` and now
through `execution/gateway.py` to a submitted broker order.** The keystone
sentence that led this file for months — *"nothing turns that decision into an
order"* — is no longer true. What is still true: nothing has ever placed a real
order, because that needs credentials (B5), a static IP (B6) and two written
answers - B1, the Algo-ID tagging (closed 9 Sep 2026 as not applicable,
REOPENED 16 Nov 2026 by audit LEG-001), and B10, hosting (HAL-001); research
on 21 Nov 2026 expects both to come back in this system's favour - and because the pieces around
the gateway are unbuilt. One process runs: `python -m algotrader.execution`
(E23-S08) builds the execution service from validated configuration, trades
paper, and refuses LIVE until a broker session can reach it (E02-S01). The
other eight services exit at start, naming their story. Every live risk input now has a producer -
health from heartbeats (E20-S05), ATR, margin and correlations (E15-S14) - but
each reads a source nothing fills in production yet: heartbeats from six
services that only refuse, and daily bars, which E03-S01 loads from NSE's
bhavcopy but nothing yet runs each morning (E11-S02). So the production engine
still rejects every signal, now for reasons it names. Paper mode exists
(E15-S10): a simulated Kite client behind the real adapter, so a paper session
runs the code that trades. Strategies persist (E12-S01): an immutable document
per registered strategy, loaded and re-verified at start; only STRATEGY_ENGINE
4's transitions move it (E12-S02), and a live one that decays is demoted and
retired by the degradation monitor (E12-S10), which nothing schedules yet
(E23-S09, the orchestrator). **The strategy loop
exists (E13-S01)**: planned symbols' sealed bars folded once, state published,
runnable strategies evaluated and routed by state - and its LIVE and PAPER
routes end at a port, because the AI review that comes next (E13-S03) does
not exist, so nothing it produces reaches `stream:signals` yet. With no market
context (E09) there is no regime, and nothing fires. The order state machine (E15-S03),
protective stop attachment (E15-S04), the position manager (E15-S05), the
reconciliation loop (E15-S09), fill booking (E15-S12), the execution
service that drives them from `stream:signals` (E15-S13) and the square-off
timer that gives every position its time exit (E15-S06) now exist. **A gateway is not a trading
system**, and E15-S04's rule is the one to hold onto: a position without a live
stop must not survive a cycle.

Built and tested as components (counts: the latest CI run; it must say
0 skipped - without Docker the container-backed tests skip):

- **Foundations** — domain models, config with hard bounds, `SecretString`,
  redacting logging, NSE calendar, broker protocol, strategy DSL.
- **E01 persistence** — TimescaleDB schema with BR-1..BR-20 as constraints,
  async repositories, hash-chained audit log, Redis primitives,
  archive/restore, CI with gated promotion to QA.
- **E02 broker** — Kite auth and daily re-auth scheduling, read-only/trading
  split, error taxonomy, instrument sync, live margin, rate limiter capped at
  5 OPS.
- **E05 ingestion** — WebSocket client built on `websockets` against the
  documented binary protocol, reconnection with an explicit `FeedGap`, tick
  validation, dedup, outlier filter, session-aligned bars, quote state.
- **E06 indicators** — incremental EMA/SMA/RSI/ATR/MACD/Bollinger/VWAP/
  VolumeRatio and ADX (with +DI/-DI, E06-S02) verified against TA-Lib, warm-up
  orchestration, multi-timeframe snapshot, pivots and opening range. ADX is in
  the standard set; the `adx_above` primitive that would read it
  (STRATEGY_ENGINE.md 3.2) is not built.
- **Strategy runtime** — the 27 primitives now execute.
- **E14 risk engine, partial** — the ordered fail-fast check pipeline
  (E14-S01), pre-conditions 1–4 (E14-S02: kill switch, health gate, trading
  window, no-trade window), symbol eligibility 5–7 (E14-S03: tradable, slot
  available, not already held) and portfolio exposure 8–10 (E14-S04:
  correlation, sector, net directional, plus the rolling correlation matrix)
  loss limits 11–12 (E14-S05: daily loss, consecutive losses, each with a
  latch so a halt cannot clear itself) and margin and timing 13–14 (E14-S06).
  **All fourteen exist**; `all_check_ids()` is the list, derived from the
  group constants so it cannot drift. A check that *raises* is a REJECTION,
  not a skip, reported as `RISK_ENGINE_FAULT` — the one `RejectReason` that
  means "the system is broken" rather than "the answer is no".
- **E14-S07 sizing** — `execution/sizer.py`. Risk budget over an ATR-derived
  stop distance, clamped by position value, slot capital and broker margin,
  then **floored** to a whole lot. Flooring is what makes "risk never exceeds
  `risk_pct`" true; rounding to nearest breaks it on every round-up. The
  binding clamp is recorded, so a surprisingly small position is explainable.
- **E14-S10 exposure clamps** — the sector and net-directional caps bind, as
  two more entries in the sizer's `min()`. Sector is unsigned; net directional
  is signed, so a short into a long book has *more* room, not less.
- **E14-S08 slots** — `execution/slots.py`. `EPIC01_TECHNICAL_SPEC.md §8.4`'s
  three layers composed: ask the database which slots are open, take a
  short-lived Redis lock on a free index, and let `uq_open_slot` be the
  guarantee underneath. **The lock guards the insert, not the position** —
  positions live for hours and `MAX_TTL_MS` is 300s, so a lock held for a
  position's life would either expire mid-position or need a heartbeat that
  goes quiet exactly when the process dies. The database row holds the slot.
  Reconciliation reports three drift categories separately, because a leaked
  lock self-heals on its TTL, a stale record never does, and a missing record
  is the direction that *understates* occupancy. Task 2 (the priority queue)
  was split out as **E14-S11**: nothing computes an expectancy, so ranking on
  one would mean inventing it.

- **E14-S09 the halt controller** — `execution/halt.py`. Three persisted
  latches (kill switch, daily loss, consecutive loss), each carrying why, when
  and by whom. **Arming is idempotent and the first reason wins**: if the loss
  limit stops the day and the broker then disconnects, the operator must still
  see that a loss limit stopped it. Reads fail closed on every path, including
  an unparseable record — a latch whose payload cannot be read is not evidence
  that trading may resume. `clear()` takes an `OperatorAction` that cannot be
  constructed without a named human, so an automatic un-halt would require code
  that invents a person. The controller holds a Redis client and nothing else,
  which is how "halting must never disable the exit path" is made structural.
  Tasks 1 and 4 split out as **E14-S12** (transport, needs credentials) and
  **E14-S13** (close command, needs an order path).

- **E15-S01 the order gateway** — `execution/gateway.py`, the only path from a
  decision to a broker. Generates §8.2's deterministic `client_order_id`, which
  was *consumed* in three places and *generated* nowhere; attaches market
  protection (and an `algo_id` only if one is configured — none is; whether a
  sub-threshold client must send a generic one is B1, reopened by audit LEG-001); refuses anything the risk engine did not
  approve; takes a rate-limiter token only after the order is known to be
  valid, so a rejected decision never spends one. **The tick resolver is wired**
  — E02 left the adapter refusing every priced order with `NO_TICK_RESOLVER`,
  and the repository now exposes a synchronous `tick_size` that raises rather
  than defaulting to 0.05.

- **E15-S02 idempotency** — the gateway now records an order **before** calling
  the broker and attaches the broker id after, and an ambiguous failure is
  **queried, never retried**. A gateway cannot be constructed without a store,
  so there is no configuration in which orders are placed untracked.
  `OrderNeverLandedError` is raised rather than resubmitting automatically:
  §8.2 grants permission to resubmit, not an obligation, and if the absence
  call is ever wrong an automatic retry is a second real position.
  **What this found in existing tests:** `test_the_limiter_is_consulted_once_per_submission`
  submitted the SAME decision three times and asserted three orders reached the
  broker — the duplicate this story prevents, written down as a passing
  assertion. Corrected to three distinct signals. Mutation: 12 injected, 12
  killed, including "retry instead of query".

- **E15-S03 the order state machine** — `execution/order_state.py`. One frozen
  table of legal transitions, verified at import to be exhaustive over
  `OrderStatus` and to agree with `OrderStatus.is_terminal` — two independent
  definitions of "this order is finished" that must not drift. A terminal state
  has an empty target set, so a `FILLED` order cannot become `CANCELLED` and
  erase a position that exists. Re-observing the same state is a no-op, because
  reconciliation polls every 30s and an alarm that is always on is not read.
  **§8.2's diagram turned out to be the happy path, not the table** — see the
  five groups of edge now documented there. Wired into the gateway's resume
  path, which had been inspecting only `broker_order_id`.

- **E15-S04 protective stop attachment** — `execution/protective_stop.py`, and
  the story carrying invariant 5. The sequence is **place → verify → on any
  failure exit → on a failed exit halt**. The only way to obtain an
  `EstablishedPosition` is to come out of the good end of it, so a caller
  cannot hold one for an unprotected position — the check stops being something
  anyone has to remember. A contained failure does not stop the day; a failure
  to exit arms `HaltReason.NAKED_POSITION`, a new member rather than a borrowed
  neighbour. **No migration was needed**: the stop's `client_order_id` is
  derivable from the position's `correlation_id` with `intent=STOP`, so
  reconciliation can find a stop it never saw placed. Mutation: 17 injected,
  17 killed.

**Empty (`__init__.py` only):** none, since E10-S01 built the client in `ai/`.
**Entrypoint only** - a `__main__`
that exits 69 naming the story that builds it: `orchestrator/` (E23-S09),
`macro/` (E09-S07) - and `api/` until E17-S01 built the dashboard's login (24 Dec
2026), `notifier/` until E19-S01 built the Telegram bot (30 Dec 2026). `premarket/` holds the base universe
loader (E07-S01), the bhavcopy (E03-S01), the surveillance roster (E04-S01, S02) and
the F&O ban list (E04-S03), the CAS scope (E04-S05), the price bands
(E04-S04), the corporate actions and earnings flag (E04-S06), the stored-bar
check (E03-S04), the sector sync (E07-S07), the
index closes with relative strength (E06-S07), the hard filters (E07-S02),
the Tradeability Score (E07-S03), the ranked shortlist (E07-S04) and its explanation (E07-S05), and
the pipeline's frame (E11-S01) and its first two stages, the 05:30 data sync (E11-S02) and the
06:30 universe (E11-S03). `execution/` holds the
whole order path: risk engine, sizer, slots, halt and loss latches, gateway and
state machine, protective stop, position book, reconciliation, square-off,
autonomy gate, day ledger, end-of-day verdict and the service that drives them,
**composed into a process** by `execution/composition.py` (E23-S08).

### The architectural fact to keep in mind

**Nothing composes the packages that are built, except execution.** No module
in `src/` imports both `ingest` and `indicators`, and no process runs the feed
or the signal loop (E23-S10). The tests are claims about *components*;
there is exactly one test of the *system*, `tests/integration/test_tick_to_trigger.py`,
written deliberately to find what component tests cannot — and it found a
HIGH-severity defect on its first run. Assembly is E11 and E13. Until it
exists, treat every "it works" as scoped to a part.

> **Corrected 22 Dec 2026 (E23-S12 part 4):** the first sentence stopped being
> true with E13-S01 - `signals/loop.py` imports both `ingest` and `indicators`.
> What still holds is that no process runs the feed or the loop (E23-S10).
> `Code/CLAUDE.md` carries the corrected statement.

### Things that turned out to be false

Recorded because each was believed, written down, and wrong.

- **"The 27 primitives are implemented."** They were `PrimitiveSpec` records —
  name, category, parameter bounds — with no function behind any of them, while
  `compile_strategy`'s docstring promised a runtime evaluator that did not
  exist. A strategy would validate, hash, persist, activate, and never fire.
  Now implemented, with a test asserting declared and implemented are the same
  set.
- **"`autobahn` is never imported."** `kiteconnect/__init__.py` imports
  `.ticker` unconditionally, so autobahn and Twisted load into every process
  that touches the broker layer whether or not a ticker is constructed. *Not
  using a package is not the same as not having it.* B7 was closed by
  upgrading to 26.7.1 — the `==19.11.2` pin is declarative, not a runtime
  requirement. Now 26.10.2 (CVE-2026-116579, 29 Oct 2026).
- **"A clean audit stays clean until the dependencies change."** The E15-S12
  promotion failed QA's audit with no dependency change: four advisories
  (three urllib3, one Twisted) were published between the DEV run and the QA
  run. urllib3 was bumped to 2.8.0. Twisted has no fix and cannot be removed,
  so `CVE-2026-106454` (IMAP4 *server* ReDoS in `twisted.mail`) is ignored by
  ID — and `TestTheAcceptedTwistedAdvisories` proves it unreachable and fails
  when Twisted's version moves. It recurred twelve days later (27 Oct 2026):
  certifi, filelock, setuptools and five more Twisted server advisories - and
  hours later, between the local audit and the CI run, msgpack and a Twisted
  DNS-client advisory. Seven accepted IDs now, each mapped to its subsystem.
  Again on 29 Oct 2026, mid-story: autobahn CVE-2026-116579 (permessage-brotli,
  server side, unreachable here) - FIXED by moving to 26.10.2 rather than
  accepted, because a fix existed. And on 3 Nov 2026 (E20-S05): four pyasn1
  decoder DoS advisories and a Twisted HTTP/2 rapid-reset, published 29 Oct.
  pyasn1 0.6.5 and Twisted 26.10.0 - the first STABLE Twisted with the fixes -
  closed all five AND the seven accepted Twisted IDs. `ACCEPTED_ADVISORIES` is
  now empty and the audit ignores nothing. And on 7 Dec 2026 (E07-S03),
  between a green gate and the push: thirty `filelock` advisories (pip-audit's
  cache lock, via CacheControl[filecache]), fixed by 4.3.2. The reinstall
  "succeeded" and the audit still read 4.2.4 - pip had left the old
  `.dist-info` holding only its `REQUESTED` marker, and a nameless
  distribution is still a distribution to an audit. Verify after every swap.
  The local venv had also drifted from `constraints.txt` on 17 packages, and
  the local lint skipped `migrations/`: install from constraints and run CI's
  exact commands before trusting a local gate. Never add an `--ignore-vuln`
  without adding it to `ACCEPTED_ADVISORIES` and an executed reachability
  check beside it.
- **"The fourteen checks plus the gateway make a decision safe to send."** A
  `RiskDecision` carried no identity of what it decided, and the gateway took
  it beside a recommendation in a separate argument. The SIT harness paired
  every decision with a freshly minted recommendation for weeks and nothing
  noticed (AUDIT-006, SIT-008). A decision now carries correlation id, symbol
  and direction, and `build_entry` refuses a pair that does not match.
- **"An unrecognised order status is handled."** It became `RECONCILE_REQUIRED`
  - and `is_live`, a denylist, counted that as a protecting stop (AUDIT-009).
  Liveness is an allowlist now. *When the vocabulary is the broker's, list
  what you accept, never what you reject.*
- **"Every strategy declaration is enforced."** `max_entries_per_day` (default
  1 on every strategy), `entry_window`, `min_bars_since_open` and `sectors`
  were enforced by nothing (AUDIT-012); `stop: r_multiple_target` compiled
  (AUDIT-013). Grep for a field's readers before believing it binds.
- **"Holding a credential in a SecretString keeps it out of the logs."** Only
  if it IS held in one: `KiteFeed.access_token` was a plain `str` on a
  dataclass whose repr prints it, and the redactor missed quoted keys and
  Kite's `token key:secret` header (AUDIT-007, -008). A test now scans every
  class in `src` for credential-named `str` fields.
- **"The outlier filter only drops bad prints."** It dropped every print after
  a genuine move bigger than its bound, for the rest of the session (AUDIT-011).
  A filter whose baseline moves only on what it accepts can lock up.
- **"The models describe the database."** Three indexes declared from `text()`
  alone attached to no table and were built by nothing (AUDIT-019). The
  schema is now compared with the migrations, and every declared Index must
  be in the metadata.
- **"`Applicability` gates the strategy."** It was parsed, validated and folded
  into the content hash, then read by nothing. A TRENDING-only strategy fired
  freely in a rangebound market.
- **"Coverage means the tests would catch it."** Mutation testing injected 15
  plausible defects; two survived, both because the tests exercised a helper
  directly rather than the path that calls it.
- **"Validating the untrusted field fixes log forgery."** It fixes it for
  *that field*. Log forgery has now been found three times — QA-SEC-16 on
  `OrderRequest.symbol`, QA-SEC-28 on `Trigger`/`Recommendation`, QA-SEC-30 on
  E14-S03's surveillance-restriction labels, which come from a different
  source entirely. The pattern is **any untrusted string interpolated into a
  rejection detail forges a log line**, and fourteen checks are each free to
  interpolate whatever they read. The rule now lives in `CheckOutcome`, where
  details are constructed, so a check written next year gets it for free.
  When a defect recurs a third time, fix the class, not the instance.
- **"Capping the count bounds the output."** It does not. `MAX_RESTRICTIONS_
  NAMED = 8` still allowed an 80,054-character detail from eight long labels
  — written one story after QA-SEC-29, in a comment that cited QA-SEC-29.
  Bound the thing that reaches the log and the database, not the thing you
  happened to be counting.
- **"Moving the rule to where the value is constructed closes the hole."** It
  closes it for *that* constructor. QA-SEC-30 put log-forgery escaping in
  `CheckOutcome`, which covers every detail a CHECK produces — and missed
  `RiskDecision`, the second constructor for the same field, which the sizer
  writes through. Fourth occurrence of one defect. The definition now lives in
  `common/text.py` and both use it; a test asserts they hold the same function
  object. QA-SEC-38.
- **"A safety gate that is present is a safety gate that works."** A
  square-off deadline on any day but today passed the runway check, so check
  14 silently stopped gating — while still appearing in every log line and
  every test that used a sane deadline. A control that is present and inert is
  worse than one that is absent, because nothing prompts anyone to look.
  QA-SEC-37; now unrepresentable at construction.
- **"A risk check can be a pure predicate over current state."** Not when the
  state is a running total. A daily loss limit trips precisely when losing
  positions are open; one of them closing at a profit lifts
  `realised_pnl_today` back over the threshold and trading silently resumes.
  `consecutive_losses` is worse — one winning close resets it to zero.
  `LOW_LEVEL_ARCHITECTURE.md §8.1` says HALTED is *terminal for the day* with
  no automatic un-halt, and a predicate over a mutable number cannot express
  "terminal". Both loss checks read a **latch** as well as the live figure.
- **"Configuring a limit means the limit is enforced."** `max_sector_exposure_pct`
  and `max_net_directional_exposure_pct` were in `system.yaml` since the
  beginning and were binding on nothing. **Closed by E14-S10**, which made them
  two more clamps in the sizer's `min()`. Risk checks run *before* sizing, so
  they cannot know the candidate's notional and can only refuse a book that is
  *already* at a cap; and `LOW_LEVEL_ARCHITECTURE.md §5.7`'s sizing formula
  clamps on position value, slot capital and broker margin only. A number in a
  config file is not a control. E14-S10 raised.
- **"`frozen=True` makes the context immutable."** It freezes the *binding*,
  not what it points at. `RiskContext` accepted a `list` for a `tuple`-typed
  field, leaving the caller holding a live reference into state the checks
  were about to read. JSON has no tuples, so any deserialised context is the
  route in. QA-SEC-32.
- **"The symbol validator is applied."** It was — on `OrderRequest`, and only
  there. The same untrusted broker value reaches `Trigger` and
  `Recommendation` first, and the risk engine logs it on every rejection. A
  newline in a symbol forged two lines reading *"CRITICAL kill switch disarmed
  by operator"* into the log an incident would be reconstructed from. A
  validator applied to one of three boundaries is not a validator: define it
  once, above the first model that needs it.
- **"`HEALTH_GATE_FAILED` means the health gate failed."** It also meant
  "a check raised", "no sizer is configured" and "sizing raised", because
  `RejectReason` had no member for an engine fault and the nearest plausible
  neighbour got borrowed. SIT found it by walking a whole session: 340
  tradable minutes all rejected as HEALTH_GATE_FAILED with every service
  healthy. `signals_rejected_total{reason}` is the metric that turns "why
  isn't it trading?" into a glance, so a wrong label there costs exactly the
  glance it exists to provide. Now `RISK_ENGINE_FAULT`. See SIT-001.
- **"The repository already holds it."** E15-S01's build concern said to wire
  the tick resolver to the instrument repository, "which already holds the
  per-instrument tick size from E02-S06's sync". The **table** held it. The
  **repository** did not: `refresh_cache` selected only `id` and
  `tradingsymbol`, and there was no accessor at all. A note about a capability
  is not the capability — read the consumer before designing around it.
- **"`Final` marks a constant."** Not inside a dataclass. An annotated
  assignment without `ClassVar` declares a **field with a default**, so
  `OperatorAction.FORBIDDEN` — the list of names that are not people — would
  have become a third constructor parameter. A caller could then pass their own
  empty allow-list and clear a halt as "system", defeating the exact bypass the
  type exists to prevent, through the type's own constructor. mypy reported it
  as a typing nit; it was a safety defect. E14-S09.
- **"A guardrail that exists, guards."** `keys.py` says no key literal may live
  outside it and that a test enumerates the builders. The test checked one
  direction — every *listed* name is callable — and never that every *defined*
  builder is listed. Two had already slipped through (`data_rate_limit`,
  `broker_session`), invisible to the check meant to enumerate the keyspace.
  The docstring names the cost itself: a typo'd key does not raise, it reads
  `None` — "no position", "no plan", **"kill switch not set"**. KEYS-001.
- **"A test named `..._is_catchable` establishes that it is catchable."** Two
  did not. Both asserted `pytest.raises((psycopg.errors.UniqueViolation,
  Exception))`, and **`Exception` in a `pytest.raises` tuple matches
  anything** — a typo, a connection failure, an `AttributeError`. Neither test
  could fail, while both read as though they pinned the exception type down.
  It mattered exactly where they were: `EPIC01_TECHNICAL_SPEC.md §8.4` tells
  callers to catch the unique violation and treat it as *"slot taken"*, and
  SQLAlchemy wraps every DBAPI error — so the psycopg type the spec names
  arrives as `sqlalchemy.exc.IntegrityError` with the original on `.orig`.
  Catching the named type alone would miss every real occurrence and turn the
  expected outcome into an unhandled crash during position opening. Both now
  assert through `is_slot_taken()`. E14-S08.
- **"Bounding the output means asserting the output is small."** A mutation
  that removed the cap on a drift description *survived* a test asserting
  `len(describe()) < 300`, because twenty slot indices are short enough to fit
  either way. Length was measuring the values, not the rule. Assert **how many
  values are named**, not how long the string came out. Third variation on
  QA-SEC-29 in this repository.
- **"Guarding the operands guards the expression."** `pearson` refuses a series
  with zero variance — a correct guard, and not the one that mattered. The
  division below it used `sqrt(var_l * var_r)`, and the **product** of two
  strictly positive variances can underflow to zero: 9.667e-293 times 3.611e-34
  is not representable, so `sqrt` returned 0.0 and the division raised
  `ZeroDivisionError`. `correlations_against` catches `CorrelationError` and
  only that, on purpose, so the escape turned "one pair could not be computed"
  into "the whole correlation row failed". Take each root first. CORR-001.
- **"A property test cannot be wrong about its own domain."** The correlation
  invariance test drew returns from `st.floats(-0.2, 0.2)`, which includes
  1e-160 — a series whose variance is so small that rho is rounding noise, and
  where a rescale flips it between 0 and ±1. It had been falsifiable since it
  was written; a 20,000-case sweep finds 4,335 violations under the *old*
  denominator too. Fixing CORR-001 made three times as many such inputs
  computable and so raised the chance of drawing one. **Bound the strategy, not
  the tolerance** — a 0.02% move is a real market day, 1e-160 is not any market
  day, and a tolerance wide enough for noise stops catching the cancellation
  bug the test exists for. CORR-002.
- **"`or 0` is a harmless default."** It is the same defect as every entry
  above, one layer further out — at the boundary where an external number
  *enters*. `fetch_margins` read `Decimal(str(available.get("cash", 0) or 0))`,
  so a renamed, missing or explicitly null Kite key produced
  `available_margin = 0` with no error, no log line and no metric. The risk
  engine then did its job perfectly and refused the trade as
  INSUFFICIENT_MARGIN — sending an operator to inspect a fully funded account
  while the real fault, a changed broker API, went unreported. **A correct
  downstream check makes an upstream lie more convincing, not less.** The
  distinction that matters is *the broker said zero* versus *the broker did
  not say* — `require_field` now refuses to collapse them, and counts an
  explicit `null` as absent because Kite sends those. AUDIT-001/002.
- **"A config field describes what the system does."** `nse_holidays.yaml`
  declares `special_sessions` with a per-entry `trade:` flag. Nothing read the
  block. Standing down on Muhurat — the recorded decision — happened anyway,
  because the 2026 date falls on a Sunday. **The behaviour was right by
  accident**, and an operator who flipped the flag would have changed nothing
  and had no way to find that out. Same shape as the two exposure caps that
  were configured and binding on nothing (E14-S10). The loader now refuses a
  `trade: true` it cannot honour, at load, in the pre-market — not at 13:00 on
  Diwali. AUDIT-003.
- **"Fail closed" was true of the checks and false of the context they read.**
  All six fields describing the session's risk state carried a *permissive*
  default — `kill_switch_active: bool = False`, `unhealthy_services = ()`, both
  loss latches `False`. So "is the kill switch on?" answered **no** whenever
  nobody asked, and there was no way to say "I don't know". The fourteen checks
  were all correct; what they read defaulted to the safe-looking lie. Making
  the six explicit broke **137 existing tests**, every one of which had been
  relying on unknown meaning fine — which is the measurement of how invisible
  this was. The rule they broke was already written on the field directly above
  them: *"`None` means the broker did not answer, which is a rejection and
  never an assumption."* AUDIT-005.
- **E15-S05 position manager** — `execution/positions.py`, the book. A tracked
  position is one of three **types**, not a status field: `ProtectedPosition`
  (holds an `EstablishedPosition`), `ExitingPosition` (a live exit whose fill is
  unconfirmed), `UnverifiedPosition` (restored from a row, protection unknown).
  It carries **the fill-confirmation trigger** E15-S04 recorded as belonging
  here, so the protective stop is no longer built-and-unwired. Fills are
  confirmed on `filled_quantity`, never status. Mutation: 24 injected, 24
  killed.

- **E15-S09 reconciliation loop** — `execution/reconciliation.py`. Read
  everything, then act; never act on a partial view. Unknown positions are found
  **per side** (bought, sold), because net quantity is not monotone and a net
  check halts the day on its own exits. Any unexplained MIS fill halts; the loop
  never trades a position it did not open. A key on two broker orders halts as
  `DUPLICATE_ORDER` (REC-001). Every booked position is asked of the broker every
  cycle. Mutation: see the story.

- **"A protocol is a contract."** Only if something checks it.
  `TradingAdapter.fetch_positions` promised `Position`, the Kite adapter
  returned dicts, and the design doc said `BrokerPosition` — three definitions,
  none agreeing. `subscribe` was declared a coroutine while every implementation
  is an async iterator. `@runtime_checkable` checks attribute *names*, never
  signatures. `broker/kite/trading.py` now has a type-checked `_conforms`.
- **"An order carrying our tag is ours."** A tag is readable by anyone with
  access to the account, so it can be copied. The first reconciler, meeting our
  FILLED entry and a foreign order with the same tag, raised no halt, never
  looked at the duplicate — terminal rows skip order reconciliation — and sent
  an exit for all 140 shares, 100 of them someone else's. Found by the STRIDE
  pass against the story's own attribution rule. REC-001.
- **"Net quantity tells you whether a position is explained."** Not across two
  separate reads. Net goes up on entries and down on exits, so a fill between
  the reads can move it either way; per-side cumulative quantities only grow.
- **E15-S12 fill booking** — the reconciliation cycle books a finished entry
  fill into the position manager from its registered `EntryPlan`, closes
  positions whose stop or emergency exit has filled, and FREEZES a partly
  filled entry that is still working before doing anything with it.
- **E15-S13 execution service** — `execution/service.py` consumes
  `stream:signals`, evaluates with the factory-built engine (it accepts none
  from a caller), and registers each entry's plan and pending slot BEFORE
  sending it. One asyncio lock serialises signals and reconciliation cycles;
  `start()` restores the book before the first cycle; signals are refused
  until a cycle has succeeded. The context is built by
  `execution/session_context.py`, where every unreadable input is `None`.

- **"Single-threaded asyncio is serialized."** Not across an `await`. A cycle
  that ran between the broker accepting a MARKET entry and the plan being
  registered would exit the fill. One lock, held by both, makes §9.1 true.
- **"A plan is released when its entry ends."** Only when the broker LISTS the
  entry as ended. One that never reached it was written `SUBMIT_FAILED` and
  its plan - now also a pending slot - was held for the rest of the day.
- **"The risk engine refuses a vetoed signal."** None of the fourteen checks
  reads `ai_verdict`. The service refuses a VETO before the engine is asked.
- **"Reconciling an empty book exits what it held."** Not when a stop is
  working - step 5 counts it as cover. The real cost is quieter: the position
  never enters the book, so no time exit walks it and no risk context counts
  it as held. Found when the AC3 control test asserted the louder failure.
- **E15-S06 square-off timer** — `execution/squareoff.py` sweeps the BOOK each
  second (and after every reconciliation cycle, as a backstop) and, at each
  position's stored deadline, cancels the stop, waits until the broker shows
  it terminal, then sends a protected MARKET exit and marks the position
  `ExitingPosition(reason=TIME)`. No Redis sorted set: that would be a second
  copy of the deadline, and a missed add is a position with no time exit.
- **E03-S01 bhavcopy** — `premarket/bhavcopy.py`: NSE's UDiFF capital-market
  file per session (`nsearchives.nseindia.com/content/cm/...`), parsed strictly
  (exact header, every row's own `TradDt`, at least 1,000 rows, 80% of EQ rows
  in the master; one bad row refuses the file) into `1d` bars at the 09:15 IST
  open, stored through `bulk_upsert`; the raw zip archived on disk once it has
  parsed. `scripts/backfill_bhavcopy.py` back-fills a range, at most one request
  a second, `--offline` from the archive only, and only as the services' login:
  it makes `require_least_privilege` first, as every service entrypoint does,
  because it writes what it reads from the internet. The calendar decides what
  is a session: a 404 on a session is MISSING, reported - never read as a holiday.

- **"A file the exchange publishes is a session's file."** Not on Muhurat:
  NSE publishes a bhavcopy for the Diwali special session (8 Nov 2026), and the
  calendar stands the system down that day - so the backfill skips it, or an
  hour-long session would sit in the daily ranges ATR is built from.
- **"A backfill can reach back as far as the exchange's archive."** Only as far
  as the holiday calendar covers: it refuses an uncovered year rather than guess
  its holidays, and a guessed holiday is a permanent gap. 2026 today.
- **"A command's test runs the command."** Not when it calls `main()` in the
  test process: `tests/conftest.py` sets the Windows event-loop policy for the
  whole session, so the bhavcopy command passed its test while, run as an
  operator runs it, it crashed at its first query - it never set the policy
  itself (SIT-011, found by a dry run of the SIT harness). Its test now runs it
  as a process of its own, and `tests/security/test_service_entrypoints.py`
  holds every database entrypoint to setting the policy before its loop. *A
  test process is not a neutral host: what its conftest configures, every
  in-process test inherits.*
- **"The sync reports what it wrote."** It logged `upserted=-1` for the real
  10,338-row dump, all of which landed: the driver's rowcount was unknown. And
  the upsert is ONE statement - 51,690 bound parameters today against
  PostgreSQL's 65,535, so the two columns E07-S07 plans to add would fail every
  morning's sync. Chunk it as `bulk_upsert` does (SIT-012, in E07-S07). Fixed
  by E07-S07: chunked at 65,535 // width rows, counted from `RETURNING`.

- **E04-S01 surveillance** — `premarket/surveillance.py`: trade date T's ASM
  and GSM flags from the last surveillance roster NSE wrote before T opened
  (E04-S02 - not the calendar's previous session; see below)
  (`REG1_IND<DDMMYY>.csv` under `nsearchives.nseindia.com/content/cm/`), which
  NSE writes the evening of each session with the measures in force from the
  next (checked against that week's circulars, 24 Nov 2026). Its
  `Last-Modified` must fall between that session's close and T's open; it is
  parsed strictly by column NAME (NSE repurposes its `Filler` columns),
  refused if any of its three lists names fewer than five (an empty deny list
  is a failed fetch), and written for every instrument it names and nothing
  else.
  `scripts/sync_surveillance.py --date T` (or `--start/--end`, `--offline`),
  as `algotrader_svc` only. **A flag in `instrument_daily_status` is NULL until
  its own source reports** (migration `9c2f4e6a1b70`), and
  `DailyStatusRepository.upsert` writes only the columns its rows carry. Every
  CSV in `src` is read through `common.text.csv_rows`.

- **"`false` is a safe default for a hazard flag."** It is the CLEAN answer.
  The six flags were `NOT NULL DEFAULT false` and the upsert rewrote every
  column, so the first hazard list to write a day's row - any of five -
  reported the other four as checked and clean, and each later list reset the
  earlier ones. Latent only because no list existed yet; found by reading the
  schema before writing the first (E04-S01). Unknown is NULL now - and every
  reader already refused NULL: `restrictions_from` had been written expecting
  exactly this column change.
- **"The list's date is in the list."** NSE's ASM API stamps every row with
  the date of the REQUEST (`asmTime 24-Nov-2026`, on a holiday), and its
  `gsmStage` is the roman numeral of a surveillance code, not a stage (`LXII`
  is code 62). The roster is dated by its name and by when NSE wrote it, and
  the circulars say what it means.
- **"`rowcount` counts the rows."** Twice now: the instrument sync logged -1
  (SIT-012), and the new daily-status upsert reported -1 rows for 3,582 written
  until its integration test ran. Count what `RETURNING` returns.
- **"A parser that refuses bad input refuses all bad input."** Three parsers
  caught only their own refusal type, and `csv.Error` is not a `ValueError`: an
  unterminated quote crashed the bhavcopy backfill, the universe load and the
  roster sync instead of refusing (QA-SEC-45). One helper now, held by a test.

- **E04-S02 T2T** — `is_t2t` comes from the same roster's `Series` column, which
  gives the series each security trades in from the next session. BE, BZ, ST and
  SZ are trade-for-trade; EQ and SM roll (NSE's legend of series). Any other
  series is `None`, which is unknown and refused. BE, BZ and ST must each name at
  least five securities. **T reads the LAST roster NSE wrote before T opened.**
  `_find` probes each closed day between `previous_trading_day(T)` and T, newest
  first, before falling back to the previous trading day. A 404 on a closed day
  counts as an absence only after that day has ended (IST). The absence is then
  recorded in the archive as `REG1_IND<DDMMYY>.absent`, and `--offline` needs a
  roster or an absence for every closed day.

- **"The calendar's previous session is the exchange's previous session."** NSE
  held a full live session on Sunday 1 Feb 2026 (Union Budget, NSE/CMTR/72349),
  which `nse_holidays.yaml` does not list. The roster NSE wrote after it put five
  stocks into short-term ASM from 2 Feb. E04-S01 read 30 Jan's roster for 2 Feb
  and wrote all five clean on their first day under the measure (QA-E04-07,
  CRITICAL, on QA). It was found by checking the roster's series against a year
  of bhavcopies: two series changes for 9 Nov were in the Muhurat roster, which
  nothing read. A calendar lists the sessions the system trades. Which roster
  governs a day is decided by the exchange's own files.
- **"A design decision recorded with its reasoning has been checked."** E04-S01's
  docstring said: *"Around Muhurat the calendar's previous session is the last
  regular one, and that is the roster read."* That decision was written down,
  reasoned and reviewed, and it was the defect. Being on record made it look
  settled. Probe the fact a decision rests on (here: is there a roster for the
  Muhurat day?), not just the code that carries it out.

- **E04-S03 F&O ban** — `premarket/fno_ban.py`: `is_fno_ban` for trade date T from
  NSE's `fo_secban_<DDMMYYYY>.csv` (`nsearchives.nseindia.com/archives/fo/sec_ban/`).
  The file is named for the trade date it GOVERNS, says so in its first line, and is
  written the evening of the session before, after the 2026 Budget and Muhurat
  sessions too. So T reads its own file and nothing is probed. A day with no ban is
  NSE's explicit `NIL`; no rows and no NIL is refused. The list is exhaustive, so
  EVERY active instrument is written: true for a banned security's Kite names (`S`,
  `S-BE`, `S-BZ`), false for the rest. A banned name the master does not know
  refuses the day. The body must match `Content-Length`. `Last-Modified` must fall
  after the calendar's previous session ENDED (its closing auction, dated) and before
  T opens. `scripts/sync_fno_ban.py --date T` (or `--start/--end`, `--offline`), as
  `algotrader_svc` only. Execution already refused `FNO_BAN` and still does.
  `v_eligible_today` only flags it.

- **"A missing row is an unknown row."** In the roster, yes: an instrument it does not
  name stays NULL and is refused. In a deny list a missing row is the CLEAN answer, so
  a download cut off at a line boundary is a valid, shorter list.
  `HTTPResponse.read(n)` returns a short body without raising. The ban fetch compares
  the body with `Content-Length` (E04-S03).
- **"`except URLError` catches a failed download."** It catches a failure to CONNECT.
  A timeout, a reset or a short chunk while READING the body arrives as a bare
  `OSError` or `http.client.HTTPException`. All three premarket fetchers let it escape
  as a crash (QA-E04-12). They catch both now, and
  `tests/security/test_fetch_failures.py` holds every fetcher to it.

- **E04-S05 CAS scope** — `premarket/cas.py`: `is_cas_stock` for trade date T from
  NSE's own flag, `ElgbltyClsgAuctnSsn` ("Eligibility for Closing Auction Session",
  0 or 1), in the capital-market security master `NSE_CM_security_<DDMMYYYY>.csv.gz`
  (`nsearchives.nseindia.com/content/cm/`; NSE/CMTR/73845). Scope follows
  derivatives on ANY exchange (NSE's CAS FAQ, Q8); the column says so per security
  and nothing is derived. A master is named for the session whose end of day wrote
  it and governs the next, Muhurat's too, so T reads E04-S02's way: the last master
  NSE wrote before T opened. Read BY NAME, the gzip trailer checked, at least 150
  flagged, `Last-Modified` after that session ended and before T opens. Each active
  instrument the master lists is written from its own row; one it does not list
  stays NULL - the earlier deadline, and refused at entry. Changes since the
  previous trade date are logged. `scripts/sync_cas.py --date T` (or
  `--start/--end`, `--offline`), as `algotrader_svc` only, from 3 Aug 2026.

- **"A field number is a field."** NSE's field 24 was RETDEBT-market eligibility
  until 3 Aug 2026 and the closing-auction flag after it (NSE/CMTR/73845). A reader
  by position would have read the old meaning as CAS for every earlier day, with
  no error. Read columns by NAME; a name that is missing is a refusal (E04-S05).
- **"A stock that left a list left it."** ICICIPRULI "left" the closing auction
  and ICICILIFE "entered" it between Aug and Nov 2026: one company, one ISIN
  (INE726G01019), renamed. From names alone a rename looks like a change of scope;
  the instrument under the old name has no row and stays unknown (E04-S05).
- **"`promote.py` strips what QA does not need."** Only when started from the
  repository's top. Git reads a pathspec relative to the current directory, so
  from `Code/` it stripped nothing and its own "absent" checks looked in `Code/`
  and passed. Every git command now runs at the repository root (QA-E04-17,
  1 Dec 2026, found by a dry run).

- **E04-S04 price bands** — `premarket/price_bands.py`: `has_circuit_band` and
  `circuit_band_pct` for trade date T from NSE's "Price Band complete list",
  `sec_list_<DDMMYYYY>.csv` (`nsearchives.nseindia.com/content/equities/`), named for
  the session whose evening wrote it and holding the next session's bands. T reads
  the last list NSE wrote before T opened (E04-S02's rule; NSE writes one after the
  Budget and Muhurat sessions). Read by column name; a band is a percentage or NSE's
  exact `No Band`; floors on rows, no-band and banded rows. Every active instrument
  the list names is written; one it does not name stays NULL. The day's limits are
  not written - E14-S14 takes them from the live quote. `scripts/sync_price_bands.py
  --date T` (or `--start/--end`, `--offline`), as `algotrader_svc` only.

- **"Every stock has a price band."** Stocks with derivatives have none, and
  since the autumn of 2026 neither have ETFs: NSE's list says "No Band" (565 of
  3,621 on 30 Nov). The schema could only have stored that as NULL - unknown, and
  refused - so the most liquid half of the universe would have failed the band
  filter. `has_circuit_band` (migration 5a7c3e9d2b14) says it.
- **"The limit is the close plus or minus the band."** For 300 of 2,926 banded
  securities on 30 Nov it was not: NSE's base is not always the close, and SME
  ranges round to 0.05. Read the exchange's number; do not recompute it.

- **E04-S06 corporate actions and earnings** — `premarket/corporate_events.py`
  and `scripts/sync_corporate_events.py` (`--date | --start/--end`,
  `--offline`; `algotrader_svc` only), from NSE's daily "Bhavcopy (PR)" zip
  (`nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR<DDMMYY>.zip`;
  `bc` = corporate actions, `bm` = board meetings), written the evening of
  every session NSE holds. Actions: from the EVE file (the last NSE wrote
  before T opened), each EQUITY-series action of an active instrument with
  ex-date <= T - split and consolidation as the face values new:old (exact),
  a bonus through `bonus_ratio`, dividends summed per day - upserted to
  `corporate_action` (`source` = `nse:PR<DDMMYY>`) with `recompute_all` over
  the touched symbols in ONE transaction. Rights, demergers, mergers, capital
  reductions, a preference-share bonus, no ex-date, an unreadable purpose, two
  ratios for one day or one wider than 1:1000 are named, never written.
  Earnings: `has_earnings_today` from results meetings in EVERY file of the 70
  days before T, closed days probed (a 404 is an absence only once the day is
  over, recorded `.absent`), on the meeting's session, the
  `earnings_sessions_after` sessions after it and the `_before` sessions
  before it; written for every active instrument from a complete window only
  - a missing file or an uncovered year leaves it NULL. Every file is judged
  for EACH trade date by when NSE wrote it (after its session ended, before T
  opened), fetched, archived or cached alike: the archive keeps the
  Last-Modified beside the zip (`.written`), and one with none is refused.

- **"An action is due when NSE announces it."** It is due when the market
  changes basis. Written a day early, a split rescales the history while the
  stock still trades on the old basis; and an older file can still list a
  superseded ex-date - AJMERA's split was listed ex 15 Jan 2026 until 15 Jan
  became a closure, then ex 14 Jan. T writes only ex <= T, and only from its
  eve file (E04-S06).
- **"A bonus is a bonus."** TVSHLTD's "SCH AGMT-BONUS NCRPS 1:1" is a bonus of
  non-convertible preference shares; read as an equity bonus it halves the
  history. A preference purpose is refused before any ratio is read (E04-S06).
- **"A closed day has no file."** NSE wrote a PR file on Budget Sunday (1 Feb
  2026) holding 170 board-meeting intimations that neither neighbouring
  file repeats - skip it and those stocks read as not reporting. The second
  closed-day file after E04-S02's roster: every reader of an exchange file
  probes the closed days.
- **"`match=` checks the refusal's reason."** Not when it is empty - pytest
  warns that `match=""` always passes, and that test's `\n` in an unquoted
  CSV cell split the row, so the field count refused it, not the symbol
  check it named. Run new tests with `-W error` (E04-S06).
- **"nseindia.com is NSE."** Its site answers 301 to `nseindia.in` (10 Dec
  2026); the archive host still serves the old name, and every fetcher pins
  it. E04-S13.
- **"An archive of accepted files can be trusted."** Only for the question
  each was accepted for. One PR file serves fifty trade dates, and NSE
  rewrote two of 2026's after the next session opened (1 Jun's at 15:48 IST
  on 2 Jun, 15 Jun's at 10:27 on 17 Jun). Online, the dates they postdate
  refused them; archived for the later dates that could read them, they
  would have been read by an offline re-run of those very dates, and a
  "re-run that changes nothing" changed them (SIT-015, found by the SIT
  fetching the year live - every earlier run had read a seeded archive).
- **"A report's list is its findings."** `QualityReport` keeps 50 findings
  of each kind and COUNTS them all. The E04-S06 SIT compared the list before
  the sync with the list after it and reported six "new" level shifts that
  had been there all along - cut from a list of 91. Compare counts, or ask
  for every finding (`keep`) and assert the list's length is the count.
- **"`csv` refuses an unterminated quote."** Only when it makes a field past
  128 KiB. A short one swallows the rest of the file into one field without
  an error; each parser's width check is what refuses it (E04-S06).
- **"A line coverage marks unrun did not run."** Coverage 7.15 does not
  record lines run after an exception reaches a coroutine from
  `asyncio.to_thread`; `sys.settrace` shows them run. Check with a trace
  before writing a test for a line a test already reaches (E04-S06).

- **E04-S12 market cap** — the same eve file's `mcap` member (every listed
  and permitted security's market capitalisation at the close, in rupees,
  closed by NSE's Listed, Permitted and Total lines) into
  `instrument_daily_status.market_cap_rs` (rupees; the config floor is in
  crores) for each active instrument it prices. NULL is unknown; a CHECK
  refuses zero or below; a row NSE prices at zero stays unknown. Read whole:
  exact header, every row dated the session, at least 1,000 rows, each
  category adding up to NSE's totals within a paisa a row - or the day's
  market cap is REFUSED and its actions and earnings are not. The filter is
  E07-S02's.

- **"Market cap is issue size times close."** Not NSE's: the two differ by
  more than ten paise on a third of 2026's rows and by 5% or more on 871.
  Store the exchange's number (E04-S12), as with the price bands.
- **"No rows means unknown."** An E04-S06 test asserted T had no status rows
  as its proof that every earnings flag was unknown. It held until a second
  writer (market cap, from the eve file alone) wrote T's rows. Assert the
  property - every flag NULL - not a proxy for it (E04-S12).
- **"A refusal helper's prefix is a label."** `_refuse` says "PR file
  refused", and a market-cap-only refusal inherited it, telling an operator
  the whole file was refused while its actions were being written. A part
  refused alone says which part (E04-S12, found writing the security test).
- **"The schema comparison covers the CHECKs."** By name only: Alembic's
  comparator never reads a CHECK's expression, so a model saying `> 0` beside
  a migration saying `>= 0` passed everything - for all 63 CHECKs, not just
  E04-S12's. `test_schema_matches_models.py` now adds each model CHECK to a
  scratch copy of its table and compares PostgreSQL's own definitions (found
  by a surviving mutation; no existing drift).

- **E03-S04 stored-bar check** — `premarket/bar_quality.py`: after every sync
  (`scripts/backfill_bhavcopy.py` runs it over the range it synced) and on
  demand (`scripts/validate_bars.py --date D | --start/--end`, `algotrader_svc`
  only), the stored `1d` bars of each session are checked against the calendar
  (every session has bars, each at its 09:15 open), against the archived
  bhavcopy they came from (what a re-sync would store now: MISMATCH, MISSING
  for an active instrument, EXTRA), for the database's CHECK guarantees, zero
  volume, and continuity of the ADJUSTED series: a close beyond the day's band
  and one tick of NSE's previous close (25% either way in log terms for no
  fixed band) is a level shift unless a recorded action explains it; a recorded
  split the stored factors do not carry is FACTOR_MISMATCH. ERROR findings exit
  1; level shifts and unverified sessions are warnings. Intraday bars are
  E03-S03's.

- **"NSE's previous close says what a corporate action did."** It is the RAW
  close on an ex-date (MCX's 1:5 split on 2 Jan 2026: 10,989.00 beside a 2,216
  close). It equals the stored close on every consecutive step of 2026 except
  the ones after a session the store does not hold (1 Feb, 8 Nov) - which is
  what it is good for: those steps span two sessions (E03-S04).
- **"A band is the most a close can move in a session."** Not below a tick: at
  Rs 0.45 one tick is more than a 2% band, and NSE always allows a tick - the
  tick THEN, NSE's price schedule, not the master's tick today. Nor on an
  ex-dividend day: BE stocks closed 5.1-7.2% down on a 5% band, NSE having
  lowered the base. And ETF bands flexed until NSE gave ETFs none (E03-S04).
- **"The bhavcopy lists every security."** It lists those that traded - not
  one zero-volume row in 762,370 in 2026. An absent row is a security that did
  not trade (or was suspended), never a zero bar.
- **"A dropped constraint can be put back."** Not on `ohlcv`: TimescaleDB drops
  a CHECK from a hypertable with compression enabled and refuses to add one.
  The check verifies the guarantees are in force, and its test drops one only
  inside a transaction it rolls back (E03-S04).

- **E07-S01 base universe** — `premarket/universe.py`. `universe.base` (now a
  Literal) is a Nifty 50/100/200/500 constituent file from niftyindices.com
  (or NSE's archive, which serves the same bytes, when it answers HTML - SIT-010),
  the F&O stock universe (unexpired NFO futures whose underlying is an NSE
  equity in the master - the indices drop out with no hand-kept list), or
  `custom_symbols` (custom only; a typo refuses). Resolved against
  `InstrumentRepository.active_symbols()`; what does not resolve is named,
  and a wrong-shaped file, an implausible count or a stale master refuses.

- **"An index file's symbol is Kite's symbol."** Not outside the EQ series:
  `HFCL` (BE, trade-to-trade) is `HFCL-BE` at Kite and `EMBASSY` (a REIT) is
  `EMBASSY-RR` (22 Nov 2026). And not every row is a stock: on a demerger NSE
  Indices adds a placeholder (`DUMMYHEG`, ISIN `DUM545A01024`) until the
  demerged company lists - which is why the Nifty 500 listed 501.
- **"The sync leaves the columns it does not send alone."** It writes `sector`
  and `name` from `EXCLUDED` while its rows carry neither, so every morning it
  nulls both. Latent - nothing else writes them yet - and the first sector
  producer would be erased daily (E07-S07). Fixed by E07-S07: the upsert
  writes exactly the columns its rows carry and refuses a sector.

- **E07-S07 sectors** — `premarket/sectors.py` and `scripts/sync_sectors.py`
  (`--file`, `--accept-reclassifications`; `algotrader_svc` only) write each
  Nifty 500 constituent's sector, whatever `universe.base` is, read by the base
  universe's own path (`universe.fetch_constituents`). The sector is NSE's
  SECTOR level (one of 22, `common/sectors.NSE_SECTORS`, the files' spelling);
  `InstrumentRepository.set_sectors` is its one writer and refuses any other
  name, a NULL or a blank; `upsert` writes only the columns its rows carry,
  refuses a sector, keeps a stored name the dump leaves blank, and is chunked
  and counted from `RETURNING`. A file naming another sector, spanning fewer
  than 15, or moving more than 25 classified names at once is refused and
  writes nothing. Kite's index rows (segment INDICES) are counted, not warned.

- **"A sector is a label."** It is the sector cap's unit: two spellings of one
  sector split the cap in two, and a cap that binds later looks like one that
  works. The tests wrote "IT" and "BANKS" - not NSE's names, so a strategy
  restricted to them would never apply. The vocabulary is pinned, and the
  names a file moves between real sectors are bounded (QA-SEC-46).
- **"The dump is a list of instruments."** Kite's NSE dump lists NSE's 140
  indices too, with tick 0 and lot 0. Each failed validation and was logged as
  a multi-line warning every morning - noise that would bury the warning that
  the dump's shape had moved (SIT-012).
- **"A deadlock in a test is the test's."** The E01 end-to-end test, run first
  after the migration, deadlocked once with a TimescaleDB background job on
  the chunk it was purging (2 Dec 2026; not reproduced). The production twin
  is real - the archive purge and the compression policy act on the same old
  chunks - and is E01-S11.

- **E03-S05 weekly bars** — `common/weekly.py` and
  `BarRepository.weekly_batch(symbols, weeks, calendar=..., through=...)`:
  the ISO week (Monday to Sunday, IST) of the ADJUSTED daily bars, stamped at
  09:15 IST of the week's first calendar session, sealed weeks only (not the
  week in progress, not the half week the store's history begins in), three
  queries for any number of symbols. A stock that did not trade in a week has
  no bar; a session the store holds no daily bar for at all raises
  `StoreGapError`. The store refuses `1w` on write and on `latest_n`,
  `warm_up_batch` and `range`. Monthly is not built: no `Timeframe`, no reader.

- **"A weekly bar can be stored like a daily one."** The store keeps raw
  prices and a factor per bar (BR-15), and a week with an ex-date in it has no
  raw OHLC - MCX's 1:5 split took effect on a Friday. Weekly bars are derived
  on read and never stored.
- **"An empty answer from the store is an answer."** Asking `warm_up_batch`
  for `1w` returned an empty list for every symbol - an indicator that never
  warms, and a symbol excluded for "insufficient history" with nothing to say
  the history was never there. A read that can only answer nothing is refused
  (E03-S05).
- **"The local gate runs what CI runs."** It runs what the local venv HAS. A
  unit test imported pandas - the research extra's, installed here once - and
  CI, which installs `.[dev]`, failed at collection (Run 222), after a fully
  green local gate. The same trap as 18 Nov's pyasn1, in the adding direction.
  `test_dependency_hygiene.py::TestTheTestsNeedOnlyTheDevExtra` now refuses a
  research import anywhere under `tests/`; a research-library oracle belongs in
  a SIT harness.
- **"I know the reference's constants."** ADX's zero band was written as
  TA-Lib's `TA_IS_ZERO` = 1e-8, from memory; TA-Lib C 0.7.1 uses 1e-14
  (measured: PLUS_DI drops to 0 at a smoothed true range of 9.95e-15, not at
  1.07e-14). The random-walk, trend, flat and property tests all agreed with
  TA-Lib either way - only a market flat for ~475 bars reaches the difference,
  and that test was written because the mutation of the constant had nothing
  to kill it (E06-S02). Measure a reference's constant against the installed
  library; then make a test reach the region where it matters.

- **E06-S07 relative strength** — `premarket/index_closes.py` and
  `scripts/sync_index_closes.py` (`--date | --start/--end`, `--offline`;
  `algotrader_svc` only) store NSE's index values per session from its
  all-indices file (`content/indices/ind_close_all_<DDMMYYYY>.csv`) in
  `index_close`, read like the bhavcopy: exact header, every row dated the
  session, at least 100 indices including the Nifty 50, Nifty 500 and India
  VIX, archived once parsed, a 404 MISSING. `premarket/relative_strength.py`:
  over 20 sessions, a stock's adjusted ratio against its sector's NSE index
  (`common/sectors.SECTOR_INDEX`), and that index against the Nifty 50, each
  a 0-1 rank, the score their mean; what cannot be measured is `None` with its
  reason. `RelativeStrengthReader` raises `StoreGapError` for a window end the
  store holds nothing for. `tests/security/test_fetch_failures.py` now finds
  every premarket `fetch_*` itself, so a new fetcher cannot be left out.

- **"An unused method is dead code."** `IndexCloseRepository.sessions_held`
  had no caller, and asking what it was for found the gap it should guard:
  read per stock, a session the store never loaded makes every stock "did not
  trade" and every index "has no close" - a store's gap passed off as the
  market's. The reader now refuses it (E06-S07). Before deleting an unused
  check, ask what it was written to catch.
- **"An index value is positive."** Not the Nifty50 Dividend Points: it
  accumulates the Nifty 50's dividends over the financial year and restarts
  from 0.0 on 1 April, so NSE's file for every session from 1 to 23 Apr 2026
  carried a zero close - and `close > 0`, in the parser and in the table,
  refused all fifteen sessions whole (SIT-013). Every unit and integration
  test passed: the fixtures were Jan, Nov and Dec. The SIT dry run found it by
  loading the whole year. A zero now stands only for a close-only index, never
  a required one, at most three a file. The same load corrected a date: six
  sector indices began on 15 Jun 2026, not in November - the research had
  compared 13 Nov's file with the Muhurat session's, which lists fewer
  indices. *A fixture from three days is three days; load the year before
  believing the rule.*
- **E07-S03 the Tradeability Score** — `premarket/scoring.py`:
  `TradeabilityReader(factory, calendar, weights).read(symbols, through=)`
  scores six components 0-1 (trend alignment on W/D/H by EMA20 vs EMA50,
  relative strength by direction, volatility as a band, volume expansion on a
  log scale, nearest decision level in ATRs, catalyst) weighted by
  `universe.scoring_weights` into 0-100, with `breakdown()` for
  `plan_candidate.score_breakdown`. An input NO candidate has (the catalyst
  until E08; a timeframe fewer than 90% of the candidates can read) is dropped
  and the weights
  renormalised; one a candidate lacks scores 0 and is named in `missing`.
  `BarRepository.warm_up_batch(..., before=)` bounds a read by time.

- **E07-S04 the shortlist** — `premarket/shortlist.py`:
  `shortlist(scores, survivors=, size=)` ranks every survivor with a score and
  a direction by score, then fewer `missing`, then symbol (a total order:
  never the input's), takes the first `size` (the rest in `below_cut`), names the
  unrankable ones (no score, no direction) in `excluded` and records a cut through equal scores in `tied_at_cut`. A score for a
  symbol that is not a survivor is refused. `universe.shortlist_size` stays
  RESERVED in `tests/unit/test_config_honesty.py` until E11's stage passes it.

- **E07-S05 the explanation** — `TradeabilityScore.points()`: each counted
  component's reading x weight x 100, apportioned by the largest remainder
  (`scoring.apportion`) so the parts add up to the score EXACTLY.
  `scoring.Breakdown` is `plan_candidate.score_breakdown` both ways -
  `breakdown()` writes `Breakdown.of(score).to_json()`, `Breakdown.parse(row)`
  reads it back and raises `BreakdownError` unless it is consistent; holding
  one proves it. `premarket/explain.py`: `explain(symbol, breakdown)` (at most
  seven safe lines), `standings`, `compare(before, after, excluded=)` (per
  stock: score change = the parts' changes; rank change = overtaken_by +
  new_above - passed - gone_above; a change in the score's make-up reported
  once), `describe`. Ranks 1..n per day, one composition per day, at most
  `MAX_STANDINGS` (2,500) - else `ExplainError`. Nothing calls it yet (E17-S06,
  E19-S02); E11-S08 stores the rows.

- **E11-S01 the pre-market pipeline's frame** — `premarket/pipeline.py`:
  `PremarketPipeline(stages, store=PremarketRunRepository(engine), calendar=,
  alerts=).run(trade_date, fingerprint=)`. Each `StageSpec` has a naive IST
  deadline (absolute, never per attempt; none after the 09:12 hard stop) and
  `required`; each output is checkpointed in `premarket_checkpoint` the moment
  it completes and reused on a restart only while the digest of its inputs
  (fingerprint + every earlier stored output) matches. Overrun = cancelled
  (abandoned after `CANCEL_GRACE_SECONDS`, its late result never used); a
  required stage that does not complete stops the day; the day ends COMPLETE
  or DEGRADED (`premarket_run`), `effective_status` reading a RUNNING day past
  its hard stop as DEGRADED. One run per day: a session advisory lock
  (`common/db/premarket_runs.py`). Stages see earlier outputs in their STORED
  form (`common/jsonb.as_jsonb_returns`, now shared with the audit chain). No
  stage is plugged in: E11-S02..S09.

- **E07-S02 the hard filters** — `premarket/hard_filters.py`:
  `HardFilterReader(factory, calendar, filters).read(symbols, trade_date=T)`
  evaluates every enabled filter of `universe.hard_filters` (`FILTERS`,
  checked against `HardFilters`'s fields at import) for every stock and
  records EVERY failure with its reason, in `FILTERS` order - never the first
  only. Unknown excludes: no status row for T, a NULL flag, a stored number
  that is not finite, no bar on the last session, fewer than 20 sessions.
  Price, volume and range from the ADJUSTED daily bars of the 20 sessions
  before T (`warm_up_batch(..., before=T 00:00 IST)`); market cap is rupees
  against `min_market_cap_cr` x 10^7; "No Band" passes; a flag fails on
  anything but False - `restrictions_from`'s rule, held to the same answers by
  `tests/security/test_universe_filters.py`. The spread is PENDING until
  `apply_spreads` at the pre-open (E11-S07). A session the store lacks raises
  `StoreGapError`; fewer survivors than `MIN_SURVIVOR_SHARE` of the base is an
  ALERT, the verdicts still stored. `universe_filter`
  (`UniverseFilterRepository.replace_day/for_day/why`) holds each verdict;
  `scripts/filter_universe.py --date T [--file] [--why SYMBOL]`,
  `algotrader_svc` only. A new `instrument_daily_status` column fails
  `STATUS_READ`/`STATUS_NOT_READ`'s test until a filter reads it or it is
  named as not one (E04-S10's ESM flags). The 06:30 stage is E11-S03.

- **"A NaN is not a number, so the schema refuses it."** PostgreSQL's
  `numeric` holds NaN, and there NaN sorts above every number, so
  `market_cap_rs > 0` admits it - and Python's Decimal raises on `<` and `>=`,
  so one NaN in one stock's row crashed the whole day's filters. A numeric
  with a precision refuses Infinity (measured, not assumed: half of the first
  probe's premise was wrong), but an in-memory infinite market cap passed its
  floor. Every producer admits only digits; the reader reads a non-finite
  number as unknown, for that stock alone (QA-SEC-62).
- **"A report of nothing is an answer."** A base universe of which the master
  held no symbol would have stored zero verdicts - REPLACING the day's - and
  printed "0 of 0 survive", exit 0. Refused, and a `FilterReport` cannot be
  built empty (QA-SEC-64): E03-S05's lesson, at the writing end this time.
- **"A floor is a floor."** `min_market_cap_cr: -1` validated, and so did
  every other negative floor: a filter configured and binding on nothing,
  `ScoringWeights`' shape again (QA-SEC-63). Each is `ge=0` now.
- **"A test that X is ignored proves X is ignored."** Only if X would matter
  if read. The window test's bar from outside the window had no volume and
  the window's own range, so summing it in moved no average past a floor, and
  a mutation that read it survived; so did one dividing the spread by the ask,
  because every test quote was too tight for the two to disagree. Make the
  ignored input hostile, and put a case on the boundary where the wrong
  formula gives the other answer (E07-S02, 72/74 then 74/74).

- **E11-S02 the 05:30 data sync** - `premarket/data_sync.py`:
  `build_data_sync(factory, calendar, archive_root=, earnings=, master=)` ->
  `DataSyncStage`, `data_sync_spec(stage)` the required `data_sync` stage
  (finished by 06:30). For T: the instrument master (only with a broker
  session - `master=None` is recorded NOT_RUN), the previous session's
  bhavcopy, T's corporate events, the stored-bar check of that session, its
  index values, T's roster, F&O ban, price bands and CAS - each its command's
  library path over the same archives (`ARCHIVES`). Every source runs; then
  any that did not store fails the stage with EACH named, and the day stops
  at 05:30. The output names level-shifted stocks (for E11-S03) and held
  positions the roster flags. Nothing starts the pipeline yet (E23-S09).

- **E11-S03 the 06:30 universe** - `premarket/universe_stage.py`:
  `build_universe_stage(factory, calendar, config.universe, runs=, alerts=,
  nfo_rows=)` -> `UniverseStage`, `universe_spec(stage)` the required
  `universe` stage (finished by 07:30). After the data sync: the base universe
  against the master, compared with the last universe built for the same base
  (`PremarketRunRepository.latest_output`) - a churn no index makes stops the
  day before a verdict is written - then the Nifty 500 sectors (one download
  when that is the base), the hard filters, each verdict stored. Too few
  survivors, refused sectors and a shifted survivor send one ATTENTION alert
  each and the day goes on. A level-shifted stock is carried, not excluded:
  that filter is E07-S08, and the scoring stage (E11-S09) waits for it.

- **"The timeline is an order the work can run in."** MASTER_REFERENCE 7.1
  put the instrument master at 05:30 and the broker login at 07:00 - and the
  master comes from the broker. A step a timeline lists before the thing it
  needs is a step that cannot run there: the stage takes the master sync only
  when it is handed a broker session, and says NOT_RUN when it is not
  (E11-S02). The same document set listed the hazard lists as a 06:00 stage
  of their own while every producer's handoff put them at 05:30.
- **"A double for a source is only a double for that source."** To let the
  stage complete over the real syncs, the integration test doubled the three
  sources the fixtures had no file for - the bhavcopy, the check and the
  index values - and with them the one seam that matters most: the check
  comparing the bars the morning just stored with the file they came from.
  The check reading the index archive survived, and so did a held reader
  that read nothing, because no test held a position. A real session's file
  and real positions now meet the stage (E11-S02, 37/41 then 41/41).
- **"A bounded line names everything it lists."** It names what fits. The
  stage's failure listed each source with its detail, in one line bounded at
  512 characters - and a database outage fails every source with SQLAlchemy's
  141-character connection error, so the line named three of eight
  (measured). Every unit test used short details. Found writing the SIT's outage case: the names go first
  now, the details after (E11-S02). The fourth shape of QA-SEC-29: bound the
  text, then check what the bound cuts.
- **"Exclude it, or carry it with a reason."** The data sync's handoff offered
  both, and both assumed the stage could exclude. The verdict table holds only
  the ten filters' names, so an exclusion made by the stage would be a second
  record that `--why` never reads; and the bar check judges one session a
  morning, so a shift is named the morning after it happens and never again,
  while it sits in every 20- and 50-session window the score reads. A one-day
  exclusion would have looked like a control and covered one day of fifty. It
  is a filter of its own (E07-S08), and the first stage to read the survivors
  depends on it (E11-S03). Ask how long a reason lasts before choosing how long
  its answer does.
- **"The frame redacts what a stage reports."** It redacts what a stage
  RAISES. A refusal the stage catches and records itself - the sector file's,
  which quotes the first bytes the server sent - went to the checkpoint and the
  alert as the server wrote it, a credential-shaped prefix included
  (QA-SEC-68, found by probing). A caught exception that becomes a detail is
  redacted where it is caught.

- **"A weight that sums to one is a weight."** `ScoringWeights` checked only
  the sum, so 1.10 and -0.10 passed: a component's reward turned into a
  penalty by configuration, with nothing read the weights to notice (E07-S03).
  Each is 0 to 1 now. A sum is one constraint; each term needs its own.
- **"The levels code feeds the score."** `LevelSet.proximity_pct`'s docstring
  said so - and that a level is BAD (room to run), where the spec rewards a
  stock AT one. It never fed anything, and measured from the prior close it
  reads 0 for every stock, because it counts the prior close as a level. The
  score measures from the close to the other levels, in ATRs. A docstring
  about a consumer that does not exist yet is a guess, not a contract.
- **"A stock with stale bars is a gap in the store."** The first coverage rule
  counted a suspended stock against a timeframe, so one stale candidate in
  two dropped the daily trend for the fresh one too. Coverage is over the
  candidates with a bar for the session; staleness is the stock's own state
  (found by the stale-bar test, E07-S03).
- **"A reason is diagnostics."** `Strength.reason` interpolates a symbol and
  will reach a log and the decision log - the fifth constructor of such a
  string (QA-SEC-47). It is built through `one_safe_line` like the others;
  the STRIDE pass found it, not a test.
- **"Rounded parts add up to the rounded whole."** They do not: the worked
  example's five parts, each rounded to two places, make 87.23 against a
  score of 87.22. The parts are apportioned by the largest remainder now, so
  they sum exactly - and then a part rounded DOWN to 16.66 must not be shown
  as "1.0000 x 16.67%", a multiplication that is false; weights are shown as
  stored (16.6667%). Found writing the expected lines, before any test ran
  (E07-S05).
- **"A JSON column hands back what it was given."** Not the key order: JSONB
  orders an object's keys by length, then bytes, so a stored breakdown lists
  `catalyst_news` first. Anything that renders a stored mapping renders it in
  its enum's order; the integration test asserts the reordering is real
  (E07-S05).
- **"`None` in a JSONB column is NULL."** SQLAlchemy's JSONB writes it as the
  JSON value `null`, which IS NOT NULL: a pipeline checkpoint with no output
  broke its own table's "output exactly when COMPLETED" constraint, an `IS
  NULL` query would miss the row, and a NOT NULL JSONB column accepted `None`
  silently. Every JSONB column is `models.JsonValue` (`none_as_null=True`) now,
  held by `tests/unit/test_models_json_nulls.py`. The unit tests' stand-in store
  mapped None to None and could not see it; the integration test did (E11-S01).
- **"An upsert checks the row it ends up with."** PostgreSQL checks an
  `INSERT ... ON CONFLICT`'s PROPOSED row against the CHECK constraints before
  it looks for the conflict: finishing a stage by upsert proposed a row with no
  start, and `ran_was_started` refused it although the real row had one.
  Finish a row that must exist by `UPDATE ... RETURNING`, and count what
  RETURNING returns (E11-S01).
- **"A rule held in Python holds."** Only for Python. The registry wrote DRAFT
  and nothing moved a state, yet six test files jumped strategies DRAFT to
  PAPER with one UPDATE - and so could anything else holding the app's
  credentials. The transitions are a trigger now, for every writer, and the
  pair test compares the database's 100 answers with `TRANSITIONS` (E12-S02).
- **"Two triggers on one row are one check."** They fire in NAME order: the
  approval trigger refuses an illegal move INTO a live state before the
  transition trigger sees it, so a test asserting "refused as a transition"
  saw the approval's message. Isolate the check under test (the pair probe
  disables the other inside a rolled-back transaction) - and assert the
  refusal's reason, not just that it refused (E12-S02).
- **"A new method on the repository is a small change."** It moved a design
  boundary: E12-S01's store offers insert and read only, and a security test
  holds it to that. The lifecycle got its own repository instead of three
  more methods there (E12-S02).

- **E15-S15 end of day** — `execution/end_of_day.py` and `execution/day_stats.py`.
  After `books_close(day)` (the close, or the CAS auction's end - 15:40 from
  7 Dec 2026) the service runs one final cycle under its lock, reads again
  ORDERBOOK FIRST, and judges: anything left in the book, an open positions
  row, MIS quantity at the broker, a working MIS order, an unsettled record,
  or a read that failed is NOT FLAT and arms `BOOK_NOT_FLAT` (no TTL: the next
  session refuses until cleared). `run()` schedules it once per trading day.
  The statistics are built on `day_ledger.round_trips` and their totals ARE
  the loss limit's `DayLedger`; WIN/LOSS/SCRATCH is the sign of the net, R is
  net over the closed row's `|entry - stop| x qty`.

- **"The read order that makes a check race-free makes every check on those
  reads race-free."** Reconciliation reads positions first so an exit filling
  between the reads cannot fake an unknown position. The end-of-day verdict
  asks the opposite question - is anything LEFT - and positions-first makes
  it racy the other way: a stop working at the first read fills before the
  second, and both reads look finished. The race depends on the question, not
  on the reads (E15-S15).
- **"Paper charges are the day ledger's charges."** Same rates, two copies:
  `execution/charges.py` rounds each order UP (the loss limit errs early),
  `broker/paper.py` to the nearest paisa. A paper day's report is never above
  the account and at most a paisa an order below it (E15-S16 raised).

- **E15-S14 live risk inputs** — `execution/live_inputs.py`. ATR is the
  `atr_14` the strategy side publishes to `state:indicator` (an
  `IndicatorSnapshot` with `as_of` and `ready`, written by
  `indicators/publish.py`), on the signal's own strategy's timeframe, refused
  if more than one bar + 30 s old. Margin is Kite `/margins/orders` for one
  share (`KiteTradingAdapter.margin_required`), on the DATA bucket, 5 s bound.
  Correlations come from daily closes aligned on common dates. Compose them
  with `LiveSessionFacts`; health stays `NoProducerYet` until E20-S05.

- **"The live ATR can be computed from the bars in Postgres."** Live bars
  reach Postgres only after the session (§4.1: L1 streams, flushed to L2), so
  that ATR is a day old all session and every signal is refused. The hot
  indicator state is the only place a live ATR exists.
- **"A margin lookup belongs on the order-rate limiter"** - the story's own
  task said so. It is a read; on the order bucket, a burst of lookups could
  refuse an exit order. Corrected to the data bucket, with a test on tokens.
- **"`correlations_against` pairs the same days."** It pairs by POSITION. A
  name suspended for three sessions paired every older return with the wrong
  day's and read a 0.98 pair as below 0.7. The producer aligns on dates first.
- **E20-S05 health** — `common/health.py`. Each service beats
  `control:health:{service}` every 10 s (TTL 30 s) via `HeartbeatWriter`;
  `HeartbeatHealth` is the `health` producer for `LiveSessionFacts`. Its
  roster is `TRADING_SERVICES` in code - additions only - and
  `test_health.py` holds it to docker-compose, so a new service cannot be left
  ungated. `ExecutionService.beat()` reports its own state, DEGRADED while the
  square-off timer is silent.

- **"A heartbeat's detail is just diagnostics."** It is the health gate's
  rejection detail, and so a `decision_log` row - the sink the logging filter
  never sees (REC-003). A service could put a DSN there. `common.logging.redact`
  now exists for non-log sinks; the detail is redacted on write AND on read,
  and redacted BEFORE it is cut (a URI cut before its '@' no longer matches).
- **"The Twisted ignores wait for a fix."** The fix shipped as stable 26.10.0
  on 30 Oct; nothing re-checked until the next audit went red on new
  advisories. The version-moved test was the right trigger; it just needs the
  version to move. `ACCEPTED_ADVISORIES` is empty.
- **E15-S10 paper mode** — `broker/paper.py`. `PaperKite` is a simulated
  Kite SDK CLIENT, wrapped by the real `KiteTradingAdapter`; build it with
  `trading_client(config.system.mode, live=..., paper=...)`, the one place
  the modes differ (only LIVE ever gets the Kite client).
  `tests/security/test_paper_isolation.py` fails on any other `SystemMode`
  branch. Quotes come through `ingest.quotes.quote_reader` (a SYNC Redis
  read - the client runs in the adapter's worker threads). The choice is
  CHECKED (audit NR-002): `ExecutionService` refuses collaborators whose
  `broker.adapter.venue_of` is not `paper.venue_for(mode)`; an undeclared
  object is LIVE, a `KiteConnect` always is. Test doubles declare theirs
  with `tests.doubles.on_venue`.

- **"Paper needs a broker sandbox."** Kite now has one, and it cannot run
  this system: its docs say LIMIT only, no MARKET, no `order_margins`. A
  simulated client behind the real adapter is the only paper path that runs
  the code that trades.
- **"Matching on every read is how a broker fills."** One reconciliation
  cycle reads the broker several times; matching on each read filled the
  same visible depth three times at one instant. Each quote's depth is taken
  once (QA-E15-42) - found by the integration test, not the component tests,
  which read once per quote.
- **E12-S01 the strategy registry** — `strategy/registry.py` over
  `StrategyRepository`. `register()` writes a document once, in DRAFT;
  `load()` re-derives every row and returns `records`, `runnable` (SHADOW,
  PAPER, ACTIVE, DEGRADED, each with its `StrategyEvaluator`, in registration
  order) and `rejected` (name -> reason). `register_directory()` seeds
  `config/strategies` and never changes a state. The document is immutable in
  the database: the app role may UPDATE only `models.LIFECYCLE_COLUMNS` and
  cannot DELETE (migration `a986f25d3838`). A change is a new id with
  `version = parent.version + 1` and `parent_id`.

- **E12-S02 the lifecycle** — `strategy/lifecycle.py`:
  `LifecycleMachine(StrategyLifecycleRepository(session), promotion).move(id,
  to, decision=Decision(actor, reason))` checks the transition
  (`TRANSITIONS`, STRATEGY_ENGINE 4) and its gate (validation run; shadow
  evidence - absent until E12-S09, so refused; the paper record (E12-S10);
  the approver's approval; the degradation verdict or a person), then moves with a
  CONDITIONAL update (stale -> `StaleStateError`). The database holds the same
  23 transitions for every writer (migration `f3b7c2d9e8a1`): born DRAFT, a
  reason required in `state_reason`, each change recorded in the append-only
  `strategy_state_change`. Tests reach a state through `tests.approvals.walk`.

- **E12-S10 the degradation monitor** — `strategy/degradation.py` (pure: the
  verdict), `strategy/monitor.py` (`DegradationMonitor(database_units(factory),
  promotion=, degradation=, alerts=).run(as_of)`, once an evening after end of
  day - nothing schedules it yet, E23-S09) and `execution/strategy_record.py`
  (a strategy's closed trades from the order book, net R as `day_stats` prices
  them; one it cannot price makes the record unknown). ACTIVE on its last 30
  live trades: a losing streak (`common/trades.losing_streak`, the loss
  latch's own count), the spell's deepest fall beyond the validated one, or
  Sharpe / win rate under their share once the window is full -> DEGRADED;
  DEGRADED on the trades since its demotion: a trigger after 15 -> RETIRED, 30
  clean -> ACTIVE. No baseline or an unpriceable trade: ACTIVE is degraded,
  DEGRADED moved neither way, both alerted. Every move through
  `LifecycleMachine` as `monitor`, whose gate re-reads the record
  (`MeasuredEvidence`, which also gives the paper gate its record). The
  baseline is the latest `strategy_validation` run: append-only for the app,
  and recorded only while the strategy is VALIDATING (migration
  `d4e8b1a6c2f9`).

- **"Append-only protects a record."** It protects the rows that exist. The
  monitor judges against the LATEST validation run, so INSERTing a newer,
  weaker one (Sharpe 0.0001, drawdown 1000R) lowered a live strategy's
  baseline exactly as the UPDATE that append-only had just revoked - found by
  asking the STRIDE question again after the fix, not by a test. A run is now
  recorded only while its strategy is VALIDATING, for every writer. *When a
  reader takes "the latest", an insert is a write to what it reads*
  (QA-SEC-51).
- **"A drawdown is a drawdown."** The live figure was the fall from the best
  point to the last trade; the validated one is the deepest fall of the run.
  Unlike numbers, and a verdict that depended on WHEN the monitor looked: 10R
  down, back to 7R by the evening, never fired on an 8R baseline. Found
  choosing mutations, when "the drawdown is the fall to the last trade" turned
  out to be the code, not a mutation of it (QA-E12-16). Compare a live
  statistic with its baseline only after checking they are the same statistic.
- **"The harness's clock is the system's clock."** The SIT dated its trades
  hours ahead, while the database stamps a state change with its own `now()`;
  the stops that caused a demotion then counted as trades SINCE it, and a
  probation was judged early (QA-E12-17). Where two clocks meet - a trade's
  `opened_at` and a change's `changed_at` - a test must take each from the
  clock that writes it in production.

- **E23-S08 the first process** — `execution/composition.py`
  (`build_execution(config, factory=, redis=, quotes=, calendar=, secrets=,
  data_dir=)` -> `ExecutionProcess`) and `execution/__main__.py`: the
  execution service over validated configuration, the services' login
  (`DATABASE_URL`), `trading_client` choosing the broker. Every repository
  call is its own committed transaction (`CommittedOrders`,
  `CommittedPositions`, `CommittedReads` over `unit_of_work`/`read_only`),
  so an order is on record before the broker is asked to place it; the
  instrument cache is shared across those sessions
  (`InstrumentRepository.with_session`). PAPER keeps its account in
  `data/paper/account.json`, written atomically on every change and read
  back only for the same IST trade date; an unreadable file refuses the
  start. LIVE refuses, naming every missing dependency - the `KITE_*`
  credentials and the session hand-over (E02-S01). `common/entrypoint.py`:
  every other service's `__main__` exits `EXIT_NOT_BUILT` (69) with one
  redacted line naming its story; a refusal exits 78, a wiring fault 70.

- **"The service's tests compose it the way production will."** The E15 SIT
  built the execution service over ONE session that never committed - and
  repositories never commit. In production that makes the gateway's
  record-before-send an uncommitted row at the moment of sending, so a crash
  after the broker accepts an order leaves no record that it was sent, which
  is the duplicate E15-S02 exists to prevent. The composition commits per
  call; the AC2 test reads the orders from ANOTHER session, which is how a
  restarted process would see them (E23-S08).
- **"A paper book survives a restart."** It is the simulated broker's
  memory. Without the account file, a restart restored an OPEN position from
  the database, the fresh paper broker held nothing, and reconciliation
  halted the day as POSITION_NOT_HELD - correctly. The control test deletes
  the file and asserts that halt (E23-S08).
- **"`cap_drop: ALL` is free hardening."** It stopped the stack from ever
  starting. The anchor every service merges dropped every capability from
  the upstream Redis and PostgreSQL images too, whose entrypoints start as
  root and switch to their own user: both restarted forever, from the first
  commit (4 Aug 2026) until E23-S08 ran `docker compose up` for the first
  time - while DEPLOYMENT.md said `make up` gave you both. Every
  container-backed test passed throughout: testcontainers runs the same
  images and drops nothing. The three capabilities they need back were
  measured on a first start AND a restart - without DAC_OVERRIDE each starts
  once and fails on its own data directory the next time.
  `tests/integration/test_compose_stack.py` now starts and restarts both
  through the file itself. *A test of the image is not a test of how the
  file runs it.*
- **"`127.0.0.1:3000:3000` puts the dashboard on the host's loopback."** Not
  from an `internal: true` network: Docker publishes no port from one, and
  Grafana, running, refused the host's connection - as Prometheus's 9090 and
  the API's 8080 would. The isolation and the dashboard's access path
  contradict each other; reaching it needs a non-internal network, which also
  gives the container the internet. Open for Grafana and Prometheus, E23-S03
  (QA-E23-06); the dashboard has a network of its own (E17-S01).
- **"A refusal will be retried until it works."** Under `unless-stopped` the
  eight services that are not built restarted every few seconds, and between
  restarts `docker compose ps` showed exit 0. A refusal is permanent until the
  service is built: they are `restart: "no"`, and `test_service_commands.py`
  makes a story that builds one give its restarts back.

- **"BR-5 keeps unapproved strategies off live capital."** It kept them out
  of ACTIVE. DEGRADED places live orders too, and `UPDATE strategy SET state
  = 'DEGRADED'` on a draft passed the CHECK until E12-S01.
- **"A default is declared once."** It was declared in the `ParamSpec` and
  restated in each evaluator and in the capability check, and they
  disagreed: `timeframe_agreement_at_least` without `of` compiled, passed the
  capability check, and raised on every bar. `PrimitiveSpec.resolved_params`
  is now the only place a default is applied, and the runtime, the
  capability check and the content hash all read through it.
- **"The content hash deduplicates identical strategies."** It hashed the
  document as written, so `r: 2` and `r: 2.0`, a stated default and an
  omitted one, and reordered conditions were all "distinct" - and a rejected
  strategy could return under a new name with one respelling. It is now a
  hash of behaviour; changing it needs a data migration, because the load
  refuses a row whose recomputed hash differs from `dsl_hash`.
- **"The shipped strategy runs."** `orb_classic` compiled and asked for
  1h/1d/1w trend agreement; the indicator engine carries 5m/15m/1h, so it
  could never be evaluated, and `doctor` said OK because it only compiled it.
  It now asks for 15m/1h (audit TRD-014, 16 Nov 2026); `doctor`,
  `validate_strategies.py` and `tests/unit/test_shipped_strategies.py` build the
  evaluator, so an unrunnable file fails there. Its news guard sat under
  `none_of` - it could enter ONLY on news days (TRD-010); an absence primitive
  under `none_of` is now refused at compile.
- **E13-S01 the strategy loop** — `signals/loop.py` (`SignalLoop.on_bar`,
  `replay`) and `signals/source.py` (`RedisBarSource`, `deliver`, `run`,
  `replay_today`). Only today's LOCKED plan (`PlanRepository`); each sealed
  bar folded once - a redelivery is skipped, a skipped interval marks the
  symbol stale; state published BEFORE evaluation; strategies on the bar's
  timeframe only; routes by `ROUTE_BY_STATE` (SHADOW to `ShadowRecorder` ->
  `shadow_signal`, nowhere else). The producer half is
  `ingest.bars.publish_sealed_bars` (longest timeframe first); the consumer
  reads every bar stream in ONE `XREADGROUP` (`stream.consume_many`). There
  is no `ti-engine`: the indicator engine runs here, and the service is gone
  from compose and `TRADING_SERVICES`.

- **"Folding a bar is idempotent."** `IndicatorSet.update` folds whatever it
  is given; a redelivered bar moves every EMA and the ATR by one bar. The
  loop refuses a bar not newer than the last one folded.
- **"The bar builder fills quiet intervals."** It has `carry_forward`, and
  nothing calls it: a tick after a silent interval seals the old bar and
  starts a new one with nothing between. The loop reads the missing bar as a
  gap (correctly - the series is irregular either way). DECIDED 16 Nov 2026
  (audit TRD-024): the live path never calls it, because a tickless interval
  cannot be told from a feed that stopped sending the symbol; it serves a
  backfill that KNOWS nothing traded. Every seal path now records its close.
- **"A break of a level is a price beyond it."** `price_breaks_level` was a
  state, True on every bar beyond the level, so a strategy could enter an
  hour after the break; and `day_high` included the bar being judged, so a
  break of it could never be True. It is a CROSSING now (`previous_bar_close`
  in the context) against the day's extremes BEFORE the bar (TRD-017/025).
- **"VWAP resets at the session."** Its docstring said so and nothing called
  `reset()`: every set warmed from history published a multi-day average
  (TRD-003). It anchors itself to the IST date of the bars it folds now.
- **"A tick is a tick."** Pre-open, closing-auction and post-close ticks were
  folded into bars (the opening range among them), bar volume lost every
  first tick's shares, a volume above 2^31 went negative, and one divisor
  priced a whole frame (TRD-011/013/020/023, ENG-052). Only continuous trading
  makes bars now, volume is a difference of running totals, quantities are
  unsigned and the divisor comes from each packet's segment.
- **"Every position has a 2R target."** Every position had a `target_price`
  and nothing ever exited at it; a strategy's own `target: r` was read by
  nothing at all (the sizer used the config). E15-S07: the exit timer exits at
  the policy's target on a fresh price (none: no exit, the stop still holds),
  anchored at the fill; a strategy-level target is refused at load.
- **"The snapshot is current."** It carried no time per timeframe, so a 1h
  state that stopped updating while 5m continued was read as current
  (TRD-018). `MultiTimeframeSnapshot.as_of` is checked at every decision: a
  timeframe at least as long as the bar's must be as of its latest close, a
  shorter one at most one bar behind (the producer publishes longest first).
- **"Replay everything on the stream after a restart."** That also folded the
  bars the dead process was holding, and the backlog then handed them back as
  duplicates: a bar in flight at a crash was never evaluated (SIT-009, found
  by SIT-27's restart scenario). Replay folds only what the group
  acknowledged.
- **"Three bar streams can be read as three reads."** At 10:15 the 5m, 15m
  and 1h bars close together; three reads are three moments, and which
  hourly bar a 5m decision saw depended on timing. One `XREADGROUP`, and a
  producer writing the longest first.
- **"The health roster is the service list."** It listed `ti-engine`, a
  service no code will run - the gate would have waited forever for its
  heartbeat.

- **"A restored position is one the broker holds."** Not if the broker closed
  it while we were down - its own MIS square-off leaves our row OPEN. The next
  morning step 4 found no live stop and EXITED it: a MARKET sell of shares the
  account did not hold, a naked short. Every exit is now `min(book, broker)`
  and a holding the broker lacks halts (`POSITION_NOT_HELD`). Found designing
  E15-S06, in E15-S09 code. CRITICAL, AUDIT-030.
- **"A position's deadline is a deadline."** `Position` accepted any instant,
  so a hand-edited row could postpone its own time exit forever. It now refuses
  a deadline off its opening IST day or after 15:30.
- **"A piped pytest reports pytest's exit code."** It reports the last command
  in the pipe. A run with 14 failures read `exit code 0` through `| sort |
  uniq` - caught by the owner, not by the process. Capture `$?` straight after
  pytest, or `${PIPESTATUS[0]}`.

- **"A live exit covers the holding."** Only a WORKING one does. `is_live`
  counts a FILLED order as live, so an exit that had sold the first 40 shares
  "covered" 30 bought afterwards, and they stayed naked for the rest of the day
  with no halt and no alert. Found by probing, in E15-S09 code already on QA.
  QA-E15-23, CRITICAL.
- **"The broker's copy of our order is our order."** The Kite adapter derives
  an order's correlation id from its truncated tag. Book a fill from that and
  the stop key is wrong and the next step exits the position just protected.
  Only the real adapter shows it.
- **"A fake that accepts every call is a safe fake."** Two E15-S09 tests passed
  because the fake `exit_now` accepted any exit - one asserted an exit the real
  key rule makes impossible. A double more capable than the real thing proves
  capabilities the system does not have. QA-E15-24.
- **"Commit to see another session's rows."** Under READ COMMITTED a new
  statement already sees them. Committing the test's session instead persisted
  its rows past the rollback, and a later file counting rows failed - but only
  in one file order. QA-E15-26. The same file then leaked the audit writer's
  own committed rows, because its fixture cleaned `decision_log` at the start
  of each test and not the end; masked since E15-S09 by which test ran last.
  A fixture that shares a table leaves it as it found it, at BOTH ends. QA-E15-28.
- **"The test that passed after I killed the orphans proves the orphans were
  the cause."** It proved nothing. SIT stalls on 22 and 24 Sep were blamed on
  two orphaned pytest processes; the full suite then hung again with none
  present. A faulthandler dump named it: every `asyncio.run` builds an event
  loop, every Windows loop builds its self-pipe with an EMULATED `socketpair`
  over loopback TCP, and CPython waits for it in `accept()` with no timeout.
  Thousands of loops per SIT test made the rare lost connect likely. One loop per
  SIT module fixed it (and cut SIT from ~60 s to 17 s). A probabilistic hang does
  not recur on every run, so "it passed after my change" confirms nothing. SIT-007.
- **"A unit test for the path is a regression test for the path."** Not if it
  asserts what the code currently does. `test_a_restored_position_with_no_stop_is_exited`
  ended by asserting the position was still `UnverifiedPosition` after being
  exited — the stale label SIT-006 then found, written down as correct. Same
  shape as QA-E15-04. Assert what SHOULD be true, not what is.
- **"A lesson written down is a lesson learned."** QA-E15-18 recorded that an
  edit anchored on `class X:` lands between the class and its decorator. Two
  days later, inserting `BrokerPosition` above `class MarketDataAdapter` did it
  again — `@runtime_checkable` moved onto a dataclass. mypy caught it both
  times. The written lesson prevented nothing; the type checker prevented both.
- **"The database constraint has it covered."** It does, and that is layer 2.
  `open_from_fill` had no cheap check, so a replayed fill after a restart was
  refused by `uq_open_symbol` and by nothing else — safe, but reaching the
  caller as a raw integrity error indistinguishable from a genuine failure to
  open, whose natural response (exit the holding) is exactly wrong for a
  position that is open and protected. The instruction was sitting in the
  docstring of the function being called. SIT-004.
- **"A type annotation is a guarantee."** It is a guarantee to mypy, about
  `src/`. `ProtectedPosition` is the type that proves a position is protected,
  and as a plain frozen dataclass it accepted a database row without complaint —
  constructing exactly the object it exists to make impossible. Dataclasses do
  not check types at runtime. Found by writing the test that asserts the
  guarantee instead of assuming the annotation was one. QA-E15-15.
- **"The columns are there, so the data is there."** `max_favourable_excursion`
  and `max_adverse_excursion` have existed since the first migration; nothing
  wrote them and `_position_to_dict` did not return them, so a restart silently
  reset every position's excursions to zero. Same shape as the exposure caps
  binding on nothing and `SUBMIT_FAILED` being modelled and unreachable: the
  artefact exists, looks complete, and is connected at neither end. QA-E15-16.
- **"An edit anchored on `class X:` lands before the class."** It lands before
  the class and *after* its decorator. Inserting a protocol above
  `class GatewayPolicy:` made the new protocol the `@dataclass` and left
  `GatewayPolicy` without one — no generated `__init__`, and the
  `__post_init__` that refuses `market_protection=0` never called. Valid
  Python, caught by mypy before any test ran. Anchor on the decorator when
  there is one. QA-E15-18.
- **"`stop_price` NOT NULL means the position has a stop."** It means the
  position has a stop *price* — the number the sizer chose, written whether or
  not any order is protecting anything. BR-1 makes the column non-null and the
  schema comment says "there is no way to represent a position without a
  protective stop, deliberately", which is true of the price and false of the
  protection. The dangerous state is *transient*, between the entry filling and
  the stop going live, and no row shows it. Same shape as the two exposure caps
  that were configured and binding on nothing: the record of an intention is
  not the enforcement of it. E15-S04.
- **"The broker accepted it, so it is working."** Accepted and live are
  different, and the gap between them is where a stop gets rejected
  asynchronously. E15-S04 guarded that for the stop and then trusted the
  EMERGENCY EXIT's acceptance in the same file — the identical defect, one
  component further along, written by the same hand on the same day. Found by
  the STRIDE pass against the story's own diff, not by a test. QA-E15-11.
- **"The failure path is correct because the failure was handled."** Handling
  an error is not the same as recording it. A refused order was raised
  correctly, exited correctly, logged correctly — and left a database row
  saying it was in flight, with the broker's reason code discarded past a
  column that had waited since the first migration to receive it. Every
  *action* was right and the *record* was false, which is why no test failed:
  the unit test for that exact input asserted what must NOT happen
  (`find_calls == []`) and never asked what did. SIT-003, found by running a
  whole session and then looking at what it left behind.
- **"An empty file is an empty file."** `broker/__init__.py` being empty is
  *load-bearing*. `AppConfig` has one upward import — a deferred
  `broker.profiles` — and what makes it cheap is that reaching `profiles`
  executes nothing. One convenience re-export there, the most natural edit
  imaginable, and every process that validates a config imports `kiteconnect`,
  which imports `.ticker` unconditionally, which loads autobahn and Twisted —
  the one dependency here with a CVE history, pulled into processes that never
  touch a broker. Nothing would have failed, logged, or asked why. Asserted as
  behaviour now, in a subprocess, because the parent's `sys.modules` is
  polluted by the rest of the suite. AUDIT-004.
- **"`"integration" in item.keywords` checks the marker."** It also matches
  every ancestor *node name*, so it matched the `tests/integration/`
  **directory**. The only system-level test in the repo — which uses no
  container at all — was gated on Docker and had been reporting as skipped on
  a suite that called itself green. Use `item.get_closest_marker(...)`. A test
  that quietly stops running is worse than one that fails, because nothing
  asks why.

### The 10 Nov 2026 audit, and what it found that QA had not

An independent read-only audit of d4b43f4 reported 126 findings (1 Critical,
7 High). Remediated from 16 Nov 2026; `Documents/BACKLOG_Tracker.xlsx` (epic
E24) records each. The shapes worth remembering, because each passed QA:

- **"A validated config key is a control."** The autonomy ladder, the approval
  flag, the order-rate cap, the AI confidence gates and the entry order type
  were validated and read by NOTHING - L1 "alert only" would have traded live.
  `tests/unit/test_config_honesty.py` now holds every key to a reader or a named
  owning story. Grep for a field's readers before believing it binds.
- **"The latch is read, so it is armed."** Nothing ever armed the two loss
  latches; every SIT proving a halt "stays halted" armed it by hand.
  `execution/loss_latch.py` is the writer. A test that sets up the state it
  claims the system produces proves the reader, not the system.
- **"An idempotency key per decision."** One key per position-day for exits
  meant a rejected time exit could never be re-sent, with the stop already
  cancelled (TRD-001). Stops and exits now carry an attempt number
  (`gateway.next_attempt`) that advances only past an attempt the BROKER
  confirms dead - terminal with nothing filled; anything live, part filled or
  unknown is resumed, never replaced. Readers of "the stop" ask
  `current_key`; reconciliation matches every attempt (`protective_keys`).
- **"Realised P&L is the day's P&L."** Gross, closed trades only: open losers,
  every charge and every unbooked round trip were outside the loss limit.
  `execution/day_ledger.py` reads today's orders, net of charges.
- **"The trigger is the price."** Nothing compared it with the market, and
  every cap divides by it. The sizer now requires a fresh live price and
  refuses a trigger more than 1% away.
- **"Human approval only."** It was two columns the application role could
  write. An approval is a `strategy_approval` row now, written only by
  `algotrader_approver` (`common.roles`), naming the document and refused
  outside AWAITING_APPROVAL; a trigger and the registry both refuse a live
  state without one (RSK-007). Tests reach a live state through
  `tests/approvals.py`, the one real path. QA then found the trigger and the
  registry disagreeing: the trigger took any MEMBER of the role, the registry
  only `approved_as = algotrader_approver`, and every test used `SET ROLE`, so
  a human approving under their own login would have been accepted by the
  database and refused at load. The trigger now requires the role itself and
  records the login (`approved_login`). *Two guards on one rule must agree;
  test the path the operator will take, not only the one the helper takes.*
- **"A buffered audit entry is safe."** A replay read the day file, awaited
  the database and deleted it - with whatever a concurrent failed write had
  appended; one poisoned line (a NaN) blocked every entry behind it; and a
  chain missing its first or last rows verified. Replay and buffering share
  one lock with durable progress, only an OUTAGE buffers, and the chain is
  anchored to genesis and to a head recorded off-host (ENG-010/011, SEC-005).
- **"A restarted consumer picks up where it left off."** Not under a fresh
  uuid name: its predecessor's pending entries were stranded. Consumer names
  are stable per instance (`stream.consumer_name`), `start()` reclaims, and
  an unreadable or repeatedly-fatal entry is dead-lettered (ENG-013).
- **"The redactor matches `token=`."** As a whole word only, and `_` is a
  word character, so `request_token=` passed in clear (SEC-011). The filter
  now renders the message first: scrubbing the template apart from its
  arguments broke the format, and logging's error handler then printed the
  raw arguments to stderr. An in-process migration no longer replaces the
  redacting root handler (SEC-012).
- **"Only execution-svc holds trading credentials."** The compose header said
  so, and `env_file: [../.env]` sat in the anchor every service merged - the
  Kite secret reached every container, Redis and Grafana included (SEC-001).
  Fixing it found a second defect: a YAML merge is SHALLOW, so each service
  that set its own `environment:` had silently dropped `DATABASE_URL` and
  `REDIS_URL` - execution-svc could never have reached its database. Compose
  now names each variable per service (`<<: *app-env`), and a test checks
  what `docker compose config` RENDERS, not just the file.
- **"The grants enforce append-only audit."** They were written to
  `algotrader_app`, and the services connected as the table OWNER, for whom
  no grant applies (SEC-002). Services connect as `algotrader_svc` now
  (`ops/postgres/initdb/10-app-login.sh`), and `open_service_engine` refuses
  a login that could rewrite the record. Every earlier test proved the grants
  under `SET ROLE`; `test_service_login.py` connects AS the login.
- **"The pre-commit hook guards the commit."** It was in Code/, below the git
  root, where pre-commit never looks - installed nowhere, matching nothing
  (SEC-010). Now at the root; installing it is the owner's step. *A control
  in the wrong directory is a comment.*
- **"A wider pattern is a safer pattern."** The SEC-011 fix let a key begin
  at every word boundary, and inside a dashed run that is every character:
  6 KB of base64url took 0.9 s to scrub and 200 KB would have held the event
  loop for most of an hour - one log line of an SDK's response body. Found by
  timing it in QA, not by any test. Patterns now start where a run starts
  (and URIs at `://`), and a child-process test with a timeout holds them
  linear. *A regex in the logging path is code on every request; time it on
  hostile input of realistic size.*

- **"Paper mode is the paper client."** Only if the composition remembered
  to call `trading_client`. The execution service sent through whatever
  gateway it was handed, so a PAPER process over a live Kite client would
  have placed real orders under paper controls (NR-002). Every order-path
  object now reports its venue and the service refuses a mismatch at
  construction - in both directions, because a live service reading a
  simulated book compares one account's positions with another's orders.
- **"0.05 is the NSE tick."** Not above Rs 1,000 since 15 Apr 2025: NSE sets
  it by price band (0.10 to Rs 5,000, then 0.50, 1, 5). The tests gave Rs
  1,200 stocks 0.05, and `Instrument`, `EvalContext` and `PaperKite`
  defaulted to it - so an unsnapped ATR stop (1181.75) was "on the grid" and
  a snapping regression could not fail a SIT (NR-006, ENG-008). The ticks are
  required now, the fixtures use `tests.doubles.nse_equity_tick`, and the SIT
  account refuses an off-grid trigger.
- **"The deadline test checks the deadline."** Every one compared the
  calendar with the calendar's own constants. Against Zerodha's published
  times (15:12 / 15:25 / 15:26, read 20 Nov 2026) one combination was wrong:
  a CAS stock flagged F&O got 15:25, after the broker's 15:12 force-close -
  latent, since nothing sets `is_fno` (ENG-020). *Test a market constant
  against the market's own publication, written by hand.*
- **"A fake account is a neutral stand-in."** It filled everything in full at
  one price and accepted any grid, keyword and tag, so it proved a system more
  capable than the venue allows (ENG-008). The E15 SIT account now refuses
  what Kite and the exchange refuse, and SIT-26 shows a refused exit ends in a
  NAKED_POSITION halt, not a closed book. There is ONE Kite-client double for
  system tests - `tests/kite_account.StrictKiteAccount` - and the E14 SIT's
  adapter-level brokers report orders through `KiteTradingAdapter._to_order`
  (tag as the id, no intent), because Kite stores nothing else (E24-S08). A
  new double either reuses these or calls `check_place_order`.
- **"The sizer's quantity is monotonic in its inputs."** In margin, volatility,
  per-share margin and the size factor, yes. In capital and in entry price, no -
  and correctly: the minimum position (RSK-012) and a stop that would cross zero
  are price FLOORS that refuse, so more capital can turn a margin-bound position
  into a token one (refused), and a cheaper entry can fall under the minimum
  where a dearer one does not. Hypothesis found the entry case on its first run
  (10.00 sized 0, 10.02 sized 999). `tests/property/test_risk_engine_properties.py`
  states each exception exactly, so any OTHER non-monotonicity fails (E22-S01).
- **"The code is corrected, so the record is."** Batch A made live mode refuse
  to load without the broker's written answer on Algo-ID tagging (LEG-001) -
  and left `PRE_LIVE_CHECKLIST.md`, the gate before capital, showing B1 - which
  the audit had reopened - as CLOSED with its box ticked, beside seven other
  documents saying the same, and nine
  calling India hosting a SEBI rule. A correction lands where the claim is
  READ, not only where it is enforced. `tests/unit/test_doc_claims.py` holds
  the documents every branch carries; the design documents, which QA does not
  carry and nothing running there may read, are held by the same tests from
  the pre-commit hook `scripts/hooks/doc_claims.py` (E24-S09).
- **"A criterion the lifecycle rewrites to be falsifiable is a better
  criterion."** It is a different requirement. The 23 Dec 2026 requirements
  review found M1 stories with no acceptance criteria and criteria the
  lifecycle had written or rewritten itself, which no owner had seen. And
  `next_story.py` ranked them as ready, because it read only dependencies.
  A falsifiable criterion nobody approved tests the builder's guess. The owner's
  rule now (E24-S10): Claude proposes, the owner approves in the Backlog's
  `AC Approved` column, and `next_story.py` ranks nothing else. A tabletop
  evaluation of the skill (`.claude/skills/sdlc/references/evals.md`,
  results in `Documents/skill-evals/`) showed the old text wrote criteria,
  chose between two numbers and built an unapproved story. The changed text
  did none of these.
- **"Holding the client ID in a `SecretString` keeps it out of the logs."**
  It keeps the object from rendering. But the composition root reveals it into
  the auth manager as a plain `str`, and the log redactor scrubs registered
  values only from eight characters up (`MIN_SCRUB_LENGTH`). A Zerodha client
  ID is six. So the two login log lines printed it in full, and so did any
  log of a session object. The owner counts it as personal data (review
  OQ-20). E00-S05a masks it where it is logged, to its last two characters
  (`mask_identifier`), and drops it from the session models' repr. A value
  too short for the redactor has to be masked at the point of use.
- **"`doctor.py` fails when the current date runs past the last covered
  year."** The holiday file said so, and it was false. Doctor checked only
  26 Jan 2026. On 1 Jan 2027 it would have passed while the calendar refused
  every date. That refusal is fail-closed, but it comes with no notice on
  the first trading day of the year. E04-S14 gives the notice in trading
  days: WARN at 20 left while next year is missing, FAIL at 5, and FAIL in
  a year not covered (the owner's numbers, review OQ-27). The sanity check
  reads this year's 26 January. One cost is deliberate: from 24 Dec 2026,
  doctor's Market calendar FAILs, and the local gate with it, until the 2027
  list is added. A comment that promises a check is a claim. It needs a
  test.
- **"Frozen-clock tests prove it without depending on today's date."** True of
  E04-S14's own tests, and not of three older ones that called the same doctor
  check without a date. They read the real clock, passed on 23 Dec 2026, and on
  24 Dec one of them turned DEV CI red under a commit that changed only the
  tracker. A check that starts reading the clock changes every existing
  caller, not only the new tests. The date is now a required argument, so a
  test that omits it fails on any day (E04-S07).
- **"Muhurat stands down because the calendar closes the day."** It did in 2026
  because 8 November was a Sunday. In 2027 the session falls on Friday 29
  October, and `is_trading_day` never reads `special_sessions`: a file listing
  the date only there, with `trade: false` beside it, would have been traded as
  a full day. The date is in `holidays` as well, and the loader refuses a file
  where it is not (E04-S07). Seven test files had also used 2027 as their
  example of a year the list lacks; they now use 2099, so the December
  renewal does not edit them.

- **"The SDK's `messages.parse()` is the structured-output call."** Four
  documents said so. It validates the text while it handles the response, so a
  refusal with text and a reply cut off by `max_tokens` raise a
  `ValidationError` before the caller can look at `stop_reason` - the check the
  same documents ask for first. Probed on the installed SDK before any code was
  written (E10-S01).
- **"The SDK's timeout bounds the call."** It bounds one attempt. Two retries
  and a `Retry-After` of up to a minute sit on top, so a 30-second limit could
  hold a trigger for minutes. One limit covers the whole call (E10-S01).
- **"`asyncio.timeout` is that limit."** Wrong twice (E10-S01). It acts only
  where the code waits: with the event loop held by something else, a reply that
  arrived in time was handled late and came back as a success, 2.6 s against a
  limit of 1 s. That surfaced as a surviving mutant. And it sends one
  cancellation. A timer inside the HTTP library that ran out in the same moment
  took it for its own, the SDK saw an attempt that timed out and tried again, and
  a verdict came back 30.4 s into a limit of 30 (2 of 30 runs; 7 of 25 at 1 s).
  The reviewer found that one, over real connections: the fake transport under
  the unit tests has no timers. The SDK now runs in a task of its own, the wait
  ends at the limit whatever becomes of that task, it is told to stop until it
  has, and the clock is read again once the answer is in hand.
- **"The rule says what is retried, so that is what is retried."** The API can
  send `x-should-retry`, and the SDK obeys it over its own rule: a refused key
  went out three times, and an overloaded server was tried once (E10-S01).
- **"A client library keeps a key where it was sent."** httpx drops
  `Authorization` when a redirect leaves the host; it does not know `x-api-key`
  is a credential. The client follows no redirect (E10-S01).
- **"A fixed address decides who receives the call."** The environment still had
  three ways in: a proxy variable, a certificate file (with both, the proxy read
  the key and could write the verdict), and `ANTHROPIC_CUSTOM_HEADERS`, which
  replaces the client's own headers. The first two are not read; the third stops
  the service at start (E10-S01).
- **"Text is cut and redacted, so it is safe."** In that order it is not. A key
  that lies across the cut no longer looks like a key, and 85 of its 107
  characters stayed in the line. Redact, then cut (E10-S01).
- **"Scrubbing a log line twice is safer than once."** The filter ran the text
  patterns over a structured line the processor had already scrubbed, and over
  JSON the "value" of `x-api-key: ***REDACTED***",` includes the closing quote
  and the comma. Every structured line with a redacted assignment in it stopped
  being JSON. Nothing had noticed because nothing in `src` logged a structured
  line until the AI client did. The second scrub now runs on the parsed fields.
  The first version of that fix hid less than what it replaced: in the finished
  line a break inside a password is an escape and part of the word, and read back
  as data the value ends there. The second joined the breaks before it looked, and
  let `Bearer`, a tab and a token through; the text is now read both ways. A repair
  to a safety gate is compared with the old gate on what the old one caught
  (E10-S01).
- **"A test that builds its own repository touches only that one."** git tells a
  hook which repository it runs for, in a linked worktree by full path, and every
  git command obeys that over the folder it is in. The commit hook handed it on to
  pytest. The tests that run `git init` and `git add` in a temporary folder ran
  them on the real repository: it was marked bare, so git refused to work in the
  main checkout, and the lane's index held a test's three files. The hook refuses
  a worktree that has no `Code/.venv`, which had kept this out of sight until a
  lane was given one. `tests/conftest.py` now drops git's variables, whoever
  starts pytest (27 Dec 2026).
- **"gitleaks exit 0 means the commits were scanned."** In a linked worktree it
  meant that nothing was. The gate gave the scanner's container the worktree
  alone, whose `.git` is a file naming a folder outside it; git failed inside,
  gitleaks said "0 commits scanned", and exited 0. It came to light in the log of
  a run that failed for another reason. The step now gives it the main checkout,
  and fails when the output says git failed or names no count (27 Dec 2026).
- **"The commit hook tests what is being committed."** It tested the checkout the
  venv was installed from, which in a linked worktree can be another one: a commit
  there was refused over a config key only the other tree had. Both test hooks now
  put their own tree's `src` first, as the gate does (27 Dec 2026).
- **"A private address is the VPN's."** A cloud host's own network card holds a
  private address too, and the provider maps the public one onto it: a dashboard
  bound to "a private address" could have been the login page on the internet. The
  kernel is asked whether the interface is WireGuard, and the gate refuses a
  sender whose own address is public (E17-S01).
- **"A handshake that succeeds here succeeds on the phone."** The certificate
  check ran a real TLS handshake and accepted a name given only in the subject,
  no `extendedKeyUsage`, and ten years of validity. An iPhone refuses all three,
  a private CA's included. It would also have called the certificate good after
  its CA had expired, which `openssl req -x509` does after 30 days unless told
  otherwise (E17-S01).
- **"A database that is down says so."** psycopg's async connection waited 130
  seconds for a server that refused it, on Windows; on Linux the same wait meets
  a server that does not answer. The dashboard bounds it. `create_engine` does
  not, so every other service still waits (E17-S01).
- **"It is bound to the VPN's address, so it is reached from the VPN."** Linux
  answers for any of its addresses on any of its network cards. A machine on the
  same network segment, with no VPN, sent the VPN address to the host's card and
  got the login page, on a direct run and through Docker. Every test had asked
  what the socket was bound to, and none who could reach it. One rule on the host
  closes it (E17-S01).
- **"The rule `wg-quick` uses will do."** It drops that neighbour, and also the
  host's own connections to its VPN address once Docker is behind it, because the
  container's replies come back over Docker's bridge. The rule kept drops new
  connections only. It was found by asking from the host as well (E17-S01).
- **"Turning off address translation shuts a Docker network in."** On a Linux
  engine no connection left, though names still resolved; on Docker Desktop the
  container reached the internet. A setting is true of the engine it was tried
  on (E17-S01).
- **"The storage of a hash is the protection."** Nine services share one database
  login. A session stored as `sha256(token)` is one any of them could write. The
  rows carry an HMAC under a key only `api-server` holds (E17-S01).
- **"What the gate read is what the phone sent."** The gate reads a request's body
  before the application does. When the client left half way it passed on what had
  arrived as if it were whole: "qty=100" could have been "qty=10". The web framework
  refuses that by itself, and reading ahead of it had taken the refusal away. Found
  by reading the code again, with every test green (E17-S01).
- **"It was tried over a real socket."** The first test of that fix passed with the
  fault put back. It sent half a request and hung up, the connection was reset, and
  the server saw none of it. It now hangs up only once the server has asked for the
  body (E17-S01).
- **"A 503 is the gate refusing."** With the refusal taken out, the request reached a
  page that failed for want of a session, which is a 503 too, and the test stayed
  green. A test of a refusal checks who refused (E17-S01).
- **"Every wait is bounded."** The login's module said so, and it was true of the waits
  somebody had thought of. The answer also waited for its audit entry, and the chain
  has one lock for nine services: with one of them stopped while holding it, each
  answer would have taken the database's own limit of thirty seconds or longer, the
  owner's right code included. The same reading found two kinds of line a stranger
  could write without limit into a log that was "bounded". A claim with "every" in it
  is a list to go through (E17-S01).
- **"Cancelled is stopped."** The login's five seconds held against a database that
  refuses and against a locked row. Against one that accepts and says nothing they did
  not: psycopg answers the first cancellation by asking the server to cancel, and
  waits for that without a limit, holding the turn every login needs. Told again, it
  stops. The review tried the one kind of outage no test had (E17-S01).
- **"There is a buffer on disk, so no audit entry is lost."** The buffer is for a
  database that has failed. An entry still waiting for the chain was in memory only,
  and a process ended then left no trace of a login. The login's entries go to disk
  first now (E17-S01).
- **"It was refused, so it was not done."** The limit on a COMMIT ends the wait and not
  the COMMIT. A passkey was registered, another revoked, a login made, each with a
  refusal to the browser and nothing in the audit chain, because the entry was written
  once the COMMIT had been answered. It is on disk before the COMMIT now, and when no
  answer comes the chain says that nobody knows (E17-S01).
- **"It can land twice, and both copies can be told."** True of a crash, and written down
  as the price. The chain's own COMMIT can be answered late too, and then every try added
  the row again: six for one login. The same mistake as the one above, one table further
  on. A row that may be there is looked for under the chain's lock now (E17-S01).
- **"The fix only adds safety."** The heartbeat began to put waiting entries into the
  chain, so a full disk or one damaged file, which had not touched the dashboard before,
  now ended the service at every start, and each start added the same entry once more.
  A step added to something that must not stop is asked first how it fails (E17-S01).
- **"The row has a MAC."** It was over the token. The times beside it were not covered,
  so another service could make a session begin and end when it liked. A seal is over
  everything that is read back (E17-S01).
- **"A bounded book of challenges keeps a stranger from filling the memory."** It did,
  and 64 requests pushed the owner's challenge out of it; the owner's own passkey then
  failed, and counted towards the lock. A bound on something shared decides who
  loses. A challenge now proves itself, and only answered ones are kept (E17-S01).
- **"A held connection costs 0.3 MiB."** An idle one does. One that asks for files and
  does not read them cost 1.3, because asyncio keeps up to 512 KiB of answers for it,
  and the first limit chosen from the idle figure would have left 67 MiB. Measure with
  the client that wants to be expensive (E17-S01).
- **"Two seconds is enough for a goodbye."** asyncio's limit on a TLS goodbye is also the
  limit on what is left of the answer. A phone that lost its signal for eight seconds got
  half of a script, and a page whose buttons did nothing (E17-S01).
- **"The connection ended, so the limit works."** A test sent a request a letter at a time
  and waited for the end. The first letter was no HTTP, the server said 400 and closed,
  and the limit it was written for had never been met. Another stayed green with its limit
  taken out, because a longer one behind it ended the wait in time. A test of a limit
  checks that the end came at the limit, and moves the others away (E17-S01).
- **"A 409 shows that the token has leaked, so no 409 shows that it has not."** The Bot
  API's documentation says no more than that two readers conflict. Its source does: a
  request that waits ends the older one that waits, and one with `timeout=0` ends
  nothing. Whoever looks in once a minute is never seen. What an alarm cannot see is
  written where the alarm is explained (E19-S01).
- **"`cancel()` ends a task."** It asks. Python 3.11's `asyncio.wait_for` drops the
  request when what it waits for ends in the same pass, and redis-py sends every command
  through it: 1 stop in 40 waited for a Redis that did not answer. The dashboard had the
  same line, and its tests were green. Two earlier stories had each written the cure
  down in a function of their own; a third copy was about to be made. It is one function
  now, `common/tasks.py` (E19-S01).
- **"The heartbeat says no answer, so Telegram is down."** The bot asked with a wait of 25
  seconds, and on a quiet evening the first answer comes when the wait is over. The first
  request after trouble does not wait (E19-S01).
- **"The last update's number is the highest."** After a quiet week Telegram goes on from
  a random number, which can be lower. An offset that only grows would be given the same
  updates again for ever (E19-S01).
- **"Telegram's text is only text."** Its apps make a link of anything that looks like an
  address, an `@name` or a `/command`. A broker's error text could put a link in a
  message the owner trusts; inside `<code>` none is made (E19-S01).

### What the whole-system audit checked and did not break

Recorded because an audit that lists only its findings reads as though nothing
else was examined. Verified sound, with probes rather than by reading:

- **The audit hash chain.** Length-prefixed framing, so no pair of adjacent
  fields can be re-split to forge the same digest; real `prev_hash` chaining;
  naive timestamps refused; the digest is timezone-invariant.
- **`SecretString` across twelve rendering paths** — `str`, `repr`, f-string,
  `format`, `%s`, `json`, `pickle`, `deepcopy`, `__dict__`, an exception
  message, `__reduce__`, and a traceback. Zero leaks.
- **Repo hygiene across the whole history.** No credential has ever been
  committed; the repository is public, so this was checked against every
  commit, not the working tree.
- **The SEBI cap.** Configuration can lower `max_orders_per_second`; it cannot
  raise it above 5. `market_protection: 0` is refused.
- **Fail-closed behaviour** in the fourteen checks, and audit-write failure —
  which buffers to disk and logs loudly rather than dropping the record.

### Next

E14 (the risk engine) and the E15 execution path - gateway, stop, book,
reconciliation, square-off timer, service and its live inputs - are on QA,
with the health roll-up (E20-S05), the paper broker (E15-S10), the strategy
registry (E12-S01) and the strategy loop (E13-S01). A paper session still
needs: what sits behind the loop's LIVE/PAPER routes and turns a Trigger into
a Recommendation on `stream:signals` (E13-S03 AI review, on the Anthropic
client E10-S01 built, and E13-S04 emission), a market context with a
regime (E09), the day's locked plan (E11-S08), a news source (the shipped
`orb_classic` enters only when no material news landed, so it never fires until
one reports), the morning run that keeps daily bars current (E11-S02 -
E03-S01 loads them) and intraday history (E03-S03), the feed and
signal-engine processes (E23-S10) and the orchestrator (E23-S09); the
execution process exists (E23-S08). That vertical slice is the first thing that would be
evidence about the system rather than its parts.
