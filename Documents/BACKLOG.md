# DEVELOPMENT BACKLOG
## User Stories & Tasks — Complete Project Coverage

**Created:** 2026-08-05 · **Status:** Phase 0 complete, Phase 1 ready to start
**Companion:** [MASTER_REFERENCE.md](MASTER_REFERENCE.md) for system context

---

## HOW TO USE THIS BACKLOG

### Story ID scheme

```
E{epic}-S{story}     e.g. E05-S03  = Epic 5, Story 3
```

### Classification

Every story carries four classifiers so you can slice the backlog whichever way
you need on a given day.

| Classifier | Values | Use it to answer |
|---|---|---|
| **Priority** | `P0` blocker · `P1` MVP · `P2` post-MVP · `P3` nice-to-have | "Can I ship without this?" |
| **Phase** | `0`–`8` per the build plan | "When does this land?" |
| **Risk** | `🔴` safety-critical · `🟠` correctness-critical · `🟢` low | "How careful must I be?" |
| **Type** | `FEAT` · `INFRA` · `SEC` · `TEST` · `OPS` · `DOC` | "What kind of work is this?" |

**🔴 safety-critical** means a defect can lose money or breach regulation.
These require: property-based tests, 100% line coverage, and a second read
before merge. Never merge one at the end of a session.

### Estimates

Days of focused solo work. A "1" is a morning; a "5" is a full week.
Multiply by 1.5 if you are learning the domain as you go.

### Definition of Done (applies to every story)

- [ ] Code written and passing `make check` (lint + types + tests)
- [ ] Tests written **that fail if the story's claim is false** — not tests that
      assert the code shape (see MASTER_REFERENCE §14.8)
- [ ] 🔴 stories: property-based test covering the invariant
- [ ] Docstrings explain *why*, not *what*
- [ ] No secret, no `float` in a money path, no naive datetime
- [ ] `scripts/doctor.py`: no FAIL in Configuration, Broker SDK, Market calendar or Strategies on any
      machine (Datastores fails and Secrets, SEBI and Network warn on a development machine, by
      design); every section passes on the trading host *(corrected 17 Dec 2026, QA-E23-15)*
- [ ] Relevant design document updated if behaviour diverged from spec

### Epic map

| Epic | Name | Phase | Stories | Est. days |
|---|---|---|---|---|
| E00 | Foundation | 0 | 10 | ✅ done |
| E01 | Persistence & Data Layer | 1 | 6 | 8 |
| E02 | Broker Integration | 1 | 9 | 12 |
| E03 | Historical Data | 1 | 6 | 8 |
| E04 | India Hazard Lists | 1 | 7 | 6 |
| E05 | Market Data Ingestion | 1 | 8 | 10 |
| E06 | Technical Analysis Engine | 2 | 8 | 12 |
| E07 | Universe & Scoring | 2 | 6 | 7 |
| E08 | News Intelligence | 3 | 9 | 12 |
| E09 | Macro Context | 3 | 8 | 8 |
| E10 | AI Layer | 3 | 8 | 10 |
| E11 | Pre-Market Engine | 3 | 8 | 10 |
| E12 | Strategy Engine | 5 | 12 | 18 |
| E13 | Signal Engine | 4 | 6 | 8 |
| E14 | Risk Engine | 5 | 9 | 14 |
| E15 | Execution & Positions | 5 | 11 | 16 |
| E16 | Autonomy & Approval | 5 | 6 | 7 |
| E17 | Dashboard UI | 4/6 | 9 | 14 |
| E18 | Admin UI | 6 | 8 | 12 |
| E19 | Notifications | 3/4 | 6 | 6 |
| E20 | Observability | 6 | 6 | 7 |
| E21 | Compliance & Tax | 6 | 7 | 9 |
| E22 | Testing & Validation | 7 | 8 | 12 |
| E23 | Deployment & Ops | 7/8 | 7 | 8 |
| | **TOTAL** | | **188** | **~234** |

> ~234 focused days ≈ 11 months solo at 5 days/week, or ~7 months at the pace
> implied by the 19-week plan if you work longer days. The 19-week estimate in
> the build plan assumes MVP scope only (P0+P1), which is roughly 150 days.

---
---

# EPIC 00 — FOUNDATION ✅ COMPLETE

*Phase 0 · 10 stories · All done*

| ID | Story | Risk | Status |
|---|---|---|---|
| E00-S01 | Project scaffold, packaging, tooling | 🟢 | ✅ |
| E00-S02 | Domain models with Decimal money and tz-aware UTC | 🟠 | ✅ |
| E00-S03 | Config validation with hard bounds in code | 🔴 | ✅ |
| E00-S04 | Secrets handling that cannot render | 🔴 | ✅ |
| E00-S05 | Structured logging with mandatory redaction | 🔴 | ✅ |
| E00-S06 | NSE calendar with per-stock square-off | 🔴 | ✅ |
| E00-S07 | Broker protocol, read-only vs trading split | 🔴 | ✅ |
| E00-S08 | Strategy DSL with vetted primitive registry | 🔴 | ✅ |
| E00-S09 | Docker topology with network segmentation | 🟠 | ✅ written, not run |
| E00-S10 | Pre-flight doctor script | 🟢 | ✅ |

**Carried debt from Phase 0:**
- `nse_holidays.yaml` incomplete — see E04-S07
- Docker topology written but never started — see E23-S03. **First started 10 Dec 2026 (E23-S08)**: neither datastore could start under it until then

---
---

# EPIC 01 — PERSISTENCE & DATA LAYER

*Phase 1 · 6 stories · 8 days · Foundation everything else sits on*

### E01-S01 · Database schema and migrations
`P0` `Phase 1` `🟠` `INFRA` · **2 days** · deps: none

> As a developer, I want the full database schema defined as versioned
> migrations, so that schema changes are reviewable and reversible rather than
> applied by hand.

**Tasks**
- [ ] Set up Alembic with async SQLAlchemy 2.0
- [ ] SQLAlchemy models mirroring LOW_LEVEL_ARCHITECTURE §4.2
- [ ] Migration: instruments, instrument_daily_status
- [ ] Migration: ohlcv as a TimescaleDB hypertable
- [ ] Migration: orders, positions, decision_log, trade_journal
- [ ] Migration: daily_plan, plan_candidate
- [ ] Migration: strategy, strategy_validation, strategy_trial, strategy_performance, shadow_signal
- [ ] Compression policy on ohlcv (>90 days)
- [ ] `make migrate` target

**Acceptance**
- `alembic upgrade head` then `downgrade base` runs clean on an empty DB
- Hypertables confirmed via `SELECT * FROM timescaledb_information.hypertables`
- `decision_log` and `strategy_trial` roles have INSERT but not UPDATE/DELETE

---

### E01-S02 · Repository layer
`P0` `Phase 1` `🟢` `INFRA` · **2 days** · deps: E01-S01

> As a developer, I want data access behind repository interfaces, so that
> services never write raw SQL and can be tested against fakes.

**Tasks**
- [ ] `Repository` protocol per aggregate (instruments, bars, orders, positions, plan, strategy)
- [ ] Async session management with proper transaction boundaries
- [ ] Bulk insert path for OHLCV (batched, not row-by-row)
- [ ] Connection pooling configured
- [ ] In-memory fakes for unit tests

**Acceptance**
- No service module imports `sqlalchemy` directly
- Bulk insert of 100k bars completes in < 10s

---

### E01-S03 · Redis client and keyspace helpers
`P0` `Phase 1` `🟠` `INFRA` · **1.5 days** · deps: none

> As a developer, I want typed helpers for the Redis keyspace, so that key
> naming cannot drift between services.

**Tasks**
- [ ] Async Redis client with connection pooling and retry
- [ ] Key builders for every pattern in LOW_LEVEL_ARCHITECTURE §4.3
- [ ] Typed get/set for state hashes (Pydantic in, Pydantic out)
- [ ] Distributed lock helper with mandatory TTL
- [ ] Token bucket rate limiter
- [ ] Sorted-set timer helper

**Acceptance**
- Every key in the design doc has a builder function
- A lock without a TTL is impossible to create (TTL is a required arg)

---

### E01-S04 · Event stream abstraction
`P0` `Phase 1` `🟠` `INFRA` · **1.5 days** · deps: E01-S03

> As a developer, I want a typed wrapper over Redis Streams with consumer
> groups, so that no event is lost when a consumer restarts.

**Tasks**
- [ ] `EventStream` publish/subscribe with Pydantic envelopes
- [ ] Consumer group creation and management
- [ ] Explicit acknowledgement
- [ ] Pending-entry recovery on restart
- [ ] Dead-letter handling after N failures
- [ ] `schema_version` on every envelope

**Acceptance**
- Kill a consumer mid-stream; on restart it processes the unacked backlog
- Messages published while a consumer is down are delivered on return

---

### E01-S05 · Audit log writer with hash chaining
`P0` `Phase 1` `🔴` `SEC` · **1 day** · deps: E01-S01

> As an operator, I want every decision written to an append-only hash-chained
> log, so that tampering is detectable and I can substantiate any trade.

**Tasks**
- [ ] `AuditWriter` — append-only, never updates
- [ ] Hash chain: each row includes the previous row's hash
- [ ] `correlation_id` on every entry
- [ ] Chain verification utility
- [ ] Buffer to disk if the DB is unavailable, replay on recovery

**Acceptance**
- Modifying a historical row is detected by the verifier
- DB outage does not lose audit entries

---

### E01-S06 · Data retention and archival
`P2` `Phase 6` `🟢` `OPS` · **0.5 day** · deps: E01-S01

> As an operator, I want old tick data archived to Parquet, so that the
> database stays small without losing replay capability.

**Tasks**
- [ ] Nightly job: ticks older than 24h → Parquet
- [ ] Compression policy verification
- [ ] Restore-from-archive utility

---
---

# EPIC 02 — BROKER INTEGRATION

*Phase 1 · 9 stories · 12 days · **Blocked on B1/B4 (see §Blockers)***

### E02-S01 · Kite Connect authentication — redirect flow
`P0` `Phase 1` `🔴` `SEC` · **2 days** · deps: none

> As a trader, I want the daily Zerodha login to complete through a link I tap
> on my phone, so that the system has a valid session before pre-open without
> me sitting at a laptop.

**Tasks**
- [ ] Generate the Kite login URL with `api_key`
- [ ] Local callback endpoint receiving `request_token`
- [ ] Exchange `request_token` + `api_secret` → `access_token`
- [ ] Store token as `SecretString` in Redis with TTL to next pre-open
- [ ] Send the login link via Telegram at the configured time
- [ ] Confirm success back to Telegram
- [ ] Alert loudly on failure — this blocks the trading day

**Acceptance**
- Full flow completes from a phone in under 60 seconds
- Token never appears in any log
- Expired token is detected before the pre-market job starts

---

### E02-S02 · Session lifecycle and daily re-auth scheduling
`P0` `Phase 1` `🔴` `SEC` · **1 day** · deps: E02-S01

> As a compliance-conscious operator, I want sessions to expire and re-establish
> daily, so that the SEBI auto-logout requirement is met by design.

**Tasks**
- [ ] Scheduled trigger at `broker.auth.daily_reauth_time`
- [ ] Session validity check before every trading-day transition
- [ ] Retry with backoff ×3, then halt the day
- [ ] `auth.refreshed` / `auth.failed` events
- [ ] Health gate integration — no valid session means no trading

**Acceptance**
- 20 consecutive sessions authenticate successfully
- A failed auth prevents the session reaching `TRADING`

---

### E02-S03 · Read-only market data adapter
`P0` `Phase 1` `🟠` `FEAT` · **1.5 days** · deps: E02-S01

> As a developer, I want a read-only Kite adapter, so that data services
> physically cannot place orders.

**Tasks**
- [ ] Implement `MarketDataAdapter` for Kite
- [ ] `fetch_instruments`, `fetch_historical`, quote endpoints
- [ ] Apply `ReadOnlyGuard` so trading methods raise
- [ ] Map Kite errors to the adapter's error taxonomy

**Acceptance**
- Calling `place_order` on this adapter raises `PermissionError`
- Data endpoints work from a non-whitelisted IP (verifying the order-only scope)

---

### E02-S04 · Trading adapter with market protection
`P0` `Phase 5` `🔴` `FEAT` · **2 days** · deps: E02-S03, E14-S01

> As a trader, I want orders placed correctly with market protection attached,
> so that MARKET and SL-M orders are not rejected by the broker.

**Tasks**
- [ ] Implement `TradingAdapter` for Kite
- [ ] Attach `market_protection` on MARKET/SL-M
- [x] ~~Attach Algo-ID per the confirmed mechanic~~ — **N/A, B1 closed 9 Sep 2026.**
      Below 10 OPS the algo is unregistered and the broker tags it generically.
      The adapter sends `algo_id` only when one is configured, and omits the
      parameter entirely otherwise rather than sending an empty string.
- [ ] `place_order`, `modify_order`, `cancel_order`
- [ ] `fetch_orderbook`, `fetch_positions`, `find_by_client_order_id`
- [ ] Map broker errors → `OrderRejectedError` / `AmbiguousOrderError` / `RateLimitError`
- [ ] Verify installed SDK exposes `market_protection`, fail startup if not

**Acceptance**
- A MARKET order without protection is impossible to construct
- A timeout raises `AmbiguousOrderError`, never a silent retry

---

### E02-S05 · Order rate limiting
`P0` `Phase 5` `🔴` `SEC` · **1 day** · deps: E01-S03, E02-S04

> As a compliance-conscious operator, I want the order rate capped in the
> adapter, so that no caller can breach the limit regardless of its behaviour.

**Tasks**
- [ ] Redis token bucket wrapping `place_order`
- [ ] Separate bucket for data endpoints
- [ ] Backpressure: queue with depth limit
- [ ] Reject new signals rather than delay orders unboundedly
- [ ] `orders_rate_limited_total` metric

**Acceptance**
- A deliberate flood of 100 orders/sec results in ≤ 3/sec reaching the broker
- Queue depth beyond threshold rejects rather than buffers

---

### E02-S06 · Instrument master synchronisation
`P0` `Phase 1` `🟠` `FEAT` · **1 day** · deps: E01-S02, E02-S03

> As a system, I need the current instrument master, so that symbols map to
> broker tokens, lot sizes and tick sizes correctly.

**Tasks**
- [ ] Daily fetch of the instrument dump
- [ ] Upsert into `instruments`
- [ ] Detect and log symbol changes, delistings, new listings
- [ ] Tick-size rounding helper verified against real instruments

**Acceptance**
- A limit price is always snapped to a valid tick before submission

---

### E02-S07 · Live margin retrieval
`P0` `Phase 5` `🔴` `FEAT` · **0.5 day** · deps: E02-S04

> As a risk engine, I need real available margin from the broker, so that
> sizing never assumes leverage that SEBI peak-margin rules do not permit.

**Tasks**
- [ ] `fetch_margins` returning `MarginSnapshot`
- [ ] Cache with a short TTL (margin moves during the session)
- [ ] Staleness guard — reject sizing on stale margin data

**Acceptance**
- Sizing uses live margin, never a computed leverage multiple

---

### E02-S08 · Fallback broker adapter (Fyers)
`P2` `Phase 2` `🟢` `FEAT` · **2 days** · deps: E02-S03

> As an operator, I want a second data source, so that a Zerodha WebSocket
> outage at the open does not blind the system.

**Tasks**
- [ ] Fyers auth and read-only adapter
- [ ] Failover logic on primary feed staleness
- [ ] Cross-source price divergence detection

---

### E02-S09 · Broker error taxonomy handling
`P0` `Phase 5` `🔴` `FEAT` · **1 day** · deps: E02-S04

> As a system, I want every broker failure classified correctly, so that an
> ambiguous outcome never results in a duplicate order.

**Tasks**
- [ ] Map every Kite error code to the taxonomy
- [ ] `AmbiguousOrderError` → query-by-`client_order_id` recovery path
- [ ] Never retry on `OrderRejectedError`
- [ ] Exponential backoff on `RateLimitError`
- [ ] Log every unmapped error code loudly for triage

**Acceptance**
- Simulated timeout + reconnect produces exactly one position (chaos test)

---
---

# EPIC 03 — HISTORICAL DATA

*Phase 1 · 6 stories · 8 days · Broker-agnostic, start immediately*

### E03-S01 · NSE bhavcopy fetcher and archiver
`P0` `Phase 1` `🟠` `FEAT` · **1.5 days** · deps: E01-S02

> As a system, I need daily EOD data stored locally, so that pre-market analysis
> does not depend on a rate-limited API every morning.

