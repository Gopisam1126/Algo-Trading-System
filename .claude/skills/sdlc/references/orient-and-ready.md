# Phases 0-2 in full: orient, business analysis, research

Moved from SKILL.md on 21 Dec 2026 (E23-S12), unchanged. The driver keeps each
phase's commands and exit gate; this file keeps the reasons and the incidents.
R1 and the falsifiability rule changed on 23 Dec 2026 (E24-S10, the owner's
answers to the requirements review: CL14, CL19).

## Phase 0 — Orient

**Never work from memory or from a previous turn's summary.** Establish ground
truth from the code, the tracker and CI, in that order of authority.

```bash
git fetch -q origin
git rev-parse origin/DEV origin/QA HEAD | cut -c1-7   # NOT --short: it takes one revision and fails on three
git status --short
git log --no-merges --oneline origin/QA..origin/DEV     # commits QA has not seen
python scripts/promote.py --from DEV --to QA --dry-run  # is anything DEPLOYABLE unpromoted?
python scripts/tracker/next_story.py --milestone M1    # which story next
```

`next_story.py` checks the backlog's dependency graph and ranks the READY
stories (every dependency `QA-Success` or `Closed`, and criteria the owner has
approved in `AC Approved`) by the longest chain of open work each one starts -
critical path first. It lists the unblocked stories still waiting for the
owner, with no criteria or with criteria not approved, apart. It exits 1 on a dependency
loop, a dependency on a story that does not exist, or a milestone that needs a
story outside itself: fix the graph before picking. Take its top story unless
the owner named one; drop `--milestone` once M1 (the first full paper-trading
day) is done.

The `git log` line lists every DEV commit QA has not absorbed — including
commits that only touch stripped paths (the tracker update after SIT), which
never get a QA commit because there is nothing to promote. Those will list
forever and are not unpromoted work. The dry run answers the real question:
"nothing to do" means everything deployable is on QA.

Then, in the repo:

- **What is built** — line counts per package under `Code/src/algotrader`. An
  `__init__.py`-only package is *empty*, whatever the tracker says.
- **What CI says** — the latest run per branch. **Watch it on the public
  Actions page, not the API:** `github.com/Gopisam1126/Algo-Trading-System/actions?query=branch%3ADEV`
  carries each run's state in `aria-label="completed successfully: Run N of
  CI. <commit subject>"` and does not count against any quota. The REST API
  (`api.github.com/.../actions/runs`) allows 60 unauthenticated requests an
  hour per IP, and `promote.py` spends one on its CI check — on 28 Oct 2026
  status polling used the whole hour and the promotion had to wait for the
  reset (it refused, correctly). `curl api.github.com/rate_limit` is free and
  shows what is left. Job **logs** need repository admin rights, so a CI-only
  failure is diagnosed by reproducing the job (Phase 9), not by reading its
  log.
- **What the machine has** — Docker running (`docker info`), because the
  integration and SIT suites skip without it. `make` is **not** installed on
  the Windows development machine, so every command here is given in its
  direct form; the Makefile targets are equivalents for Linux.
- **What the tracker says** — `Documents/BACKLOG_Tracker.xlsx`, sheets
  `Backlog`, `Blockers`, `QA Results`, `Security Findings`, `SIT Defects`.

**Reconcile before proceeding.** Where the tracker and the code disagree, the
code is right and the tracker gets corrected — record the correction.

**Exit gate:** you can state, in one sentence each, what is built, what is
next, and what is blocking. If a previous run left work unpromoted or CI red,
that is the next item — finish it before starting anything new.

---

## Phase 1 — Business analysis

You are the BA. The question is not "can this be built" but **"is this the
right thing, and is it ready".**

Read the full story row: title, user story, tasks, acceptance criteria,
dependencies, risk tier, estimate, notes, build concerns.

### Definition of Ready