**Tasks**
- [ ] Download bhavcopy for a given date
- [ ] Parse and normalise to the `Bar` model
- [ ] Idempotent upsert (re-running a date is safe)
- [ ] Backfill utility for a date range
- [ ] Handle holidays and missing files gracefully
- [ ] Schedule at 05:30

**Acceptance**
- Backfilling 2 years completes and is re-runnable without duplicates

---

### E03-S02 · Corporate action adjustment
`P0` `Phase 1` `🔴` `FEAT` · **2 days** · deps: E03-S01

> As an analyst, I want historical prices adjusted for splits and bonuses, so
> that moving averages do not show phantom breakouts.

**Tasks**
- [ ] Fetch corporate action data
- [x] Store actions in `corporate_action`, the source of truth for adjustment
- [x] Derive `price_adj_factor` / `volume_adj_factor` per bar; raw OHLC untouched
- [x] Re-adjustment when a new action is announced — full recompute, idempotent
- [x] Verify against a known historical split

**Acceptance**
- A known 1:5 split produces a continuous price series across the event
- 🔴 Unadjusted data can never reach the indicator engine

**Status** — the schema, adjustment engine and BR-16 enforcement are built and
tested; only the *feed* remains, which is why this story is not closed. Fetching
corporate actions needs a source (broker API or exchange filing), so it carries
the same credential dependency as the rest of E03.

---

### E03-S03 · Intraday history backfill
`P0` `Phase 1` `🟠` `FEAT` · **1.5 days** · deps: E02-S03

> As a backtester, I need minute-level history, so that strategies can be
> validated on realistic intraday data.

**Tasks**
- [ ] Paged historical fetch respecting rate limits
- [ ] Backfill orchestration across the universe
- [ ] Resume from interruption
- [ ] Progress reporting (this takes hours)

---

### E03-S04 · Data quality validation
`P0` `Phase 1` `🟠` `TEST` · **1.5 days** · deps: E03-S01

> As a developer, I want stored data validated, so that silent corruption is
> caught before it reaches analysis.

**Tasks**
- [ ] Gap detection (missing sessions, missing bars within a session)
- [ ] OHLC coherence check across the whole store
- [ ] Volume sanity (zero-volume bars flagged)
- [ ] Price continuity (unexplained jumps beyond circuit limits)
- [ ] Report generated after every sync

**Acceptance**
- A deliberately corrupted row is reported by the next validation run

---

### E03-S05 · Multi-timeframe aggregation from stored data
`P0` `Phase 2` `🟠` `FEAT` · **1 day** · deps: E03-S01

> As the pre-market job, I need higher timeframes derived from daily data, so
> that weekly and monthly analysis is available without separate downloads.

**Tasks**
- [ ] Aggregate daily → weekly with correct session boundaries
- [ ] Handle partial weeks at period edges
- [ ] Verify aggregation against broker-supplied weekly bars

---

### E03-S06 · Tick archival to Parquet
`P2` `Phase 6` `🟢` `OPS` · **0.5 day** · deps: E05-S01

> As a developer, I want raw ticks archived, so that the replay harness can
> reproduce a session exactly.

---
---

# EPIC 04 — INDIA HAZARD LISTS

*Phase 1 · 7 stories · 6 days · **Easy to get wrong, hard to notice***

> These are the India-specific exclusions with no US equivalent. An algo that
> ignores them places orders that get rejected, or worse, incurs penalties.
> Build them early and eyeball the output for two weeks before anything depends
> on them.

### E04-S01 · ASM/GSM surveillance list fetcher
`P0` `Phase 1` `🔴` `FEAT` · **1 day** · deps: E01-S02

> As a risk-aware trader, I want surveillance-listed stocks excluded, so that I
> never trade a name carrying 100% margin or reduced circuit bands.

**Tasks**
- [ ] Fetch ASM (short-term and long-term) lists
- [ ] Fetch GSM list with stage
- [ ] Upsert into `instrument_daily_status`
- [ ] Alert on newly-added names currently held
- [ ] Handle source-format changes without silent failure

**Acceptance**
- A stock added to ASM overnight is excluded from today's universe
- 🔴 A fetch failure blocks the trading day rather than proceeding blind

---

### E04-S02 · T2T (Trade-to-Trade) list
`P0` `Phase 1` `🔴` `FEAT` · **0.5 day** · deps: E01-S02

> As a trader, I want T2T stocks excluded absolutely, so that I never place an
> intraday order that becomes an unintended delivery obligation.

**Tasks**
- [ ] Fetch the T2T segment list
- [ ] Mark `is_t2t` in daily status
- [ ] Hard filter — not configurable (config validation already enforces this)

**Acceptance**
- 🔴 No T2T symbol can reach the watchlist under any configuration

---

### E04-S03 · F&O ban list
`P0` `Phase 1` `🔴` `FEAT` · **0.5 day** · deps: E01-S02

> As a trader, I want ban-period stocks flagged, so that I avoid a penalty of
> 1% of position value (min ₹5,000, max ₹1,00,000).

**Tasks**
- [ ] Fetch the daily ban list
- [ ] Mark `is_fno_ban`
- [ ] Exclude from F&O trading; flag (not exclude) for equity

---

### E04-S04 · Circuit bands and price limits
`P0` `Phase 1` `🟠` `FEAT` · **1 day** · deps: E01-S02

> As a trader, I want per-stock circuit bands known, so that narrow-band stocks
> are excluded and orders never target an unreachable price.

**Tasks**
- [ ] Fetch band percentages per symbol
- [ ] Compute upper/lower circuit prices from previous close
- [ ] Filter by `min_circuit_band_pct`
- [ ] Reject orders outside band at validation time

---

### E04-S05 · CAS classification
`P0` `Phase 1` `🔴` `FEAT` · **1 day** · deps: E01-S02

> As a position manager, I need to know which stocks are in CAS scope, so that
> each position uses the correct square-off deadline.

**Tasks**
- [ ] Determine CAS-scope (Category I / F&O) symbols
- [ ] Mark `is_cas_stock`
- [ ] Wire into `MarketCalendar.squareoff_deadline`
- [ ] Alert on classification changes

**Acceptance**
- 🔴 A CAS stock's deadline is 15:10, a non-CAS stock's is 15:20, per position

---

### E04-S06 · Earnings and corporate action calendar
`P1` `Phase 1` `🟠` `FEAT` · **1 day** · deps: E01-S02

> As a trader, I want earnings-day stocks excluded, so that a technical thesis
> is not invalidated by a binary event.

**Tasks**
- [x] Fetch results calendar - board meetings from NSE's daily PR file (`bm`)
- [x] Fetch dividend/split/bonus announcements - the same file's `bc`, written
  to `corporate_action` on the eve of each ex-date, factors recomputed
- [x] Mark `has_earnings_today` - every active instrument, complete window only
- [x] Configurable exclusion window (before/after) -
  `universe.hard_filters.earnings_sessions_before` / `_after`

**Acceptance**
- 🔴 A corporate action is recorded on the eve of its ex-date and not before
  (MCX's 1:5 split, ex 2 Jan 2026, from 1 Jan's file), its earlier bars
  rescaled in the same transaction
- 🔴 A revised ex-date comes from the eve file (AJMERA, ex 14 Jan 2026 -
  never the 15 Jan an older file still listed)
- 🔴 A bonus of preference shares is never an equity bonus (TVSHLTD,
  "SCH AGMT-BONUS NCRPS 1:1", 3 Sep 2026)
- 🔴 `has_earnings_today` is read from every file NSE wrote in the window -
  the Budget Sunday's too - and written for every active instrument only from
  a complete window; otherwise it stays unknown
- An action a ratio cannot model, or that cannot be read, is named and never
  written
- 🔴 A file is read for a trade date only if NSE wrote it after its session
  ended and before that date opened - online and offline alike, so a re-run
  from the archive answers exactly as the run that filled it (SIT-015)

**As built (10 Dec 2026):** `premarket/corporate_events.py`,
`scripts/sync_corporate_events.py`. Market cap from the same file's `mcap`
member is **E04-S12**; NSE's move to `nseindia.in` is **E04-S13**. The archive
keeps each file's Last-Modified beside it (`.written`): NSE rewrote 1 Jun
2026's file on 2 Jun and 15 Jun's on 17 Jun, so 2 and 16 Jun's actions and
2, 16 and 17 Jun's earnings flags are refused by name, never read from a file
written after the day opened.

---

### E04-S07 · NSE holiday calendar — complete it
`P0` `Phase 1` `🔴` `OPS` · **1 day** · deps: none · **carried debt**

> As a system, I need the complete NSE holiday list, so that I do not treat a
> market holiday as a trading day.

**Tasks**
- [ ] Transcribe the full NSE holiday circular into `nse_holidays.yaml`
- [ ] Set `verified_against_nse_circular: true`
- [ ] Decide Diwali Muhurat session policy (default: stand down)
- [ ] Annual refresh reminder documented in the runbook
- [ ] Consider automated fetch with manual verification

**Acceptance**
- 🔴 `make doctor` reports the calendar as verified
- Every holiday in the circular is excluded by `is_trading_day`

---

### E04-S12 · Market cap from NSE's PR file
`P1` `Phase 1` `🟠` `FEAT` · **1 day** · deps: E04-S06 · raised 10 Dec 2026

> As a system, I want each stock's market cap, so that `min_market_cap_cr`
> filters on a number the exchange published instead of on nothing.

The PR zip E04-S06 already fetches and archives carries an `mcap` member
(NSE's market capitalisation per security, that session). Nothing reads it,
and `universe.hard_filters.min_market_cap_cr` binds on nothing until it does.

**Tasks**
- [x] Parse `mcap` by column name, strictly, from the archived PR files
- [x] Store it per instrument per session (a column or table - decide)
- [x] Hand it to the hard-filter stage (E07-S02) - the filter is E07-S02's;
  it reads `market_cap_rs` (rupees) against `min_market_cap_cr` (crores)
  (done 14 Dec 2026: `market_cap_rs >= min_market_cap_cr x 10^7`)

**Acceptance**
- 🔴 A stock with no published market cap is unknown and refused, never 0
- The figure is NSE's own, never issue size x close
- A member that is not NSE's whole list refuses the day's market cap, and
  only the market cap

**As built (11 Dec 2026):** `premarket/corporate_events.py` reads the eve
file's `mcap` member into `instrument_daily_status.market_cap_rs`
(NUMERIC(18,2), rupees; migration `b8d5e2f4a9c1`), for each active instrument
it prices. Unknown is NULL, and a CHECK refuses zero or below, so "no market
cap" cannot be stored as one. Issue size x close differs from NSE's figure by
more than ten paise on a third of 2026's rows. The member must carry NSE's
exact header, every row dated the session, at least 1,000 rows, and each
category adding up to NSE's own total lines within a paisa a row; otherwise
the day's market cap is REFUSED and its actions and earnings are not.

---

### E04-S13 · NSE's archive host is moving to nseindia.in
`P1` `Phase 1` `🟠` `OPS` · **0.5 day** · deps: none · raised 10 Dec 2026

> As a system, I want every NSE fetcher to follow the exchange's own host, so
> that a retired domain does not stop every morning sync at once.

`www.nseindia.com` answers 301 to `www.nseindia.in` (checked 10 Dec 2026),
and NSE's archive index lists `nsearchives.nseindia.in`. The `.com` archive
still serves every file, and every premarket fetcher pins it as its only
origin.

**Tasks**
- [ ] Verify which host serves each fetcher's files, with matching bytes
- [ ] Move each origin pin (or allow both) without widening it past NSE
- [ ] `scripts/check_data_reachability.py` checks the host each fetcher uses

**Acceptance**
- 🔴 Every fetcher still refuses any origin that is not NSE's

---
---

# EPIC 05 — MARKET DATA INGESTION

*Phase 1 · 8 stories · 10 days*

### E05-S01 · WebSocket client with reconnection
`P0` `Phase 1` `🟠` `FEAT` · **2 days** · deps: E02-S03

> As a system, I want a resilient tick stream, so that a dropped connection does
> not silently stop the market data flow.

**Tasks**
- [ ] KiteTicker integration with async bridging
- [ ] Subscribe/unsubscribe for the day's watchlist
- [ ] Exponential backoff reconnection
- [ ] **On reconnect: mark indicator state STALE**, do not resume silently
- [ ] Heartbeat monitoring with staleness detection
- [ ] Rebuild the in-progress bar from a REST snapshot after a gap

**Acceptance**
- A 5-minute forced disconnect recovers and flags the gap
- 🟠 Indicators are marked stale rather than computing across the hole

---

### E05-S02 · Tick validation
`P0` `Phase 1` `🟠` `FEAT` · **1 day** · deps: E05-S01

> As a data pipeline, I want malformed ticks rejected at the edge, so that
> nothing downstream has to defend against them.

**Tasks**
- [ ] Reject null/zero/negative price
- [ ] Reject negative volume
- [ ] Reject timestamp outside ±5s of local clock (broker clock skew)
- [ ] Metric per rejection reason
- [ ] Log rejections — a cluster indicates a feed problem

---

### E05-S03 · Deduplication
`P0` `Phase 1` `🟠` `FEAT` · **0.5 day** · deps: E05-S02

> As a data pipeline, I want duplicate ticks dropped, so that WebSocket replay
> after a reconnect does not double-count volume.

**Tasks**
- [ ] Bounded LRU per symbol on (symbol, exchange_ts, ltp, volume)
- [ ] Size-capped to bound memory
- [ ] Metric for duplicates dropped

---

### E05-S04 · Outlier filtering
`P0` `Phase 1` `🔴` `FEAT` · **1 day** · deps: E05-S03

> As an analyst, I want bad prints rejected, so that one erroneous tick does not
> permanently corrupt an EMA.

**Tasks**
- [ ] Reject if move exceeds `max(5 × ATR%, 2%)`
- [ ] Cross-check against circuit limits — a price outside them is impossible
- [ ] Log rather than silently drop
- [ ] Alert on a cluster of rejections for one symbol

**Acceptance**
- 🔴 A single injected bad print does not change any indicator value

---

### E05-S05 · Normalisation
`P0` `Phase 1` `🟠` `FEAT` · **0.5 day** · deps: E05-S04

> As a developer, I want broker payloads converted to canonical types at the
> boundary, so that no broker-specific shape leaks downstream.

**Tasks**
- [ ] Kite payload → `Tick` model
- [ ] All timestamps → UTC
- [ ] All prices → `Decimal`

---

### E05-S06 · Bar builder with session alignment
`P0` `Phase 1` `🔴` `FEAT` · **2 days** · deps: E05-S05

> As an analyst, I want bars aligned to the session start, so that a 15-minute
> bar runs 09:15–09:30 and indicators are not silently offset.

**Tasks**
- [ ] In-progress bar per (symbol, timeframe)
- [ ] Boundary detection via `MarketCalendar.bar_open_time`
- [ ] Seal and publish on boundary crossing
- [ ] Emit in-progress updates with `is_final=False`
- [ ] Cascade 1m → 5m → 15m → 1h within the builder

**Acceptance**
- 🔴 Bar boundaries match the calendar exactly across a full session
- Consumers can distinguish final from in-progress bars

---

### E05-S07 · Synthetic bar handling
`P0` `Phase 1` `🟠` `FEAT` · **0.5 day** · deps: E05-S06

> As an analyst, I want no-trade intervals marked, so that indicators do not
> treat a data gap as a price move.

**Tasks**
- [ ] Carry-forward bar when no trades occur
- [ ] Flag `synthetic=True`
- [ ] Indicator engine skips or handles synthetics explicitly

---

### E05-S08 · Quote state publishing
`P0` `Phase 1` `🟢` `FEAT` · **0.5 day** · deps: E05-S05

> As the dashboard and risk engine, I need current quotes, so that P&L and
> spread checks use live prices.

**Tasks**
- [ ] Write `state:quote:{symbol}` on each tick
- [ ] Include bid/ask for spread checks
- [ ] Publish to `stream:ticks` for archival

---
---

# EPIC 06 — TECHNICAL ANALYSIS ENGINE

*Phase 2 · 8 stories · 12 days*

### E06-S01 · Incremental indicator framework
`P0` `Phase 2` `🔴` `FEAT` · **2 days** · deps: E05-S06

> As a system, I want indicators updated in O(1) per bar, so that adding symbols
> does not degrade latency.

**Tasks**
- [ ] `Indicator` protocol: `update(bar) -> value`, `warm_up(bars)`, `is_ready`
- [ ] TA-Lib streaming API wrapper
- [ ] `IndicatorSet` per (symbol, timeframe)
- [ ] State serialisation to Redis
- [ ] Restore state on restart without full re-warm-up

**Acceptance**
- 🔴 Incremental values match batch computation to 4 decimal places
- 200 symbols × 6 timeframes update in < 50ms total

---

### E06-S02 · Core indicator implementations
`P0` `Phase 2` `🟠` `FEAT` · **2 days** · deps: E06-S01

**Tasks**
- [ ] EMA (20, 50, 200), SMA
- [ ] RSI(14)
- [ ] MACD with signal and histogram
- [ ] ATR(14) — **critical, drives position sizing**
- [ ] Bollinger Bands
- [ ] VWAP (session-anchored)
- [ ] Volume ratio vs 20-period average
- [x] ADX (E06-S02, 3 Dec 2026: with +DI and -DI, matched to TA-Lib)

**Acceptance**
- Every indicator verified against a reference implementation on the same data

---

### E06-S03 · Warm-up orchestration
`P0` `Phase 2` `🔴` `FEAT` · **1.5 days** · deps: E06-S01, E03-S01

> As a trader, I want indicators seeded from history before trading, so that a
> 200-EMA is never computed from 3 bars.

**Tasks**
- [ ] Load lookback from TimescaleDB at session start
- [ ] Parallel warm-up in `ProcessPoolExecutor`
- [ ] `is_ready` false until the longest-period indicator has enough data
- [ ] Report warm-up completion per symbol
- [ ] Block trading until the watchlist is warm

**Acceptance**
- 🔴 A symbol with insufficient history is excluded, not traded on bad values

---

### E06-S04 · Multi-timeframe snapshot assembly
`P0` `Phase 2` `🟠` `FEAT` · **1 day** · deps: E06-S02

**Tasks**
- [ ] Assemble `MultiTimeframeSnapshot` from per-timeframe state
- [ ] `all_ready` gate
- [ ] Publish to Redis for `signal-engine` to read without IPC

---

### E06-S05 · Support/resistance and pivot detection
`P0` `Phase 2` `🟠` `FEAT` · **2 days** · deps: E06-S02

> As a strategy, I need structural levels, so that stops can be placed at points
> that invalidate the thesis rather than at arbitrary distances.

**Tasks**
- [ ] Classic pivot points (P, R1-R3, S1-S3)
- [ ] Prior-day high/low/close
- [ ] Swing high/low detection
- [ ] Level clustering (nearby levels merge)
- [ ] Level strength scoring by touch count

---

### E06-S06 · Opening range computation
`P0` `Phase 2` `🔴` `FEAT` · **1 day** · deps: E06-S02

> As the primary strategy, I need the 09:15–09:30 range, so that breakouts can
> be detected against a well-defined reference.

**Tasks**
- [ ] Track high/low from 09:15 to 09:30
- [ ] Seal at 09:30 and publish
- [ ] Compute range as % of price
- [ ] Handle the gap-open case

**Acceptance**
- 🔴 Range is sealed exactly at 09:30 and never mutates afterwards

---

### E06-S07 · Relative strength calculation
`P0` `Phase 2` `🟠` `FEAT` · **1.5 days** · deps: E06-S02

> As a scorer, I need stock-vs-sector and sector-vs-index strength, so that
> leaders in leading sectors rank higher.

**Tasks**
- [ ] Sector index mapping per symbol
- [ ] Rolling relative performance
- [ ] Sector-vs-Nifty ranking
- [ ] Normalise to a 0–1 score

---

### E06-S08 · Chart and candlestick patterns
`P2` `Phase 6` `🟢` `FEAT` · **1 day** · deps: E06-S02

Flags, triangles, double tops/bottoms; TA-Lib candlestick recognition.

---
---

# EPIC 07 — UNIVERSE & SCORING

*Phase 2 · 6 stories · 7 days*

### E07-S01 · Base universe loading
`P0` `Phase 2` `🟢` `FEAT` · **0.5 day** · deps: E02-S06

**Tasks**
- [ ] Load Nifty 50/100/200/500 constituents
- [ ] F&O universe
- [ ] Custom symbol list support
- [ ] Handle index reconstitution

---

### E07-S02 · Hard filter pipeline
`P0` `Phase 2` `🔴` `FEAT` · **1.5 days** · deps: E04 (all), E07-S01

> As a trader, I want structurally untradeable stocks removed before scoring, so
> that no ineligible name can reach an order.

*Dependencies corrected 14 Dec 2026:* the build dependencies are the producers
of the facts it reads - E04-S01..S06, E04-S12 and E07-S01, all QA-Success.
E04-S10 (ESM, insolvency) is runtime wiring: its columns do not exist, and
`STATUS_READ`/`STATUS_NOT_READ` fail a test until a new status column is read
by a filter or named as not one. E04-S07, S09, S11 and S13 are not inputs.

**Tasks**
- [x] Apply all 10 filters in order (cheapest first) - every one evaluated for
  every stock and every failure recorded; the order is the funnel's and the
  reasons', never a short-circuit (`premarket/hard_filters.py`)
- [x] Record which filter excluded each symbol - `universe_filter`, every
  filter with its reason; `scripts/filter_universe.py --why SYMBOL`
- [x] **Live preview**: how many survive each filter today - the funnel the
  command prints, the spread PENDING until the pre-open (E11-S07)
- [x] Alert if the surviving universe is implausibly small - fewer than a
  quarter of the base universe: ALERT, exit 1, the verdicts still stored

**Acceptance**
- 🔴 Every filter in config is applied; none can be silently skipped
- The exclusion reason for any symbol is queryable

---

### E07-S03 · Tradeability score components
`P0` `Phase 2` `🟠` `FEAT` · **2 days** · deps: E06-S04, E06-S07

**Tasks**
- [ ] Multi-timeframe trend alignment (25%)
- [ ] Relative strength (20%)
- [ ] Volatility fitness — scored as a *band*, not more-is-better (15%)
- [ ] Volume expansion (15%)
- [ ] Level proximity (15%)
- [ ] Catalyst/news (10%) — stub until E08
- [ ] Weighted composite, 0–100

**Acceptance**
- Weights come from config and are verified to sum to 1.0
- Each component is independently unit-tested

---

### E07-S04 · Ranking and shortlisting
`P0` `Phase 2` `🟢` `FEAT` · **0.5 day** · deps: E07-S03

**Tasks**
- [ ] Rank surviving universe by score
- [ ] Take top N (`shortlist_size`)
- [ ] Tie-breaking rule (deterministic)

---

### E07-S05 · Score explainability
`P0` `Phase 2` `🟠` `FEAT` · **1 day** · deps: E07-S03

> As a trader, I want to see why a stock scored what it did, so that a bare
> number is not unaccountable.

**Tasks**
- [x] Persist per-component contributions (the points in `score_breakdown`, summing to the score; E11-S08 writes the row)
- [ ] Render breakdown in the UI and briefing (the words exist - `premarket/explain.py`; the plan view is E17-S06, the briefing E19-S02)
- [x] Explain rank changes day over day (`compare`, `describe`)

---

### E07-S06 · Universe validation report
`P1` `Phase 2` `🟢` `TEST` · **1.5 days** · deps: E07-S04

> As a developer, I want to compare the ranked watchlist against what actually
> moved, so that the scoring model can be tuned on evidence.

**Tasks**
- [ ] Daily: capture the ranked list
- [ ] EOD: compare against realised ranges and volumes
- [ ] Hit-rate metric: how often did top-10 names actually move?
- [ ] Report over rolling 20 sessions

---

### E07-S08 · Level-shift exclusion filter
`P0` `Phase 3` `🟠` `FEAT` · **1 day** · deps: E03-S04, E07-S02, E11-S03

> As a trader, I want a stock whose adjusted history moved beyond its band with
> no recorded corporate action kept out of the universe until the move is
> explained or accepted, so that no score is built on a series that may be
> wrong.

*Raised 16 Dec 2026 from E11-S03. The data sync names a level shift (E03-S04's
check) the morning after the session it happened in, and never again; the move
then sits in every 20- and 50-session window the score reads. 91 in 2026's
history: real moves beyond the 25% bound (POLICYBZR's 36% fall) and actions the
PR file cannot model (demergers, rights issues). E11-S03 carries such a stock,
named and alerted; nothing trades from the universe before the scoring stage
(E11-S09), which depends on this.*

**Tasks**
- [ ] An eleventh hard filter, `exclude_level_shift` (`universe.hard_filters`,
  on by default), with its migration (`universe_filter`'s CHECKs list the
  filter names)
- [ ] Excluded while an unexplained shift sits in the longest window the score
  reads, not only on the morning after it
- [ ] Resolved by recording the action (the factors then explain it) or by an
  operator accepting the move, recorded with who and why
- [ ] `scripts/filter_universe.py` and the 06:30 stage read the same fact

**Acceptance**
- A stock with an unexplained shift in the window is excluded, the shift's
  session in its reason, on every day the window holds it - and readmitted the
  day an action explains it or an operator accepts it

---
---

# EPIC 08 — NEWS INTELLIGENCE

*Phase 3 · 9 stories · 12 days*

### E08-S01 · News source integration
`P1` `Phase 3` `🟠` `FEAT` · **1.5 days** · deps: E01-S02

**Tasks**
- [ ] Allowlisted provider clients
- [ ] Polling on `news.refresh_interval_min`
- [ ] Per-source timeout and failure isolation
- [ ] Raw article persistence for audit

**Acceptance**
- A dead source degrades its contribution, never fails the refresh

---

### E08-S02 · Near-duplicate detection and clustering
`P1` `Phase 3` `🟠` `FEAT` · **1.5 days** · deps: E08-S01

> As an analyst, I want syndicated copies of the same story grouped, so that one
> event carried by six outlets is not counted six times.

**Tasks**
- [ ] Similarity-based clustering
- [ ] `cluster_id` assignment
- [ ] Cluster size feeds salience (positively) and novelty (inversely)

---

### E08-S03 · Prompt injection sanitisation 🔴
`P0` `Phase 3` `🔴` `SEC` · **2 days** · deps: E08-S01

> As a security-conscious operator, I want news content sanitised before it
> reaches any prompt, so that an attacker publishing crafted content cannot
> steer trading decisions.

**Tasks**
- [ ] Strip/escape XML-ish tags and role markers
- [ ] Detect instruction-injection phrases ("ignore previous", "system:")
- [ ] Strip bidirectional Unicode overrides and zero-width characters
- [ ] Length truncation
- [ ] Set `injection_flagged` and **exclude flagged articles from scoring**
- [ ] Metric per source — a rising rate is a source to drop
- [ ] Adversarial test corpus (see E22-S06)

**Acceptance**
- 🔴 Every payload in the adversarial corpus is neutralised
- Flagged articles are visible in the admin UI

---

### E08-S04 · Entity resolution
`P1` `Phase 3` `🟠` `FEAT` · **1 day** · deps: E08-S02

**Tasks**
- [ ] Article → ticker(s) mapping
- [ ] Sector and macro classification
- [ ] Ambiguity handling (company names that are common words)

---

### E08-S05 · AI news triage
`P1` `Phase 3` `🔴` `FEAT` · **1.5 days** · deps: E08-S03, E10-S01

> As a system, I want structured extraction from each article, so that only
> bounded fields propagate downstream.

**Tasks**
- [ ] Haiku call with `NewsSignal` structured output
- [ ] Event type, polarity, magnitude, certainty, horizon, scope
- [ ] Batch articles to control cost
- [ ] Handle refusals and schema failures by skipping the article

**Acceptance**
- 🔴 No free-form field from news reaches any downstream prompt

---

### E08-S06 · Novelty scoring
`P1` `Phase 3` `🟠` `FEAT` · **1.5 days** · deps: E08-S05

> As an analyst, I want new information distinguished from echo, so that the
> tenth repetition of a story does not score like the first.

**Tasks**
- [ ] Rolling 30-day news history per symbol
- [ ] Semantic similarity to recent articles
- [ ] Event-type rarity for this symbol
- [ ] Polarity surprise vs prior tone
- [ ] Inverse cluster size
- [ ] Weighted novelty score

---

### E08-S07 · Time decay by event class
`P1` `Phase 3` `🟠` `FEAT` · **0.5 day** · deps: E08-S05

**Tasks**
- [ ] Exponential decay using per-class half-lives from `NewsEventType`
- [ ] Decay measured in *trading* days, not calendar days
- [ ] Verify a weekend does not over-decay

---

### E08-S08 · Composite score assembly
`P1` `Phase 3` `🟠` `FEAT` · **1.5 days** · deps: E08-S06, E08-S07

**Tasks**
- [ ] Salience: log cluster size × source credibility × corroboration
- [ ] Contribution = polarity × magnitude × certainty × novelty × salience × decay
- [ ] **Three separate scores** — NewsScore (firm), SectorScore, MacroScore
- [ ] Clamp to [-1, +1]
- [ ] Stale pipeline → score 0, never last-known-value

**Acceptance**
- Scores are never blended into one number
- A stale pipeline is visibly stale, not silently old

---

### E08-S09 · News UI surface
`P1` `Phase 4` `🟢` `FEAT` · **1 day** · deps: E08-S08, E17-S05

Show today's articles and decayed older contributions on symbol detail.

---
---

# EPIC 09 — MACRO CONTEXT

*Phase 3 · 8 stories · 8 days*

### E09-S01 · GIFT Nifty gap prediction
`P1` `Phase 3` `🟠` `FEAT` · **1 day**

> As a trader, I want the expected opening gap, so that the pre-market plan
> accounts for where the market will actually open.

**Tasks**
- [ ] Fetch GIFT Nifty at ~09:00
- [ ] Compute premium/discount vs previous Nifty close
- [ ] **Direction only** — magnitude is unreliable

---

### E09-S02 · India VIX ingestion
`P1` `Phase 3` `🟢` `FEAT` · **0.5 day**

Current level, 30-day percentile, direction. Feeds regime and sizing.

---

### E09-S03 · FII/DII flow data
`P1` `Phase 3` `🟢` `FEAT` · **1 day**

Daily cash and F&O net figures; rolling 3-day trend.

---

### E09-S04 · Sector rotation ranking
`P1` `Phase 3` `🟠` `FEAT` · **1.5 days**

**Tasks**
- [ ] Fetch 24+ NSE sectoral indices
- [ ] **EOD/multi-day strength, not intraday** — intraday ranks are noise
- [ ] Relative strength vs Nifty
- [ ] Breadth per sector

---

### E09-S05 · Economic calendar and event blackout
`P1` `Phase 3` `🔴` `FEAT` · **1.5 days**

> As a risk-aware trader, I want to stand down around scheduled volatility
> events, so that a technical thesis is not run over by an RBI announcement.

**Tasks**
- [ ] Fetch RBI policy, CPI, GDP, budget dates
- [ ] Blackout windows from config
- [ ] Union Budget full-day halt
- [ ] Block new entries during blackout

**Acceptance**
- 🔴 No entry is placed inside a configured blackout window

---

### E09-S06 · Market regime classification
`P1` `Phase 3` `🟠` `FEAT` · **1.5 days** · deps: E09-S02, E09-S04

**Tasks**
- [ ] Rule-based classifier: VIX + index trend + breadth + flows
- [ ] Output: RISK_ON / RISK_OFF / HIGH_VOL / LOW_VOL / TRENDING / RANGEBOUND
- [ ] Hysteresis to prevent flapping
- [ ] Log regime changes

---

### E09-S07 · MarketContext assembly with staleness
`P1` `Phase 3` `🔴` `FEAT` · **1 day** · deps: E09-S01..S06

> As a consumer, I want every macro field to carry its own age, so that I cannot
> read stale data without knowing.

**Tasks**
- [ ] Concurrent collection with per-collector timeout
- [ ] `FieldWithStaleness[T]` wrapper — value plus `as_of` plus `is_stale`
- [ ] Failed collector → `None` + flag, never an exception
- [ ] `degraded_fields` list on the context
- [ ] Cache in Redis with TTL

**Acceptance**
- 🔴 A dead collector produces a usable context with an explicit gap

---

### E09-S08 · Intermarket signals
`P2` `Phase 6` `🟢` `FEAT` · **1 day**

USD/INR and crude effects on sector expectations.

---
---

# EPIC 10 — AI LAYER

*Phase 3 · 8 stories · 10 days*

### E10-S01 · Anthropic client wrapper
`P0` `Phase 3` `🔴` `FEAT` · **1.5 days**

**Tasks**
- [ ] Async client with per-tier model selection
- [ ] Timeout per tier from config
- [ ] Retry with backoff on transient errors
- [ ] **Check `stop_reason` before reading `content`**
- [ ] Structured request/response logging with token counts

**Acceptance**
- 🔴 A refusal never crashes the caller

---

### E10-S02 · Prompt template system with caching
`P0` `Phase 3` `🔴` `FEAT` · **2 days** · deps: E10-S01

> As a cost-conscious operator, I want prompts structured for cache hits, so
> that repeated calls do not pay full price.

**Tasks**
- [ ] Three-layer structure: frozen system / daily context / volatile per-call
- [ ] `cache_control` breakpoints at the right boundaries
- [ ] Versioned templates in `ai/prompts/`
- [ ] **No timestamps, UUIDs, or unsorted dicts in the cached prefix**
- [ ] Assert prompt determinism in tests

**Acceptance**
- 🔴 `cache_read_input_tokens` > 0 on the second identical-prefix call
- Alert if the cache hit rate drops below threshold

---

### E10-S03 · Structured output schemas
`P0` `Phase 3` `🔴` `FEAT` · **1 day** · deps: E10-S01

**Tasks**
- [ ] `AIReview`, `DailyThesis`, `Playbook`, `NewsSignal` Pydantic models
- [ ] Schemas passed to `AIClient.call` (not `messages.parse()`, which reads the
  content before `stop_reason`: E10-S01)
- [ ] Schema validation failure → skip, log raw response
- [ ] No `temperature`/`top_p` (rejected by current models)

---

### E10-S04 · Token budget and cost control
`P0` `Phase 3` `🔴` `FEAT` · **1 day** · deps: E10-S01

**Tasks**
- [ ] Redis counter for daily token spend
- [ ] Alert at `alert_at_pct`
- [ ] **Hard stop at 100% → no new entries; open positions still managed; alert** (corrected 16 Nov 2026, audit AI-002 - "keep trading" was an unreviewed order)
- [ ] Per-tier cost attribution
- [ ] Daily cost report

**Acceptance**
- 🔴 Budget exhaustion degrades capability; it never halts risk management

---

### E10-S05 · In-session AI review
`P0` `Phase 4` `🔴` `FEAT` · **1.5 days** · deps: E10-S02, E10-S03

**Tasks**
- [ ] Render trigger + MTF snapshot + market context into the volatile layer
- [ ] Sonnet call with `AIReview` output
- [ ] Timeout → **skip trade** (fail closed)
- [ ] Bounded concurrency via semaphore
- [ ] Full request/response to audit log

---

### E10-S06 · Response caching for backtest
`P1` `Phase 5` `🟠` `FEAT` · **1.5 days** · deps: E10-S01

> As a backtester, I want historical AI outputs replayed rather than re-called,
> so that backtests are deterministic and free.

**Tasks**
- [ ] Cache keyed by prompt hash
- [ ] Replay mode reads cache, never calls the API
- [ ] Cache-miss policy in replay: fail loudly, do not silently call

---

### E10-S07 · Refusal handling and fallback
`P1` `Phase 4` `🔴` `SEC` · **1 day** · deps: E10-S01

**Tasks**
- [ ] Detect `stop_reason == "refusal"` with category
- [ ] Log and skip the trade
- [ ] Alert if refusals cluster (may indicate a prompt problem)

---

### E10-S08 · Model tier routing and evaluation
`P2` `Phase 6` `🟢` `FEAT` · **0.5 day**

A/B a cheaper tier for in-session review and compare decision quality.

---
---

# EPIC 11 — PRE-MARKET ENGINE

*Phase 3 · 8 stories · 10 days · **The centrepiece***

### E11-S01 · Pipeline orchestration with checkpointing
`P0` `Phase 3` `🔴` `FEAT` · **2 days** · deps: E01-S02

> As an operator, I want the pre-market pipeline to resume from where it failed,
> so that a crash at 08:50 does not mean recomputing three hours of work with
> 25 minutes until the open.

**Tasks**
- [x] Stage abstraction with per-stage deadline (`premarket/pipeline.py` `StageSpec`)
- [x] Checkpoint each stage output keyed by (date, stage) (`premarket_checkpoint`)
- [x] Resume from the last completed stage (reused while its inputs' digest matches)
- [x] Overall deadline: hard stop at 09:12 (absolute; no deadline after it)
- [x] Alert on stage overrun (an `AlertSink`; Telegram is E19's)

**Acceptance**
- 🔴 Killing the job mid-pipeline and restarting resumes correctly
- The plan is published by 09:12 or the day is flagged degraded

---

### E11-S02 · Data sync stage (05:30)
`P0` `Phase 3` `🟠` `FEAT` · **0.5 day** · deps: E02-S06, E03-S01, E03-S04, E04-S01..S06, E04-S12, E06-S07, E11-S01

> As the operator, I want every source the morning reads synced and checked at
> 05:30, so that no later stage builds on yesterday's data without saying so.

*Dependencies corrected 15 Dec 2026 (R2) from "E03-S01, E04 (all)": the
build dependencies are the producers the stage runs - all QA-Success. E04-S07
(2027's holidays) is runtime: a trade date the calendar does not cover is
refused by every sync, and so fails the stage. The instrument master needs a
broker session (B5, E02-S01): the stage runs it when it is given one.*

**Tasks**
- [x] `premarket/data_sync.py` `DataSyncStage` for trade date T, in order: the
  instrument master (when a broker session is given), the previous session's
  bhavcopy, T's corporate actions, earnings flags and market caps, the stored
  bars of that session checked, the session's index values, and T's
  surveillance and T2T, F&O ban, price bands and CAS flags
- [x] Every source runs even when one fails; the stage then FAILS naming every
  source that did not store - the run stops, nothing later starts
- [x] The output records each source's outcome and counts; level shifts and held
  positions under surveillance are named for the stages after it
- [x] `build_data_sync` composes the real syncs over one session factory and the
  archives the commands use; `data_sync_spec` is the required `StageSpec`

**Acceptance**
- 🟠 Run through the pipeline for T, the stage completes only when every
  source stored T's rows (the previous session's bars and index values for
  those two) and the stored bars check clean; a source MISSING, REFUSED or
  raising, or a bar-check error, fails it with each such source named, and
  no later stage runs
- A re-run after a failure is safe: the same rows, nothing doubled, and a
  source repaired in between is then stored

---

### E11-S03 · Universe construction stage (06:30)
`P0` `Phase 3` `🟠` `FEAT` · **0.5 day** · deps: E07-S01, E07-S02, E07-S07, E11-S01, E11-S02

> As the operator, I want the day's universe built at 06:30 from the morning's
> data - the base list resolved, its sectors current, every hard filter applied
> and every verdict stored - so that scoring starts from stocks the system can
> trade, and a wrong list stops the day instead of quietly shrinking it.

*Dependencies corrected 16 Dec 2026 (R2) from "E07-S02": the stage composes the
base universe (E07-S01), the sector sync (E07-S07) and the hard filters
(E07-S02) as a pipeline stage (E11-S01) after the data sync, whose output it
reads (E11-S02) - all QA-Success. A base of `fno` needs the broker's NFO list,
which needs a broker session (B5, E02-S01): without one the stage refuses.*

*Split 16 Dec 2026: excluding a stock whose adjusted history moved beyond its
band with no recorded action is its own story, E07-S08 (an eleventh filter,
a migration, and an exclusion that lasts while the move sits in the windows the
score reads). This stage names each such stock in the base and alerts; nothing
trades from the universe before the scoring stage (E11-S09), which now depends
on E07-S08.*

**Tasks**
- [x] `premarket/universe_stage.py` `UniverseStage` for trade date T: the
  configured base universe resolved against the instrument master, compared
  with the last universe the stage built (same base), the sectors synced from
  the Nifty 500 file (one download when the base is the Nifty 500), every hard
  filter applied and each verdict stored, replacing T's
- [x] A base that does not load, a reconstitution no index makes, a store gap or
  a day the filters cannot judge fails the stage before it writes the verdicts:
  the day stops
- [x] Fewer survivors than the floor, a sector file refused (the stored sectors
  stand) and a base stock whose history shifted are alerted, and the stage
  completes
- [x] `PremarketRunRepository.latest_output(stage, before=T)`: the last
  completed output of a stage before T
- [x] `build_universe_stage` composes the real readers over one session factory;
  `universe_spec` is the required `StageSpec` (finished by 07:30)

**Acceptance**
- 🟠 Run through the pipeline after the data sync for T, the stage stores a
  verdict for every base stock the master holds and outputs the survivors, the
  funnel, the base list and the reconstitution against the last universe; a
  base the source cannot serve, a churn over `max(4, 20%)` against yesterday's
  list for the same base, a store gap, or base `fno` with no broker session
  fails it, and no verdict for T is written
- Implausibly few survivors, a refused sector file and a level-shifted base
  stock each send one ATTENTION alert and the stage completes; a re-run gives
  the same verdicts and output

---

### E11-S04 · Multi-timeframe analysis stage (07:30)
`P0` `Phase 3` `🟠` `FEAT` · **2 days** · deps: E06-S03

> As the heaviest compute of the day, this must complete in 45 minutes across
> the eligible universe.

**Tasks**
- [ ] `ProcessPoolExecutor` fan-out across symbol slices
- [ ] Weekly/daily/hourly indicator computation from stored history
- [ ] Serialise snapshots back to the parent
- [ ] Progress reporting
- [ ] Graceful degradation if a symbol's history is insufficient

**Acceptance**
- 200 symbols × 3 timeframes complete in < 30 minutes

---

### E11-S05 · News and macro sweep stage (08:15)
`P0` `Phase 3` `🟠` `FEAT` · **0.5 day** · deps: E08-S08, E09-S07 *(narrowed 17 Dec 2026 from "E08, E09": the whole-epic form pulled the news UI page and intermarket signals into the must-have set - QA-E23-13)*

---

### E11-S06 · AI deep synthesis stage (08:45) ⭐
`P0` `Phase 3` `🔴` `FEAT` · **2 days** · deps: E10-S02, E11-S04

> As a trader, I want a written market thesis and per-stock playbooks before the
> open, so that the session is execution of a plan rather than analysis under
> pressure.

**Tasks**
- [ ] Assemble shortlist + MTF features + news + macro + journal into the prompt
- [ ] Opus call with `DailyThesis` + `Playbook[]` structured output
- [ ] Thesis: regime, bias, key levels, **invalidation conditions**
- [ ] Playbook per candidate: setup, why, confirms, invalidates, direction
- [ ] AI may veto or re-rank within the shortlist
- [ ] Persist with token usage and latency
- [ ] **Deadline 09:00 → proceed score-only, mark `ai_unavailable`**

**Acceptance**
- 🔴 A timeout produces a valid score-only plan, not a missing plan
- Every candidate's playbook is traceable to its inputs

---

### E11-S07 · Pre-open gap adjustment (09:02)
`P0` `Phase 3` `🔴` `FEAT` · **1.5 days** · deps: E11-S06 (E09-S01 dropped, owner 23 Dec 2026, review OQ-19)

> As a trader, I want the plan re-ranked with actual opening prices, so that a
> stock that gapped past its entry is not traded on a stale thesis.

**Tasks**
- [ ] Read pre-open equilibrium prices
- [ ] Compute per-stock gap vs previous close
- [ ] **Invalidate** if gap exceeds `invalidate_if_gap_exceeds_pct`
- [ ] Promote gap-and-go candidates
- [ ] Keep invalidated candidates visible with reason

**Acceptance**
- 🔴 A candidate that gapped past its entry cannot be traded on the old plan

---

### E11-S08 · Plan lock and briefing delivery (09:12)
`P0` `Phase 3` `🔴` `FEAT` · **1 day** · deps: E11-S07, E19-S02

**Tasks**
- [ ] Freeze the plan — immutable for the session
- [ ] Record config hash with the plan
- [ ] Persist to DB and Redis
- [ ] Verify broker auth, margin, connectivity
- [ ] Deliver briefing to Telegram by 09:13

**Acceptance**
- 🔴 The plan cannot be modified after lock
- Briefing arrives before 09:15 on 20 consecutive sessions

---
---

# EPIC 12 — STRATEGY ENGINE

*Phase 5 · 12 stories · 18 days · **Build the gauntlet before generation***

### E12-S01 · Strategy registry and persistence
`P0` `Phase 5` `🟠` `FEAT` · **1.5 days** · deps: E01-S01

**Tasks**
- [ ] Persist `StrategyDocument` to the `strategy` table
- [ ] Load and compile on startup
- [ ] Version and lineage tracking
- [ ] Content-hash deduplication

---

### E12-S02 · Lifecycle state machine
`P0` `Phase 5` `🔴` `FEAT` · **1.5 days** · deps: E12-S01

**Tasks**
- [x] Implement the state machine from STRATEGY_ENGINE §4 (`strategy/lifecycle.py`; the database holds the same transitions)
- [x] Gate conditions per transition (shadow evidence waits for E12-S09; the paper record and degradation came with E12-S10)
- [x] **Human approval required for ACTIVE — not overridable** (the database since RSK-007; the machine checks it first)
- [x] State change audit trail (`strategy_state_change`, written by the database)
- [x] Illegal transitions rejected, for every writer

**Acceptance**
- 🔴 No code path promotes a strategy to ACTIVE without a recorded human approval

---

### E12-S03 · Backtest harness
`P0` `Phase 5` `🔴` `FEAT` · **3 days** · deps: E06-S04, E10-S06

> As a developer, I want backtests that execute the *production* strategy code
> against recorded snapshots, so that there is no reimplementation gap where
> backtest/live divergence hides.

**Tasks**
- [ ] Replay `MultiTimeframeSnapshot` sequences from history
- [ ] Execute the real `Strategy.evaluate`
- [ ] Simulate fills with realistic slippage
- [ ] **Full India cost model**: brokerage, STT, GST, exchange, stamp duty
- [ ] Respect square-off deadlines and hazard exclusions
- [ ] Equity curve, trade list, statistics

**Acceptance**
- 🔴 The same strategy code runs in backtest and live
- Costs match a real contract note on a sample trade

---

### E12-S04 · Trial registry
`P0` `Phase 5` `🔴` `SEC` · **1 day** · deps: E01-S01

> As a statistician, I want every backtest counted forever, so that overfitting
> corrections have an honest denominator.

**Tasks**
- [ ] Write a row for every gauntlet run, pass or fail
- [ ] **Parameter sweeps count individually**
- [ ] Content-hash deduplication of identical re-runs
- [ ] Effective trial count query for DSR
- [ ] Append-only DB role

**Acceptance**
- 🔴 Deleting a trial row is impossible with the application's DB role
- Testing one strategy at 20 settings records 20 trials

---

### E12-S05 · Gauntlet G1–G4 (structural)
`P0` `Phase 5` `🔴` `FEAT` · **1.5 days** · deps: E12-S03

Hypothesis present · compiles · minimum 100 trades · realistic costs applied.

---

### E12-S06 · Gauntlet G5 — purged/embargoed walk-forward
`P0` `Phase 5` `🔴` `FEAT` · **2.5 days** · deps: E12-S03

> As a statistician, I want CPCV with purging and embargo, so that label leakage
> does not make a bad strategy look good.

**Tasks**
- [ ] Combinatorial purged cross-validation splitter
- [ ] Purge training samples whose label windows overlap the test set
- [ ] Embargo period after each test block
- [ ] Per-fold performance consistency check

**Acceptance**
- 🔴 A deliberately leaky strategy is caught by purging

---

### E12-S07 · Gauntlet G6/G7 — DSR and PBO
`P0` `Phase 5` `🔴` `FEAT` · **2.5 days** · deps: E12-S04, E12-S06

> As a statistician, I want Sharpe deflated for the number of trials and the
> probability of overfitting computed, so that a lucky backtest cannot reach
> live capital.

**Tasks**
- [ ] Deflated Sharpe Ratio using the trial count, sample length, skew, kurtosis
- [ ] PBO via combinatorially symmetric cross-validation
- [ ] Reject on DSR confidence < 0.95 or PBO > 0.5
- [ ] Persist both with the trial count used

**Acceptance**
- 🔴 A strategy fitted to noise fails at least one of these
- Verified against a known-random strategy (should fail) and a known-real edge

---

### E12-S08 · Gauntlet G8–G12
`P1` `Phase 5` `🔴` `FEAT` · **2 days** · deps: E12-S07

Regime coverage · locked holdout (read once) · correlation to active ·
parameter sensitivity (±20%) · India tradability.

---

### E12-S09 · Shadow mode
`P0` `Phase 5` `🟠` `FEAT` · **1.5 days** · deps: E12-S02, E13-S01

> As a validator, I want strategies to record what they *would* have done, so
> that failures a backtest cannot show — signals at untradeable prices — surface
> before any capital is involved.

**Tasks**
- [ ] Evaluate SHADOW strategies in the live loop
- [ ] Record to `shadow_signal`, place no orders
- [ ] EOD: evaluate hypothetical outcomes
- [ ] Live-vs-backtest agreement metric
- [ ] Promotion gate at ≥ 20 sessions, ≥ 80% agreement

---

### E12-S10 · Degradation monitoring and auto-retirement
`P0` `Phase 5` `🔴` `FEAT` · **1.5 days** · deps: E12-S02

> As a trader, I want a decaying strategy demoted without asking me, so that a
> losing streak does not persist through inattention.

**Tasks**
- [x] Rolling window performance vs validated expectation (`strategy/degradation.py`: the last 30 live trades, net R, against the latest validation run)
- [x] Triggers: Sharpe ratio, consecutive losses, drawdown, win rate - regime absence waits for E09 (Applicability already refuses entries)
- [x] ACTIVE → DEGRADED (50% size) automatically (`strategy/monitor.py`, through `LifecycleMachine`)
- [x] DEGRADED → RETIRED after continued decay (15 trades since the demotion); 30 clean trades restore it
- [x] `vs_backtest_ratio` tracked daily (`strategy_performance`)
- [x] Alert on every demotion (and every retirement, restoration, refusal and failure - after the commit)

**Acceptance**
- 🔴 Demotion is automatic; promotion is never automatic - the monitor makes no move toward live capital it does not already hold, and restores DEGRADED only on its own verdict
- 🔴 A live strategy the monitor cannot judge (no baseline, an unpriceable trade) is never left at full size

---

### E12-S11 · AI strategy generation — journal mode
`P2` `Phase 9` `🔴` `FEAT` · **2.5 days** · deps: E12-S07, E12-S10

> As a trader, I want the AI to propose strategies from my own trade history, so
> that the system learns from what actually happened rather than from patterns
> in a price series.

**Tasks**
- [ ] Assemble journal summary: setups, regimes, confidence, outcomes, R-multiples
- [ ] **Hypothesis-first protocol**: AI states mechanism BEFORE seeing results
- [ ] Freeze hypothesis to DB before the gauntlet runs
- [ ] Emit `StrategyDocument` in the DSL — never code
- [ ] Weekly cadence, max 5 proposals
- [ ] Every proposal enters the gauntlet like any other

**Acceptance**
- 🔴 The AI cannot bypass any gauntlet check
- 🔴 A proposal without a substantive hypothesis is rejected at parse time

---

### E12-S12 · AI strategy generation — observation mode
`P2` `Phase 9` `🔴` `FEAT` · **2 days** · deps: E12-S11

Market-behaviour summary → strategy proposals. Same constraints as S11.

---
---

# EPIC 13 — SIGNAL ENGINE

*Phase 4 · 6 stories · 8 days*

### E13-S01 · Strategy evaluation loop
`P0` `Phase 4` `🔴` `FEAT` · **2 days** · deps: E06-S04, E12-S01

**Tasks**
- [ ] Consume final bars from the stream
- [ ] Filter to the day's plan symbols
- [ ] Gate on `all_ready`
- [ ] Evaluate runnable strategies (regime-filtered)
- [ ] Route by strategy state: ACTIVE → full path, PAPER → paper, SHADOW → record

**Acceptance**
- 🔴 A symbol not in today's plan is never evaluated
- 🔴 A strategy in SHADOW state never produces an order

---

### E13-S02 · Regime-aware strategy selection
`P0` `Phase 4` `🟠` `FEAT` · **1 day** · deps: E09-S06, E13-S01

Only evaluate strategies whose `applicability.regimes` includes the current regime.

---

### E13-S03 · AI review integration
`P0` `Phase 4` `🔴` `FEAT` · **1.5 days** · deps: E10-S05, E13-S01

**Tasks**
- [ ] Call AI review only for triggers that fired
- [ ] Confidence gate: below `min_to_act` → reject with reason
- [ ] Verdict gate: VETO → reject with reason
- [ ] Timeout → skip
- [ ] Every decision to the audit log

---

### E13-S04 · Recommendation emission
`P0` `Phase 4` `🔴` `FEAT` · **1 day** · deps: E13-S03

**Tasks**
- [ ] Build `Recommendation` from trigger + review
- [ ] Publish to `stream:signals`
- [ ] Correlation ID threading

**Acceptance**
- 🔴 `Recommendation` carries no sizing information (enforced by the type)

---

### E13-S05 · Concurrency guards
`P0` `Phase 4` `🔴` `FEAT` · **1 day** · deps: E01-S03, E13-S01

**Tasks**
- [ ] `lock:symbol:{symbol}` before emitting
- [ ] Prevent two strategies double-entering the same symbol
- [ ] Lock TTL so a crash cannot deadlock

---

### E13-S06 · Thesis invalidation monitoring
`P2` `Phase 6` `🟠` `FEAT` · **1.5 days** · deps: E11-S06

AI flags when the day's premise has broken; system stops new entries.

---
---

# EPIC 14 — RISK ENGINE 🔴

*Phase 5 · 9 stories · 14 days · **Highest-risk epic. 100% coverage required.***

### E14-S01 · Risk check framework
`P0` `Phase 5` `🔴` `FEAT` · **1.5 days** · deps: E00-S02

> Dependency corrected 25 Aug 2026. It read `E13-S04` (Recommendation
> emission), which taken literally chained the deterministic risk engine
> behind the entire AI layer. This story needs the `Recommendation` *type*,
> not the thing that emits it.

**Tasks**
- [ ] Ordered, fail-fast check pipeline
- [ ] Each check returns pass/fail with a `RejectReason`
- [ ] Every evaluation to the audit log
- [ ] `signals_rejected_total{check}` metric

**Acceptance**
- 🔴 No order path bypasses the pipeline
- Any rejection is explainable from the audit log

---

### E14-S02 · Pre-condition checks (1–4)
`P0` `Phase 5` `🔴` `FEAT` · **1 day** · deps: E14-S01

Kill switch · health gate · trading window · no-trade window.

**Tasks**
- [ ] `check_kill_switch` (C8) — reads `ctx.kill_switch_active`; E14-S09 owns
      the switch itself, so this check cannot clear what it tests
- [ ] `check_health_gate` — any unhealthy service rejects, detail names which
- [ ] `check_trading_window` — `MarketCalendar.is_market_open(ctx.now)`
- [ ] `check_no_trade_window` — `config.execution.no_trade_windows`
- [ ] A factory building the four in order, closing over calendar and config

**Acceptance**
- 🔴 AC1 An active kill switch rejects with `KILL_SWITCH_ACTIVE`, and does so
  **first** — no later check runs
- 🔴 AC2 Any unhealthy service rejects with `HEALTH_GATE_FAILED`, detail names it
- AC3 Outside continuous trading — weekend, holiday, pre-open, post-close —
  rejects with `OUTSIDE_TRADING_WINDOW`
- AC4 Inside a configured `no_trade_window`, rejects with `NO_TRADE_WINDOW` and
  the detail names **which** window matched
- AC5 **(control)** A normal mid-session moment, switch off and all services
  healthy, passes all four. Without this, four checks that rejected everything
  would satisfy AC1–AC4 perfectly
- AC6 Registration order is kill_switch, health_gate, trading_window,
  no_trade_window — cheapest and most absolute first
- AC7 An uncovered holiday year makes the calendar **raise**, which the
  framework turns into a rejection rather than a pass (fail closed)

> The trading window and the no-trade windows both describe "when not to
> trade" and overlap at the open. They are split on **source**, not time:
> `trading_window` asks the calendar whether the market is open at all;
> `no_trade_window` asks config whether we are choosing to sit a period out.
> Overlap is then harmless, and the two rejections mean different things to
> an operator.

---

### E14-S03 · Symbol eligibility checks (5–7)
`P0` `Phase 5` `🔴` `FEAT` · **1 day** · deps: E14-S01

Symbol tradable (re-verified at order time) · slot available · not already held.

> Dependency corrected 2 Sep 2026. It read `E14-S01, E04`, which blocks the
> whole story behind an epic of data fetchers. Every value these three checks
> read is already on `RiskContext`. E04 is what *populates* check 5's input in
> production — runtime wiring, not a build dependency. Building the check
> first is also the safer order: with eligibility unknown it fails closed, so
> until E04 exists the system refuses unverified symbols rather than trading
> blind.

**Tasks**
- [ ] `check_symbol_tradable` — reads `ctx.symbol_restrictions`; UNKNOWN rejects
- [ ] `check_slot_available` — `ctx.slots_available > 0`
- [ ] `check_symbol_not_already_held` — `ctx.holds()`, either direction
- [ ] `build_eligibility_checks` + `ELIGIBILITY_ORDER`, after the pre-conditions

**Acceptance**
- 🔴 AC1 Any blocking restriction rejects with `SYMBOL_NOT_TRADABLE`, and the
  detail **names** the restrictions
- 🔴 AC2 Eligibility never established **rejects**. "Not checked" must never
  read as "no restrictions" — fail closed
- AC3 A symbol checked and found clean passes
- 🔴 AC4 No free slot rejects with `NO_SLOT_AVAILABLE`; the detail gives
  used/total, because contention and misconfiguration need different responses
- 🔴 AC5 A symbol already held rejects with `ALREADY_HOLDING` regardless of the
  direction held — a reversal is not an entry
- AC6 **(control)** A clean symbol, a free slot and a flat book pass all three
- AC7 Order is symbol_tradable, slot_available, symbol_not_already_held, and
  the set runs **after** the four pre-conditions

> **The contract E04 must meet.** `ctx.symbol_restrictions` carries only what
> BLOCKS trading. Which surveillance flags qualify is E04's decision, made
> where the data is — a risk check should not have to encode NSE's
> surveillance rules to read a flag. Three states: `None` never checked
> (reject), `()` checked and clean, non-empty blocked.

---

### E14-S04 · Portfolio exposure checks (8–10)
`P0` `Phase 5` `🔴` `FEAT` · **2 days** · deps: E14-S01

> **Sector is the primary control, correlation the secondary one.** Four PSU
> banks can show only *moderate* pairwise correlation and still be one bet, so
> a correlation guard alone would let them through.
>
> **Window and frequency, answered 2 Sep 2026:** Pearson correlation of daily
> log returns over 60 trading sessions, recomputed pre-market and never
> intraday. Daily rather than intraday because a correlation estimated from
> high-frequency samples of two separately-traded names is biased *toward
> zero* — their prints are not synchronous — which would understate exactly
> the linkage this guard exists to catch. 60 sessions is a judgement, not a
> derived fact: shorter flaps, longer misses regime change.
>
> **These checks cannot make the caps binding** — they run before sizing, so
> they cannot know the candidate's notional, and §5.7's sizing formula has no
> sector or net-directional clamp. See **E14-S10**.

**Tasks**
- [ ] Correlation guard — reject N correlated names
- [ ] Rolling correlation matrix over the watchlist
- [ ] Sector exposure cap
- [ ] Net directional exposure cap

**Acceptance**
- 🔴 Four PSU banks cannot occupy four slots

---

### E14-S05 · Loss limit checks (11–12)
`P0` `Phase 5` `🔴` `FEAT` · **1 day** · deps: E14-S01

> **A pure predicate over the live figures un-halts itself**, and §8.1 forbids
> that: *"HALTED is terminal for the day and is only exited by explicit
> operator action. There is no automatic un-halt."* A daily loss limit trips
> precisely when losing positions are open; one closing at a profit lifts
> `realised_pnl_today` back over the threshold. `consecutive_losses` is worse
> — one winning close resets it to zero.
>
> So each check rejects if **either** the live figure breaches **or** a latch
> is set. Neither half alone is enough: the live figure auto-un-halts, and the
> latch has a window before it is written. This story READS the latches;
> setting them is **E14-S09**, exactly as check 1 reads `kill_switch_active`.
>
> Scoped to **new entries** (§1136, §1373) — a loss limit that also blocked
> square-off would strand losing positions overnight.

**Acceptance**
- 🔴 A realised loss at or beyond `max_daily_loss_pct` of capital rejects
- 🔴 A **profit** of the same magnitude does not. A sign inversion would halt
  on good days and trade freely on bad ones
- 🔴 A breached day does not resume when losses partly recover
- 🔴 `consecutive_losses` at the limit rejects
- 🔴 The streak halt does not clear when a win resets the counter to zero
- **(control)** A flat or profitable day with no streak passes both
- The threshold uses **configured** capital, so 3% is the same rupees at 15:00
  as at 09:20

Daily loss limit → halt · consecutive loss limit → halt.

---

### E14-S06 · Margin and timing checks (13–14)
`P0` `Phase 5` `🔴` `FEAT` · **1 day** · deps: E02-S07

> **Staleness is E02-S07's job, not this check's.** `margin_for_sizing()`
> raises on a snapshot older than its TTL, closing the
> time-of-check/time-of-use gap — margin falls after every fill, so a stale
> reading can authorise a position the account cannot carry. By the time a
> number reaches `RiskContext.available_margin` it is **fresh or absent**;
> this check rejects absent. Re-implementing the TTL here would give two
> places to disagree about how old is too old.
>
> **Check 13 runs before sizing**, so it cannot verify margin for "the
> intended position" — there is no quantity yet. It refuses when margin is
> unknown, or will not cover a single share. Unlike the sector caps, the
> proportional limit is *not* missing: §5.7's formula already clamps on
> `available_margin / margin_per_share`, so E14-S07 completes it.
>
> **New config: `risk.min_minutes_to_squareoff` (30).** Not the same as
> `exit_buffer_minutes`, which is already subtracted when the deadline is
> computed. And not redundant with the 15:00 blackout: a CAS name's deadline
> is 15:05, so at 14:59 — inside the tradable window — six minutes remain.
> 30 is a judgement (two bars of the slowest supported interval), recorded as
> an assumption rather than presented as derived.

**Acceptance**
- 🔴 Margin that is **unknown** rejects — as a fault, not a business rejection
- 🔴 Margin below the cost of one share rejects with `INSUFFICIENT_MARGIN`
- 🔴 An unknown `margin_per_share` rejects; affordability is a ratio
- 🔴 A non-positive `margin_per_share` is refused at **construction** — the
  sizer divides by it, so zero is a crash and negative is a negative quantity
- 🔴 Less runway than configured rejects with `TOO_CLOSE_TO_SQUAREOFF`
- 🔴 A deadline already **passed** rejects
- **(control)** Known margin, an affordable share and ample runway pass both
- Order is margin then timing, per §5.7, running last

> **This story completes the fourteen.** `all_check_ids()` is the full list,
> derived from the group constants so it cannot drift. A real pipeline trigger
> clears all fourteen — and is still refused, because there is no sizer.

**Tasks**
- [ ] Live broker margin sufficient for the intended position
- [ ] Enough runway before the per-stock square-off deadline

---

### E14-S07 · ATR-based position sizing
`P0` `Phase 5` `🔴` `FEAT` · **2.5 days** · deps: E14-S06

> **Floor, never nearest — and it is what makes the risk bound true.**
> `raw_qty = risk_amount / stop_distance`, so any `quantity <= raw_qty` gives
> `quantity × stop_distance <= risk_amount`. Rounding to nearest breaks that
> on every round-up, by up to one lot's worth of stop distance, and the breach
> is invisible: the position looks ordinary and the audit records a risk
> figure that is simply wrong.
>
> **The stop is computed here, not taken from the Recommendation.**
> `suggested_stop` exists and is deliberately not an input — invariant 1 says
> the executable stop is computed downstream of the AI boundary, and a
> Recommendation whose suggested stop drove the quantity would be carrying a
> sizing field under another name.
>
> **Tick rounding stays with the order gateway**, and that was verified rather
> than assumed: `round_to_tick` rounds a BUY down and a SELL up, so a long's
> stop (a SELL) moves *up* toward entry and a short's (a BUY) moves *down*.
> Submission-time rounding only ever *reduces* realised risk, so the bound
> survives it.
>
> **At the configured defaults a high-priced name is bound by the position cap,
> not the risk budget.** 20% of 500,000 buys 83 shares at 1,200, while the risk
> budget would allow 246. So it risks *less* than the configured 1% — safe, and
> explainable only because `binding_constraint` says which limit it was.

**Acceptance**
- 🔴 **Property**: realised risk never exceeds `risk_pct`, for any generated
  capital, risk percentage, volatility, price or lot size
- 🔴 **Property**: quantity always floors to a whole lot, never to nearest
- 🔴 A zero quantity **rejects**, and not as a margin problem when the account
  has plenty — `POSITION_TOO_SMALL` carries the non-margin case
- 🔴 Unknown ATR rejects; a non-positive ATR is unrepresentable
- 🔴 The stop is ATR-derived and sits on the losing side of entry
- Each clamp names itself: `risk_budget`, `position_cap`, `slot_cap`,
  `margin_cap`, `lot_rounding`
- **(control)** An ordinary candidate produces a real position. A sizer that
  always returned 0 would satisfy both properties perfectly

> **This story closes the chain.** A Trigger from real ticks now clears all
> fourteen checks and becomes an **approved** decision with a quantity and an
> executable stop. It unblocks **E14-S10**.

> As a trader, I want position size derived from volatility and risk budget, so
> that every trade risks the same rupee amount regardless of the stock's price.

**Tasks**
- [ ] `risk_amount = capital × risk_pct`
- [ ] `stop_distance = ATR × multiplier`
- [ ] `raw_qty = risk_amount / stop_distance`
- [ ] Apply clamps: position cap, slot cap, margin cap
- [ ] Round down to lot size
- [ ] **Record which clamp bound the result**
- [ ] Reject if quantity rounds to zero

**Acceptance**
- 🔴 Property test: risk never exceeds `risk_pct` for ANY generated input
- 🔴 A surprisingly small position is explainable from the binding constraint

---

### E14-S08 · Slot management
`P0` `Phase 5` `🔴` `FEAT` · **1.5 days** · deps: E01-S03

**Tasks**
- [ ] Slot allocation with Redis lock + TTL
- [ ] Priority queue when signals exceed free slots (score, then expectancy)
- [ ] Slot recycling on position close
- [ ] Leak detection: slot count vs actual positions

**Acceptance**
- 🔴 Concurrent signals cannot over-allocate slots

---

### E14-S09 · Kill switch
`P0` `Phase 5` `🔴` `SEC` · **1.5 days** · deps: E14-S01

**Tasks**
- [ ] Manual trigger via Telegram and dashboard
- [ ] Auto-triggers: loss limit, broker disconnect, stale feed, AI unavailable, margin shortfall, unknown position
- [ ] **Semantics: halts new entries and cancels pending; does NOT auto-liquidate**
- [ ] Separate explicit command to close positions
- [ ] Requires human action to un-halt

**Acceptance**
- 🔴 Triggered from a phone in under 10 seconds
- 🔴 Open positions are not blindly market-closed

---
---

### E14-S10 · Sizer clamps to exposure headroom
`P0` `Phase 5` `🔴` `FEAT` · **0.5 days** · deps: E14-S04, E14-S07

> Raised 2 Sep 2026 while building E14-S04, which found the gap.
> `max_sector_exposure_pct` (40) and `max_net_directional_exposure_pct` (60)
> are configured and **enforced by nothing**. The risk checks run before
> sizing, so they can only refuse a book already at a cap; the sizer clamps on
> position value, slot capital and broker margin, and not on these.

**Tasks**
- [ ] Sector headroom joins the sizing clamp set
- [ ] Net-directional headroom joins the sizing clamp set
- [ ] `binding_constraint` records which of them bound

**Acceptance**
- 🔴 A position sized into a sector at 35% of capital, cap 40%, is clamped so
  the resulting book is at or below 40% — not merely allowed because 35 < 40
- 🔴 The same for net directional exposure
- `binding_constraint` names the clamp, so a small position is explainable
- **(control)** A position with ample headroom is unaffected by either clamp

---

# EPIC 15 — EXECUTION & POSITIONS 🔴

*Phase 5 · 11 stories · 16 days*

### E15-S01 · Order gateway
`P0` `Phase 5` `🔴` `FEAT` · **2 days** · deps: E02-S04, E14-S07

**Tasks**
- [ ] Build `OrderRequest` from `RiskDecision`
- [x] Attach market protection (and `algo_id` when configured — not applicable
      below the registration threshold; see B1)
- [ ] Round prices to tick size
- [ ] Single-threaded serialised submission
- [ ] Rate limiter integration

---

### E15-S02 · Idempotency
`P0` `Phase 5` `🔴` `SEC` · **1 day** · deps: E15-S01

**Tasks**
- [x] `client_order_id = sha256(correlation|symbol|side|intent|date)[:32]` —
      delivered in E15-S01; a story cannot depend on a later one for a field
      its own output requires
- [x] Persist before submission — TX1 writes `SUBMITTING` with a null broker id
- [x] On ambiguous failure: **query by client_order_id, never retry**

**Acceptance**
- [x] 🔴 Chaos test: timeout + reconnect produces exactly one order —
      `tests/unit/test_gateway.py::TestTheChaosScenario`, and again at session
      scale as SIT-15
- [x] 🔴 The intent is recorded before the broker is called, and *not* recorded
      for an order that is never sent
- [x] 🔴 The same decision twice is one broker call
- [x] An unrecordable order never reaches the broker; an unrecordable *outcome*
      never reports a live order as failed

---

### E15-S03 · Order state machine ✅ **DELIVERED 10 Sep 2026**

`execution/order_state.py`. One frozen, read-only transition table checked at
import for exhaustiveness and for agreement with `OrderStatus.is_terminal`;
`assert_legal` refuses anything outside it, naming both states. Wired into the
gateway's resume path, which previously inspected only `broker_order_id` and
would have adopted a `REJECTED` or `CANCELLED` row as though a submission were
still in flight.

**The integration seam found four missing transitions** (QA-E15-07) and the
STRIDE tampering question found the table was mutable at runtime despite its
`Final` annotation (QA-E15-08). Mutation: 15 injected, 14 killed.

`P0` `Phase 5` `🔴` `FEAT` · **1.5 days** · deps: E15-S01

Full lifecycle per LOW_LEVEL_ARCHITECTURE §8.2 with illegal transitions rejected.

---

### E15-S04 · Protective stop attachment
`P0` `Phase 5` `🔴` `FEAT` · **1.5 days** · deps: E15-S03

> As a trader, I want a stop placed immediately after entry fill, so that no
> position is ever naked.

**Tasks**
- [x] Place stop on entry fill confirmation — SL-M, opposite side, full
      quantity, at the position's `stop_price`. *(The fill-confirmation
      TRIGGER is E15-S05; this is the action it will call.)*
- [x] **If stop placement fails → close position at market immediately**
- [x] Verify stop is live before considering the position established —
      and the emergency exit is verified the same way
- [x] Alert on any stop failure — CRITICAL log + two counters.
      *(Alert TRANSPORT is E14-S12, which needs credentials.)*
- [x] **Added:** if the emergency exit also fails, arm
      `HaltReason.NAKED_POSITION`

**Acceptance**
- [x] 🔴 A position without a live stop cannot persist for more than one cycle
      — the synchronous half is `ProtectiveStop.attach`; the per-cycle half is
      `ProtectiveStop.is_protected`, which **E15-S09 must call** and which
      catches the asynchronous rejection this story's build concern names

---

### E15-S05 · Position manager 🔴
`P0` `Phase 5` `🔴` `FEAT` · **2 days** · deps: E15-S04

> As a trader, I want the system to know exactly what it is holding — opened
> only from a real fill, protected before it counts as held, and priced
> continuously — so that every other safety mechanism is reasoning about the
> actual book rather than the one it intended to have.

**The story arrived with four tasks, no user story and no acceptance criteria
at all**, on a safety-critical item. Phase 1 wrote them; the task list was also
missing the fill-confirmation trigger, which E15-S04 had recorded as belonging
here and is the most important thing the story delivers.

**Tasks**
- [x] Confirm a fill: how much filled, at what price, and refuse to call
      anything else a fill — gating on `filled_quantity`, never status
- [x] **The fill-confirmation trigger that calls `ProtectiveStop.attach`**
      *(inherited from E15-S04; was absent from the task list)*
- [x] Track open positions with live P&L
- [x] MFE/MAE tracking for the journal — including **persisting** them, which
      nothing did: the columns existed since the first migration with no
      writer and no reader
- [x] R-multiple computation *(largely delivered by E14-S07 on the model)*
- [x] Position state in Redis for fast reads
- [x] Confirm the **fill** of an emergency exit *(E15-S04 proves the exit is
      live, not that it filled)*
- [x] **Added:** a fill that lands through its own approved stop is exited at
      market and never becomes a position
- [x] **Added (SIT-004):** opening is idempotent — a replayed fill raises
      `PositionAlreadyHeldError` rather than reaching the unique index

**Acceptance**
- [x] 🔴 A position is opened for the quantity that **filled** at the price it
      filled, never the quantity ordered
- [x] 🔴 Nothing enters the book as protected without a verified live stop —
      the protected variant is constructible only from an `EstablishedPosition`
- [x] 🔴 A position whose stop could not be established stays tracked until its
      exit is confirmed **filled**
- [x] MFE and MAE are the running extremes of unrealised P&L and survive a
      round trip through Redis and through Postgres *(property-tested)*
- [x] 🔴 A position rebuilt from the database is **never** presumed protected —
      `restore()` yields `UnverifiedPosition` and there is no path from a row
      to the protected type. **E15-S09's loop is what resolves it.**

---

### E15-S06 · Square-off timer 🔴
`P0` `Phase 5` `🔴` `FEAT` · **1.5 days** · deps: E15-S05, E04-S05

> As a trader, I want every intraday position closed on my schedule, so that the
> broker never force-closes at an arbitrary price.

**Tasks**
- [ ] Compute per-stock deadline at position open
- [ ] Store in `timer:squareoff` sorted set
- [ ] Single polling loop for all positions
- [ ] Market order with protection at deadline
- [ ] Alert if a position remains after its deadline

**Acceptance**
- 🔴 Property test: our deadline always precedes the broker's, every stock class
- 🔴 No position survives its deadline in a full-session replay

---

### E15-S07 · Exit precedence
`P0` `Phase 5` `🔴` `FEAT` · **1 day** · deps: E15-S06

Order: kill switch → deadline → stop → target → trailing → thesis invalidation → manual.

---

### E15-S08 · Trailing stops and partial exits
`P1` `Phase 6` `🟠` `FEAT` · **1.5 days** · deps: E15-S05

Activate trailing after N R; partial booking at configured levels.

---

### E15-S09 · Reconciliation loop 🔴
`P0` `Phase 5` `🔴` `SEC` · **2 days** · deps: E15-S03

> As an operator, I want local state continuously compared against the broker's,
> so that drift is detected rather than discovered.

The story had one acceptance criterion and ten recorded constraints; Phase 1
turned them into nine falsifiable criteria. Chosen ahead of E15-S06, whose
dependency E04-S05 is still New.

**Tasks**
- [x] Every 30s during market hours, plus on every reconnect
- [x] Diff orders and positions
- [x] **Broker state wins** — through the state machine, consulting `filled_quantity`
- [x] `RECONCILIATION_DRIFT` audit event per difference
- [x] **Unknown position → kill switch + P0 alert immediately** — alert separate
      from the halt
- [x] Every booked position checked for a live stop every cycle; restored
      positions resolved from the broker
- [x] `SUBMITTING` rows queried; absent past a grace window → `SUBMIT_FAILED`
- [x] `fetch_positions` given an honest type; adapter conformance now type-checked
- [x] **Added (REC-001):** a key on two broker orders halts (`DUPLICATE_ORDER`)
      and the holding is not traded

**Acceptance**
- [x] 🔴 An unknown position arms the kill switch in the cycle that first sees it
- [x] 🔴 A fill racing the two broker reads never produces a false halt
- [x] 🔴 Every booked position is checked every cycle; unprotected → exited
- [x] 🔴 An `UnverifiedPosition` is promoted only on the broker's confirmation
- [x] 🔴 Broker status goes through the state machine; a refusal is recorded once
- [x] `SUBMITTING` past the grace window → `SUBMIT_FAILED`
- [x] 🔴 Our fill with no book entry is exited *(every fill, until E15-S12)*
- [x] Every drift fits `decision_log`'s columns, proved against the real table
- [x] A failed read is never acted on; three in a row halt

---

### E15-S10 · Paper trading mode
`P0` `Phase 5` `🔴` `FEAT` · **1.5 days** · deps: E15-S01

> As a validator, I want paper trading to use the identical code path, so that
> what I validate is what will run live.

**Tasks**
- [ ] Simulated broker with realistic fills, rejections, partial fills
- [ ] Same risk engine, same order gateway, same position manager
- [ ] Only the adapter differs
- [ ] Simulated slippage and costs

**Acceptance**
- 🔴 Switching paper→live changes exactly one dependency injection

---

### E15-S11 · EOD reconciliation and journal
`P0` `Phase 5` `🟠` `FEAT` · **1 day** · deps: E15-S09

Final reconciliation, journal entries with setup/regime/outcome attribution,
daily statistics.

---

### E15-S12 · Book fills from reconciliation 🔴
`P0` `Phase 5` `🔴` `FEAT` · **1.5 days** · deps: E15-S09, E15-S05

> As a trader, I want a fill the reconciliation loop observes to become a
> protected position in the book, so that the system can hold a position at
> all — until this exists, every fill is exited as unprotected.

*Raised by E15-S09's business analysis.* `open_from_fill` needs the approved
sizing, slot and CAS flag, and the `orders` table carries none of them.

**Tasks**
- [x] Carry the approved sizing, slot and CAS flag from submission to fill —
      `EntryPlan`, registered with the position manager (in memory, by design)
- [x] Entry observed finished with a fill → `PositionManager.open_from_fill`,
      under OUR identity, before the unbooked-exit step
- [x] Stop observed `FILLED` → `confirm_exit(reason=STOP)`; emergency exit →
      `UNPROTECTED`
- [x] After a restart, a fill with no recorded sizing is exited, not guessed
- [x] **Added:** a working partial entry is frozen (remainder cancelled) first
- [x] **Added:** `OrderGateway.cancel`, the only path to a cancel
- [x] **Added (QA-E15-23, CRITICAL):** only a *working* exit covers a holding;
      what cannot be exited halts

**Acceptance**
- [x] 🔴 A finished entry fill with a plan becomes a `ProtectedPosition` in the
      same cycle
- [x] 🔴 A stopped-out position leaves the book with `exit_reason=STOP` and its P&L
- [x] 🔴 A fill whose sizing is unknown is exited rather than booked on a guess
- [x] 🔴 A working partial entry is frozen before it is booked or exited
- [x] 🔴 A holding that cannot be exited under the day's key halts
- [x] A doubted correlation is never booked; a replayed booking is normal

**Constraint:** booking must run **before** E15-S09's unbooked-holding step in
the same cycle, or a fresh fill is exited before it could be protected.

---

### E15-S13 · Execution service: from signal to protected position 🔴
`P0` `Phase 5` `🔴` `FEAT` · **2 days** · deps: E15-S12, E15-S09, E14-S07

> As a trader, I want the execution service to take an approved signal all the
> way to a protected position and keep watching it, so that the mechanisms built
> separately in E15 actually run together.

*Raised by E15-S12.* S04, S05, S09 and S12 each delivered a mechanism and
deliberately left its caller; this story is the caller. Until it exists nothing
registers an `EntryPlan` when an entry is sent, so in production every fill is
still exited as unprotected.

**Tasks**
- [ ] Consume `Recommendation`s from `stream:signals`; evaluate with the real risk engine
- [ ] Allocate the slot, submit the entry, register its `EntryPlan` as it is sent
- [ ] Run the reconciliation loop every 30 s and on reconnect
- [ ] Restore the book on start-up before the first cycle
- [ ] Supply the CAS flag from `instrument_daily_status` (E04-S05)

**Acceptance**
- 🔴 An approved signal becomes a `ProtectedPosition` through the running service
- 🔴 A signal the risk engine rejects places nothing
- 🔴 A restart restores the book before the first cycle

---
---

# EPIC 16 — AUTONOMY & APPROVAL

*Phase 5 · 6 stories · 7 days*

### E16-S01 · Autonomy level management
`P0` `Phase 5` `🔴` `FEAT` · **1 day** · deps: E14-S01

L0–L4 levels controlling system behaviour; level change requires re-auth.

---

### E16-S02 · Envelope evaluation
`P0` `Phase 5` `🔴` `FEAT` · **1.5 days** · deps: E16-S01

**Tasks**
- [ ] Evaluate each trade against the autonomy envelope
- [ ] Inside → auto-execute; outside → escalate
- [ ] Record which envelope condition triggered escalation

---

### E16-S03 · Escalation and approval flow
`P0` `Phase 5` `🔴` `FEAT` · **2 days** · deps: E16-S02, E19-S03

**Tasks**
- [ ] Send approval request with full context
- [ ] 60-second window
- [ ] **Timeout → skip the trade** (never auto-approve)
- [ ] Approve/reject handling
- [ ] Audit the decision and who made it

**Acceptance**
- 🔴 An unanswered approval request never results in a trade

---

### E16-S04 · Auto-demotion
`P0` `Phase 5` `🔴` `FEAT` · **1 day** · deps: E16-S01

> As a trader, I want the system to ask for more supervision when it is doing
> badly, so that autonomy is not retained through a losing streak.

**Tasks**
- [ ] Triggers: daily loss %, consecutive losses, AI disagreement rate, 7-day win rate
- [ ] Demote L3 → L2 automatically
- [ ] Alert with the reason
- [ ] Manual re-promotion only

---

### E16-S05 · Escalation trigger conditions
`P0` `Phase 5` `🟠` `FEAT` · **1 day** · deps: E16-S02

News unmatched to thesis · intraday regime change · correlation spike · broker
reject streak · reconciliation drift.

---

### E16-S06 · Autonomy audit trail
`P1` `Phase 6` `🟢` `FEAT` · **0.5 day**

History of level changes, escalations, approvals, demotions.

---
---

# EPIC 17 — DASHBOARD UI

*Phase 4/6 · 9 stories · 14 days*

### E17-S01 · Application shell and authentication
`P0` `Phase 4` `🔴` `SEC` · **2 days**

**Tasks**
- [ ] FastAPI + Jinja2 + HTMX skeleton
- [ ] **Bind to 127.0.0.1 and the WireGuard address only**, over HTTPS with the owner's private-CA certificate (OQ-1, ADR-0002)
- [ ] WebAuthn passkey registration and login
- [ ] TOTP fallback
- [ ] Session management: rotation, HttpOnly/Secure/SameSite=Strict, absolute timeout
- [ ] CSRF token on every mutating request
- [ ] Strict CSP, no external origins, no CDN

**Acceptance**
- 🔴 External port scan shows the dashboard closed
- 🔴 No inline scripts; CSP violations logged

---

### E17-S02 · SSE live update channel
`P0` `Phase 4` `🟠` `FEAT` · **1.5 days** · deps: E17-S01

Single stream for positions, P&L, health, activity. Auto-reconnect with visible
banner. Throttled to 4 Hz.

---

### E17-S03 · Live dashboard
`P0` `Phase 4` `🟠` `FEAT` · **2.5 days** · deps: E17-S02

**Tasks**
- [ ] Status bar with mode, autonomy, interval, clock
- [ ] **Kill switch always visible, top-right, with confirm**
- [ ] Metrics row: P&L, open risk, slots, win/loss, drawdown
- [ ] Positions table with per-stock square-off warning
- [ ] Watchlist with trigger status
- [ ] Market context panel
- [ ] **Activity feed showing rejections, not just actions**
- [ ] System health panel

**Acceptance**
- "Is everything OK?" answerable in under 2 seconds
- Direction never encoded by colour alone (arrow + sign + colour)

---

### E17-S04 · Chart component
`P0` `Phase 4` `🟠` `FEAT` · **2 days** · deps: E17-S02

**Tasks**
- [ ] `lightweight-charts` integration, self-hosted
- [ ] Candlestick + volume subplot
- [ ] EMA overlays, opening range band, S/R levels
- [ ] Entry/stop/target markers
- [ ] `series.update()` for streaming — never full re-render
- [ ] **Visible stale state** when the feed lags

---

### E17-S05 · Symbol detail view
`P1` `Phase 4` `🟢` `FEAT` · **2 days** · deps: E17-S04

Chart + multi-timeframe panel + AI assessment + news (with decayed older items) +
position panel with manual actions.

---

### E17-S06 · Daily plan view
`P1` `Phase 4` `🟢` `FEAT` · **1.5 days** · deps: E11-S08

Thesis, ranked candidates with score breakdown, expandable playbooks,
gap-invalidated candidates kept visible with reason.

---

### E17-S07 · Positions and orders view
`P1` `Phase 4` `🟢` `FEAT` · **1 day**

---

### E17-S08 · Data visualisation standards
`P1` `Phase 6` `🟠` `FEAT` · **1 day**

**Tasks**
- [ ] Palette validated for CVD in light and dark
- [ ] **Direction never colour-alone** — arrow + sign + colour
- [ ] P&L as diverging scale with grey midpoint
- [ ] No dual-axis charts anywhere
- [ ] Status colours reserved, never reused as series colours

---

### E17-S09 · Performance analytics
`P2` `Phase 6` `🟢` `FEAT` · **1.5 days**

Equity curve, R-multiple distribution, win rate by setup and regime.

---
---

# EPIC 18 — ADMIN UI

*Phase 6 · 8 stories · 12 days*

### E18-S01 · Admin shell and compliance panel
`P1` `Phase 6` `🟠` `FEAT` · **1.5 days** · deps: E17-S01

Live status of every compliance constraint; read-only.

---

### E18-S02 · Configuration editor
`P1` `Phase 6` `🔴` `FEAT` · **2.5 days** · deps: E18-S01

**Tasks**
- [ ] Section-based editor mirroring `system.yaml`
- [ ] **Derived values shown live** ("1.0% → ₹5,000 per trade")
- [ ] Inline explanation of trade-offs
- [ ] Three-gate validation with clear errors
- [ ] **Save produces a git commit with a diff shown before confirmation**
- [ ] Re-authentication required to save
- [ ] Immutable during an active session

**Acceptance**
- 🔴 Hard bounds cannot be exceeded from the UI
- Every change is a reviewable commit

---

### E18-S03 · Universe and filter management
`P1` `Phase 6` `🟢` `FEAT` · **1.5 days**

Filter config with live preview of survivors per filter; weight editor enforcing
sum to 1.0.

---

### E18-S04 · Strategy management
`P1` `Phase 6` `🔴` `FEAT` · **2.5 days** · deps: E12-S02

**Tasks**
- [ ] Registry list with state, DSR, PBO, **vs-backtest ratio**
- [ ] Detail tabs: definition, hypothesis, validation, live performance
- [ ] YAML editor with live validation and primitive autocomplete
- [ ] **Approval screen requiring re-auth AND typing the strategy name**
- [ ] Trial log showing search cost and the implied DSR bar

**Acceptance**
- 🔴 Promotion to ACTIVE requires deliberate, high-friction confirmation

---

### E18-S05 · Risk limits editor
`P1` `Phase 6` `🔴` `FEAT` · **1.5 days** · deps: E18-S02

With impact preview from backtest where available.

---

### E18-S06 · AI settings and budget
`P1` `Phase 6` `🟢` `FEAT` · **1 day**

Model selection, thresholds, live spend gauge, cache hit rate.

---

### E18-S07 · News sources and injection monitor
`P1` `Phase 6` `🔴` `SEC` · **1 day** · deps: E08-S03

**Tasks**
- [ ] Provider allowlist management
- [ ] Decay half-life configuration
- [ ] **Sanitiser hit counts by source with samples**
- [ ] A source with rising hits is a source to drop

---

### E18-S08 · Audit log explorer
`P1` `Phase 6` `🟠` `FEAT` · **1.5 days** · deps: E01-S05

Search by correlation ID; full trade life from candidacy to exit with every
stage, latency, and rejection reason.

---
---

# EPIC 19 — NOTIFICATIONS

*Phase 3/4 · 6 stories · 6 days*

### E19-S01 · Telegram bot foundation
`P0` `Phase 3` `🔴` `SEC` · **1.5 days**

**Tasks**
- [x] Bot setup with token from secrets
- [x] **Respond only to one hard-configured chat ID** — ignore and log all others
- [x] **Single recipient enforced** (in the configuration, and in the bot: one private chat)
- [x] Message templating

**Acceptance**
- 🔴 A message from any other chat ID is ignored and logged

---

### E19-S02 · Pre-market briefing delivery
`P0` `Phase 3` `🟢` `FEAT` · **1 day** · deps: E19-S01, E07-S05 *(corrected 17 Dec 2026 from "E11-S08, E19-S01": E11-S08 depends on this story, so neither could start - QA-E23-12; E11-S08 locks the plan and calls this delivery)*

---

### E19-S03 · Trade alerts and approval buttons
`P0` `Phase 4` `🔴` `FEAT` · **1.5 days** · deps: E19-S01

**Tasks**
- [ ] Trade opened/closed alerts with rationale
- [ ] Approval requests with inline buttons and countdown
- [ ] **Expiry → skip** (never auto-approve)
- [ ] No sensitive data — no account numbers, no absolute capital

---

### E19-S04 · Command handlers
`P0` `Phase 4` `🔴` `FEAT` · **1.5 days** · deps: E19-S01

`/status` `/positions` `/plan` `/pause` `/resume` `/kill` `/close` `/closeall`
`/why` `/health`. Destructive commands require confirmation; `/kill` and
`/closeall` require two steps.

---

### E19-S05 · Alert budgets and batching
`P1` `Phase 4` `🟢` `FEAT` · **0.5 day** · deps: E19-S03

P0 immediate · P1 ≤3/day · P2 ≤6/day batched into a digest beyond budget.

---

### E19-S06 · Email fallback
`P2` `Phase 6` `🟢` `FEAT` · **0.5 day**

---
---

# EPIC 20 — OBSERVABILITY

*Phase 6 · 6 stories · 7 days*

### E20-S01 · Metrics instrumentation
`P1` `Phase 6` `🟠` `OPS` · **1.5 days**

Latency histograms per stage · data quality counters · AI metrics including
cache hit ratio · trading counters · risk gauges · health.

---

### E20-S02 · Latency profiler and adaptive interval
`P1` `Phase 6` `🔴` `FEAT` · **2 days** · deps: E20-S01

> As a system, I want my trading interval derived from measured latency, so that
> I never act on analysis I have not finished.

**Tasks**
- [ ] Record per-stage latency in a rolling window
- [ ] Compute p95 of the full pipeline
- [ ] Apply headroom multiplier
- [ ] Round up to the nearest supported interval
- [ ] Recalibrate daily; publish to `control:interval`

**Acceptance**
- 🔴 Degraded latency automatically steps the interval down, never up

---

### E20-S03 · Grafana dashboards
`P1` `Phase 6` `🟢` `OPS` · **1.5 days** · deps: E20-S01

---

### E20-S04 · Alerting rules
`P1` `Phase 6` `🟠` `OPS` · **1 day** · deps: E20-S01

P0/P1/P2/P3 routing per the priority scheme.

---

### E20-S05 · Health check framework
`P0` `Phase 5` `🔴` `OPS` · **1 day**

Per-service `/health`; heartbeat to Redis with TTL; aggregated health gate that
blocks trading when any critical service is unhealthy.

---

### E20-S06 · Structured logging rollout
`P1` `Phase 6` `🟢` `OPS` · **0.5 day**

Correlation ID binding across all services.

### E20-S07 · A heartbeat that sees its own datastores
`P1` `Phase 6` `🟠` `OPS` · **1 day** · deps: E20-S05, E23-S08 · raised by E23-S08 (SIT-014)

With its database stopped for 40 s after the close, `execution-svc` beat READY and logged nothing:
READY means the last reconciliation cycle succeeded, and none runs outside the session. Each beat
checks the service's datastores (a bounded `SELECT 1`) and reads DEGRADED naming the one that does
not answer; a failed last cycle is named as such, not as "not yet restored". No money path: an
entry is recorded before it is sent and fails closed.

---
---

# EPIC 21 — COMPLIANCE & TAX

*Phase 6 · 7 stories · 9 days*

### E21-S01 · Algo-ID attachment — **CLOSED 9 Sep 2026, NOT APPLICABLE**
`P0` `Phase 5` `🔴` `SEC` · ~~0.5 day~~ · ~~blocked on B1~~

**Cancelled, not deferred.** The story assumed an Algo-ID must be attached to
every order. It must not, at this system's operating profile: SEBI requires
registration only *at or above* 10 orders/sec (circular 4 Feb 2025, clause
I(c)), so a sub-threshold self-developed algo has no registered Algo-ID, and the
broker/exchange applies a generic identifier instead. `kiteconnect` documents
`algo_id` as optional, default `None`.

What the codebase carries instead, and it is enough:

- `OrderRequest.algo_id` is `str | None`; `KiteTradingAdapter` omits the
  parameter when unset rather than sending an empty string.
- `common/config.py` requires `broker.algo_id` in LIVE mode **only** at or above
  `SEBI_ALGO_REGISTRATION_OPS`, with an import-time guard that refuses to load if
  `MAX_ORDERS_PER_SECOND` is ever raised to meet it.
- `tests/sit/test_e14_trading_session.py` asserts both across a full session:
  a configured id reaches every order, and the real configuration sends none.

**Reopen this story only if** the order-rate cap is raised to 10+, or SEBI
extends registration below the threshold.

---

### E21-S02 · Static IP verification at startup
`P0` `Phase 5` `🔴` `SEC` · **0.5 day**

Compare actual egress IP against config; **refuse to start on mismatch** in live
mode.

---

### E21-S03 · Charge-level fill accounting
`P0` `Phase 6` `🔴` `FEAT` · **2 days** · deps: E15-S03

> As a taxpayer, I want every charge recorded separately, so that year-end
> reconstruction from contract notes is unnecessary.

**Tasks**
- [ ] Record STT, brokerage, GST, exchange charges, stamp duty, SEBI fees per fill
- [ ] Reconcile against the broker contract note
- [ ] Alert on divergence

**Acceptance**
- 🔴 Charges match a real contract note to the paisa

---

### E21-S04 · Intraday turnover computation
`P0` `Phase 6` `🔴` `FEAT` · **1 day** · deps: E21-S03

> As a taxpayer, I want turnover computed as the **absolute sum of profits and
> losses**, so that the ITR-3 figure is correct.

**Acceptance**
- 🔴 ₹2,000 profit + ₹1,500 loss = ₹3,500 turnover (verified on test data)

---

### E21-S05 · Business expense register
`P1` `Phase 6` `🟢` `FEAT` · **1 day**

Categorised entry for VPS, API spend, data subscriptions — all deductible.

---

### E21-S06 · Tax report generator
`P1` `Phase 6` `🟠` `FEAT` · **2 days** · deps: E21-S04, E21-S05

Speculative turnover, gross profit/loss, net income, itemised expenses,
carry-forward position, financial-year selection, export.

---

### E21-S07 · Compliance status panel
`P1` `Phase 6` `🟢` `FEAT` · **1 day** · deps: E18-S01

Live status of every constraint with a pre-live readiness summary.

---

### E21-S08 · Audit chain verification utility
`P1` `Phase 6` `🔴` `SEC` · **1 day** · deps: E01-S05

Verify the hash chain end to end; detect any retroactive modification.

---
---

# EPIC 22 — TESTING & VALIDATION

*Phase 7 · 8 stories · 12 days*

### E22-S01 · Property-based risk engine tests 🔴
`P0` `Phase 5` `🔴` `TEST` · **2 days** · deps: E14-S07

**Tasks**
- [ ] Position size never exceeds configured risk, for any input
- [ ] Never exceeds slot count
- [ ] Approved order always has a stop
- [ ] Square-off always precedes broker deadline
- [ ] Sizing clamps are monotonic

---

### E22-S02 · Integration test suite
`P1` `Phase 7` `🟠` `TEST` · **2 days**

Testcontainers for Redis and Postgres; every inter-service contract exercised.

---

### E22-S03 · Replay harness
`P1` `Phase 7` `🟠` `TEST` · **2.5 days** · deps: E03-S06

Replay a recorded session through the full pipeline; assert deterministic
outputs; regression on every change.

---

### E22-S04 · Chaos test suite
`P0` `Phase 7` `🔴` `TEST` · **2.5 days**

All nine scenarios from LOW_LEVEL_ARCHITECTURE §12.3 — kill each service, Redis
restart, WebSocket drop, AI outage, broker 500, clock jump, disk full, duplicate
tick flood.

**Acceptance**
- 🔴 Every scenario fails closed; none opens new risk

---

### E22-S05 · Contract tests
`P1` `Phase 7` `🟢` `TEST` · **1 day**

Recorded fixtures for broker and AI APIs; detect upstream shape drift.

---

### E22-S06 · Prompt injection corpus 🔴
`P0` `Phase 7` `🔴` `TEST` · **1.5 days** · deps: E08-S03

Adversarial news snippets: instruction override, role confusion, delimiter
escape, Unicode obfuscation, nested encoding. Runs in CI because prompt changes
can silently reopen a closed hole.

---

### E22-S07 · Coverage enforcement
`P0` `Phase 7` `🟠` `TEST` · **0.5 day**

100% line coverage gate on `execution/risk_engine.py` and `execution/sizer.py`.

---

### E22-S08 · Load and soak testing
`P2` `Phase 7` `🟢` `TEST` · **1 day**

Full universe tick rates; multi-day soak for memory leaks.

### E22-S09 · Parallel test execution
`P1` `Phase 7` `🟠` `TEST` · **1.5 days** · raised 17 Dec 2026 (delivery research) · M1

> As the developer, I want the whole suite to run in parallel, each worker with its own datastores,
> so that the gate takes minutes rather than an hour and stays inside CI's 30-minute limit.

- [x] pytest-xdist pinned in the dev extra and `constraints.txt` - 3.9.0, with execnet 2.1.2
- [x] Container and database fixtures per worker - no mutable state shared across workers (each worker is its own session; `tests/security/test_parallel_run.py`)
- [x] CI's Tests job and the local gate run with `-n 4` (not `auto`: measured, see the tracker); coverage combined
- [x] Any order-dependent test the parallel run exposes fixed, and recorded as a finding (QA-E22-15..17)

**Acceptance** - the whole suite passes under `-n 4` with 0 skipped and the serial run's test
count, locally and in CI; (CONTROL) the serial run still passes; CI's Tests job well inside 30 min.
CI's Tests job took 25.5 min against its 30-min timeout (Run 270).

### E22-S10 · SIT scenarios committed and replayable
`P1` `Phase 7` `🟠` `TEST` · **2 days** · raised 17 Dec 2026 · M1

> As the developer, I want every SIT scenario committed under `Code/tests/sit` and replayable
> offline, so that what SIT proved once is proved again on every run.

- [ ] Recorded responses (VCR.py / pytest-recording) for the web sources SIT reads
- [ ] A `live_data` marker for checks that must reach the real source - excluded by default
- [ ] Back-fill the SIT scripts of E04-S06, E04-S12, E07-S02, E07-S04, E07-S05, E11-S01, E11-S02,
      E11-S03 (copies outside git in `_audit/sit_scripts_2026-12/`)
- [ ] /sdlc Phase 10 writes each new scenario there

**Acceptance** - the back-filled scenarios pass in CI with the network blocked; (CONTROL) a
recorded response altered fails the scenario that reads it; `pytest -m live_data` runs the live
checks.

### E22-S11 · Every test checked: correct, valid, not misleading
`P1` `Phase 7` `🟠` `TEST` · **1 day** · raised 17 Dec 2026 at the owner's request · M1

> As the owner, I want every test checked for the patterns that let a test pass without proving
> anything, so that a green suite means what it says.

- [x] A static audit of `Code/tests`: shadowed tests, tests with no assertion, comparisons without
      `assert`, mock calls that look like assertions, assertions only inside loops, swallowed
      failures, tests pytest never collects, `pytest.raises` with no reason checked
- [x] Every finding read: fixed, or recorded with why it is sound
- [x] The mechanical rules enforced on every run, so they cannot return
- [x] The full run's warnings explained or removed

**Acceptance** - no unresolved finding, and the enforcement fails on a planted example of each
pattern (CONTROL: passes on the tree); every warning removed or explained; the test count changes
only by tests deliberately added, merged or corrected, each named.

### E22-S12 · Parametrized refusal tests name each case's own reason
`P2` `Phase 7` `🟢` `TEST` · **0.5 day** · deps: E22-S11 · raised 17 Dec 2026 by E22-S11

> As the owner, I want each case of a parametrized refusal test to name its own reason, so that a
> case cannot pass on another case's refusal.

- [ ] The 12 parametrized `pytest.raises` sites that share one alternation (QA-E22-09): a reason
      column per case, matched alone
- [ ] The same for any parametrized raises site added since

**Acceptance** - each case's match is its own reason only: swapping two cases' reasons fails both
(CONTROL: the tree passes); no parametrized `pytest.raises` matches an alternation of the cases'
reasons.

---
---

# EPIC 23 — DEPLOYMENT & OPS

*Phase 7/8 · 7 stories · 8 days*

### E23-S01 · VPS provisioning and hardening
`P0` `Phase 7` `🔴` `OPS` · **1.5 days**

India-region host · static IP · firewall default-deny · SSH key-only, root
disabled, fail2ban · unattended security upgrades outside market hours.

---

### E23-S02 · Static IP whitelisting
`P0` `Phase 7` `🔴` `SEC` · **0.5 day** · deps: E23-S01

Register at `developers.kite.trade`; verify orders succeed from the whitelisted
IP and fail from elsewhere.

---

### E23-S03 · Docker Compose deployment
`P0` `Phase 7` `🔴` `OPS` · **1.5 days** · deps: E23-S01

**Tasks**
- [x] First actual run of the topology — locally, by E23-S08 (10 Dec 2026). It found the datastores could not start (`cap_drop: ALL` on root-entrypoint images), Prometheus had no config, and the refusals restart-looped; all three fixed there
- [x] Verify `core` network has no internet access — locally, by attempt with a control (E23-S08); repeat on the production host
- [ ] Verify egress allowlists hold
- [ ] Startup ordering and health gates — the datastores' health gates hold (E23-S08); the image `HEALTHCHECK` still only imports the package
- [ ] Resource limits tuned
- [ ] A published port on a `core`-only service is unreachable (Grafana 3000, Prometheus 9090 - found by E23-S08): choose a proxy on both networks, or egress rules. The dashboard's 8080 has its own network since E17-S01. On a Linux engine no connection left by it (27 Dec 2026), but names still resolve: decide whether that is acceptable
- [ ] The operator's halt cannot reach the stack's Redis: `scripts/halt.py` is not in the image, and `core` publishes no port (found by E17-S01)
- [ ] WireGuard up before Docker on boot, or the dashboard's port is never published (DEPLOYMENT §6)
- [ ] The host drops the VPN address arriving on any other network card, or a neighbour opens the dashboard without the VPN. `ufw` does not cover Docker's ports; Docker Engine 28.0.0 or later (DEPLOYMENT §6; found by E17-S01)
- [ ] Migrations from the host cannot reach the database (internal network, no port): a one-shot migration job on `core`

**Acceptance**
- 🔴 A container on `core` cannot reach the internet (verified by attempt)

---

### E23-S04 · Backup and restore
`P0` `Phase 7` `🔴` `OPS` · **1 day**

Nightly DB dump + config + audit export to off-host storage with separate
credentials. **Restore drill required.**

---

### E23-S05 · CI pipeline
`P1` `Phase 7` `🟢` `OPS` · **1 day**

`make check` on every PR; gitleaks; pip-audit; safety-invariant tests as a
required check on `QA` and `PROD`.

---

### E23-S06 · Runbooks
`P1` `Phase 7` `🟠` `DOC` · **1.5 days**

Auth failure · feed loss · broker outage · unknown position · kill switch
triggered · restore from backup · daily operational checklist.

---

### E23-S07 · Secrets backend migration
`P2` `Phase 8` `🔴` `SEC` · **1 day**

SOPS+age → Vault when a second host appears.

---

### E23-S08 · Process entrypoints and a first local run of the stack
`P0` `Phase 5` `🔴` `OPS` · **2.5 days** · deps: E15-S13, E15-S10, E20-S05, E12-S01, E13-S01

- [x] One composition root per service from validated config - `execution/composition.py` + `execution/__main__.py`; every other service refuses, naming its story (`common/entrypoint.py`, exit 69)
- [x] LIVE refuses while a safety dependency is missing (the Kite credentials, a broker session the process can reach - E02-S01); a wiring error exits non-zero (78 refused, 70 wiring)
- [x] READY only when ready - `ExecutionService.beat()` after the book is restored and a cycle has reconciled
- [x] `docker compose up` locally with health gates; `core` has no internet, by attempt with a control
- [x] E2E through the production wiring with the paper broker: a Recommendation on `stream:signals` ends as a paper order with its stop
- [x] `test_service_commands` PENDING replaced by COMPOSED / NOT_BUILT; DEPLOYMENT §6, Code/README, MASTER_REFERENCE §2 corrected

### E23-S09 · The orchestrator: the trading day's scheduler
`P0` `Phase 5` `🔴` `OPS` · raised by E23-S08

Starts the pre-market pipeline (E11), the daily broker re-auth (E02-S02) and the evening degradation monitor (E12-S10) at their times; the image `CMD`.

### E23-S10 · The feed and signal-engine processes
`P0` `Phase 5` `🔴` `OPS` · raised by E23-S08

`market-ingest` needs the day's broker token (E02-S01); `signal-engine` reads the locked plan, and `tests/security/test_signal_isolation.py` keeps the database out of `signals/` - a boundary to decide before its root is written.

### E23-S11 · CI: a documents-only push skips the container suite, never a red head
`P1` `Phase 7` `🔴` `OPS` · **1 day** · deps: E23-S05 · raised 17 Dec 2026 · M1

A push that changes only `Documents/` skips the ~20-minute container suite - but only when the
previous head's CI passed (checked through the API, never assumed); otherwise everything runs. The
tests that read documents still run. 🔴 because `promote.py` trusts a green head: a skip after a red
head would promote untested code. **Acceptance** - documents-only on a green head skips and the gate
passes; (RED) documents-only on a red or unfinished head runs the full suite; (CONTROL) any other
push runs everything.

### E23-S12 · The delivery lifecycle: faster, with every gate kept
`P1` `Phase 7` `🟠` `OPS` · **1.5 days** · raised 17 Dec 2026 · M1

- [x] `scripts/tracker/next_story.py` - the dependency graph checked (loops, unknown stories,
      whole-epic dependencies, milestone closure), ready stories ranked longest chain first
- [x] A reusable gate script and mutation runner (named mutations plus mutants on the changed
      lines; byte-for-byte restore) - `scripts/story_gate.py`, `scripts/mutate.py`, 21 Dec 2026
- [x] /sdlc rewritten: short driver plus reference files; batch mode; parallel lanes with tracker
      writes serialised; no local re-run of the whole suite on the QA tree (QA CI runs it);
      reinstall only when constraints change; SIT scenarios committed; the verification pipeline
      kept for milestones - `.claude/skills/sdlc/references/`, 21 Dec 2026
- [x] `Code/CLAUDE.md` cut to what the code cannot tell - its history moved, not deleted
      - `Documents/ENGINEERING_HISTORY.md`, 22 Dec 2026
- [x] Tracker: the E11-S08/E19-S02 loop (QA-E23-12), whole-epic dependencies (QA-E23-13), the
      Dashboard's row-219 ranges (QA-E23-14), the doctor line (QA-E23-15); M1 recorded

**Acceptance** - `next_story.py --self-test` passes and the backlog checks clean with M1 closed;
every check the old lifecycle ran before a promotion still runs before one (mapped phase by phase);
(CONTROL) the mutation runner kills a planted mutant and restores the file byte for byte.

### E23-S13 · Guard rails Claude Code enforces: no push to PROD or QA, no secret staged
`P0` `Phase 7` `🔴` `SEC` · **0.5 day** · raised 17 Dec 2026 · M1

Deny rules and a PreToolUse hook (`.claude/settings.json`) refuse any `git push` naming PROD or QA
in any refspec form - QA moves only through `scripts/promote.py` - and any `git add` of a `.env`
file or of `data/`. **Acceptance** - (RED) `origin PROD`, `HEAD:PROD`, `DEV:refs/heads/PROD`,
`+PROD`, `--all`, `--mirror` and a direct push to QA refused before they run; (CONTROL) `git push
origin DEV` and `python scripts/promote.py --from DEV --to QA` allowed; `.env` and `data/` staging
refused. GitHub branch protection on PROD stays the owner's action.

### E23-S14 · The working copy outside OneDrive
`P1` `Phase 7` `🟢` `OPS` · **0.5 day** · raised 17 Dec 2026 · M1

A fresh clone outside OneDrive, its constrained venv, the untracked files the gate needs copied
(never committed), the whole suite green there with 0 skipped; the OneDrive copy left until the
owner removes it. Five OneDrive incidents are recorded in /sdlc.

---
---

# CROSS-CUTTING BLOCKERS

These gate multiple epics and are not code. Resolve first.

| ID | Blocker | Blocks | Action |
|---|---|---|---|
| ~~**B1**~~ | ~~Algo-ID attachment mechanic unconfirmed~~ | — | ✅ **CLOSED 9 Sep 2026 — not applicable.** Unregistered below 10 OPS; the broker tags generically and there is no ID to obtain. E21-S01 cancelled; E02-S04 unblocked |
| **B2** | `pykiteconnect` lacks `market_protection` | E02-S04, E15-S01 | Install from git main, or wait for release |
| **B3** | NSE holiday list incomplete | E04-S07, all scheduling | Transcribe the circular |
| **B4** | Historical data pricing unconfirmed | E03-S03 budget | Ask Zerodha |
| **B5** | Daily login mechanism untested | E02-S01 | Prototype the phone→callback flow |
| **B6** | Static IP not procured | E23-S02, all live trading | Select provider, procure |

---

# MILESTONE M1 - THE FIRST FULL PAPER-TRADING DAY (from 17 Dec 2026)

**The owner's decision, 17 Dec 2026:** build the thin end-to-end slice first. One NSE session run
unattended on the paper broker - 05:30 sync, plan locked by 09:12, signals reviewed by the AI,
approved entries on paper with their stops, square-off, EOD reconciliation; alerts, approvals and
the kill switch on Telegram. It starts the pre-live clocks that only calendar time can fill (20
re-auth sessions, 20 shadow sessions, 30 paper trades) before the backlog is finished.

- **Membership is the tracker's**: Backlog column *Sprint* = `M1` (55 open stories, ~77 estimated
  days on 17 Dec), closed under dependencies. `python scripts/tracker/next_story.py --milestone M1`
  checks the closure and ranks the ready stories, longest chain first.
- **AI review is built** - the design's rule stands (no unreviewed order); a scores-only setting
  would need the owner's explicit yes.
- **The longest chain is the backtest:** a strategy reaches PAPER only through the gauntlet and
  shadow mode (`strategy/lifecycle.py`), so E10-S01 > E10-S06 > E12-S03 > E12-S06 > E12-S07 >
  E12-S08 (13 days) gates the first paper trade.
- **Not in M1:** the dashboard and admin UI beyond E17-S01 (*Sprint* = `post-M1`), and E11-S05 with
  the news chain E08 - nothing in M1 needs them built; the first paper days run with news absent,
  said so to the AI synthesis (note on E11-S06).

The sprint table below is the August plan, kept for history; M1 supersedes its order.

# SUGGESTED SPRINT SEQUENCE

Two-week sprints, solo. Each ends with something demonstrable.

| Sprint | Focus | Key deliverable |
|---|---|---|
| **1** | E01 + B1–B6 resolution | Schema live, blockers answered |
| **2** | E03 + E04 | Historical data flowing, hazard lists daily |
| **3** | E02-S01..S03, E05-S01..S05 | **Live ticks arriving and cleaned** |
| **4** | E05-S06..S08, E06-S01..S03 | **Bars building, indicators warm** |
| **5** | E06-S04..S07, E07 | **Ranked watchlist every morning** |
| **6** | E09, E19-S01..S02 | Macro context + Telegram working |
| **7** | E08, E10-S01..S04 | News scored, AI layer live |
| **8** | E11 | **★ Pre-market plan by 09:15 — the inflection point** |
| **9** | E10-S05, E13, E17-S01..S03 | Live signals with rationale, dashboard |
| **10** | E14 | **Risk engine complete, property-tested** |
| **11** | E15-S01..S07 | Order execution on paper |
| **12** | E15-S08..S11, E16 | Position management, autonomy, approval |
| **13** | E12-S01..S08 | Strategy registry + validation gauntlet |
| **14** | E12-S09..S10, E20 | Shadow mode, observability |
| **15** | E17-S04..S09, E18 | UI complete |
| **16** | E21, E22-S01..S04 | Compliance, tax, chaos tests |
| **17** | E22-S05..S08, E23 | Hardening, deployment |
| **18** | Paper trading | **Multi-week validation across regimes** |
| **19+** | PRE_LIVE_CHECKLIST | Approval mode, small live size |

---

# WORKING NOTES

**Start every 🔴 story by writing the test that proves the invariant.** Two real
bugs shipped past a clean code read in Phase 0; both took under a minute to find
by *executing* the claim. Code review catches intent; only execution catches
behaviour.

**Never merge a 🔴 story at the end of a session.** Sleep on it, re-read the diff
in the morning.

**Phase 3 (Sprint 8) is the inflection point.** From that week the system pays
for itself as a research assistant whether or not execution is ever automated.
If the schedule slips, protect this milestone over everything after it.

**The riskiest sequencing mistake would be building E12-S11/S12 (AI strategy
generation) before E12-S05..S08 (the gauntlet).** That is building the dangerous
half of the feature first.

---

*Living document. Update story status as work completes; add stories as
discovery reveals them. Estimates are guesses until the first sprint calibrates
them.*