| | Gate |
|---|---|
| R1 | The item exists in the tracker with an ID, estimate, risk tier, priority and acceptance criteria the owner approved: the owner-only `AC Approved` column (Backlog column Y) is filled. Editing a story's criteria clears `AC Approved` and `AC Approved By` in the same change. Work with no story? **Propose the story** (title, criteria, estimate) and build once the owner approves. |
| R2 | Dependencies are `QA-Success` or `Closed` — checked in the tracker, not remembered |
| R3 | No open blocker covers it |
| R4 | The governing design document has been read **this session** |
| R5 | You can state the acceptance criteria without looking them up |

**If R2 fails, do not start — but do not stall either.** Verify whether the
dependency is real. A *build* dependency is something you cannot compile or
test without. A *runtime wiring* dependency is something the finished feature
needs in production. Only the first blocks.

> This has already happened once. E14-S01 declared a dependency on E13-S04,
> which chains to the entire AI layer — meaning the deterministic risk engine
> could not start until an AI client existed. It needed the `Recommendation`
> *type*, not the emitter. The dependency was corrected with the reasoning
> recorded on the story, and the work proceeded the same day.

Correct a mis-stated dependency in the tracker, write down why, and continue.

### The status lifecycle

The `Reference` sheet defines four statuses; this is when each is set.

| Status | Set when | By |
|---|---|---|
| `New` | Captured, not yet started | anyone |
| `Development Completed` | Code complete but QA not signed off — or delivered in part, with the remainder recorded on the row | this lifecycle |
| `QA-Success` | Promoted to QA, CI green on DEV and QA, SIT clean on the QA tree | this lifecycle (Phase 11) |
| `Closed` | Accepted by the owner — in practice, reached PROD | **the owner only** |

R2 accepts `QA-Success` because nothing has reached `Closed` since E01: PROD
is gated on the owner, so "Closed" as a dependency rule would have blocked
every story since — and every E14/E15 story was rightly started on
`QA-Success` dependencies. (Until 28 Oct 2026 this table did not exist and
R2 said `Closed`.)

### Value and scope

- **What breaks if this is wrong?** That answer sets the test depth.
- **What is explicitly out of scope?** Write it down; scope creep in a
  safety-critical path is how a 1.5-day story becomes a week.
- **Is the acceptance criterion testable as written?** "Works correctly" is
  not. If it is not falsifiable, propose a falsifiable rewrite to the owner;
  the tracker changes when the owner agrees, and the edit clears the
  approval columns.

> The 23 Dec 2026 review found 24 of M1's 52 open stories with no criteria,
> and criteria the lifecycle had written or rewritten itself with no owner
> sign-off. The owner's answer (OQ-23): Claude proposes, the owner approves,
> and an unapproved story waits while other work goes on.

**Exit gate:** DoR satisfied (or a correction recorded), criteria are
falsifiable and owner-approved, scope boundary written.

---

## Phase 2 — Research and blocker resolution

**Do this before designing, not when stuck.**

### The research standard

- **Primary sources first** — the vendor's own docs and forum, the installed
  package, the actual regulation. Then aggregators.
- **Triangulate anything that becomes code.** Two sources agreeing is weak;
  two disagreeing is *information*, and the disagreement usually encodes a
  real distinction.

  > The NSE 2026 holiday list needed three publications. Two disagreed — one
  > omitted Guru Nanak Jayanti, the other the Maharashtra election closure.
  > The explanation mattered: one was in the annual circular, the other a
  > separate special closure. Both were real.

- **Inspect the installed artifact, not the documentation.** Two blockers here
  closed by reading the SDK on disk. One "unfixable" CVE closed by discovering
  a version pin was declarative rather than a runtime requirement.
- **Record the date.** Regulatory and API facts expire.

### Blocker protocol

A blocker is something that **cannot be resolved by writing code**. Not hard —
impossible.

1. **Research it properly before escalating.** Most "blockers" are
   unresearched questions.
2. **Escalate only what genuinely needs the user:** money, credentials,
   identity, a business decision.
3. **De-risk what you cannot resolve.** If procurement is required, build the
   one-command check that answers it the day it arrives.
4. Record it in the `Blockers` sheet: what it blocks, what would resolve it,
   who owns it.

**Exit gate:** every fact the design depends on is either verified or recorded
as an explicit assumption with its risk.
