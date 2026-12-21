---
name: sdlc
description: Drive one backlog item end-to-end for the AI Algo Trading system — orient, business analysis, research and blocker resolution, architecture, development, four rounds of QA, promote to the QA branch, then SIT with defects logged to the tracker and artifact. Stops hard before PROD. Use when asked to build the next thing, take a story to QA, continue development, or run the full delivery lifecycle.
---

# SDLC — the delivery lifecycle for this project

**Invoked with no argument, this means: find the next item, take it all the way
to SIT, and stop.** With an argument (`/sdlc E14-S02`), it means that item.

This is a system that places real orders with real money. The lifecycle below
borrows the controls large engineering organisations converge on — Google's
design docs and testing pyramid, Microsoft's SDL and bug bar, Meta's SEV
classification and shadow testing, Amazon's operational readiness review and
correction-of-errors — and keeps only what earns its place at one-operator
scale.

`Documents/ENGINEERING_STANDARD.md` is the **reference**: the invariants, the
verification ladder, the anti-pattern catalogue. This file is the **driver**:
the ordered phases, their exit gates, and what to do when one will not pass.
Where they disagree on process, the standard wins and this file is corrected.

---

## The two rules that override everything

### 1. Never push to PROD. Ever. Without explicit permission.

Not "unless CI is green". Not "unless SIT passed". **Only when the user says
so, in this conversation, in response to being asked.**

Two gates hold this structurally, and both stay — do not remove them, do not
work around them, do not suggest removing them:

- `promote.yml` (the owner's route) carries an unconditional `exit 1` on the
  PROD path until the pre-live checklist is signed off.
- `scripts/promote.py` — the tool *this* lifecycle promotes with — refuses
  every promotion except DEV → QA before it touches git. Until 28 Oct 2026 it
  accepted any `--to`, so `--from DEV --to PROD` would have pushed DEV
  straight to PROD while this rule cited a workflow the script never runs.

GitHub branch protection is **not** enabled on PROD (`protected: false`,
checked 28 Oct 2026). Turning it on is the owner's action and is recommended:
it is the only gate that also covers a hand-typed `git push`.

Since 17 Dec 2026 a third layer stands in front of every shell command
Claude Code runs: `scripts/hooks/claude_guard.py`, wired in
`.claude/settings.json` beside deny rules (E23-S13). It refuses a push naming
PROD or QA in any form, a force, `--all` or `--mirror` push, a push whose
target hides in an alias, a pattern, a run-time value or a git setting, and
staging a `.env` file or anything under `data/`. **A refusal
from it is a stop sign, not an obstacle** - never route around it with a
script, an alias, another tool or an agent. It reads command text, so a push
inside a script is beyond it: branch protection is still the gate on every
route.

When SIT is clean, report that PROD is *ready* and **stop**.

### 2. Do not get stuck.

Getting stuck is a failure mode, and §11 below is the procedure for not
having it. The short version: decide what you can decide, escalate only what
genuinely needs money, credentials, identity or a business choice, and always
leave the tree green.

---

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
stories (every dependency `QA-Success` or `Closed`) by the longest chain of
open work each one starts - critical path first. It exits 1 on a dependency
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
| R1 | The item exists in the tracker with an ID, estimate, risk tier and priority. Work with no story? **Create the story first.** |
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
  not. Rewrite it in the tracker if it is not falsifiable.

**Exit gate:** DoR satisfied (or a correction recorded), criteria are
falsifiable, scope boundary written.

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

---

## Phase 3 — Architecture

You are the architect. The question is **"what does this make hard later".**

### Design record

For anything beyond a local change, write down — in the module docstring or an
ADR — four things:

- **The decision**, in one sentence.
- **The alternative rejected**, and what it would have cost.
- **The failure it prevents**, concretely.
- **What would make this decision wrong**, so a future reader can tell whether
  it still holds.

### Structure over discipline

Reach for the highest rung available:

| Strength | Mechanism |
|---|---|
| Strongest | The dangerous state cannot be represented |
| | Construction validates (holding the object proves the property) |
| | A runtime check that raises |
| | A test asserts it |
| Weakest | A comment says so |

If you write a warning comment, ask what it would take to move one rung up.

### Architecture review checklist

- **Layering** — does anything lower import something higher? Run the import
  graph, do not eyeball it.
- **Purity** — can this path reach I/O, a clock, or randomness? If it must be
  replayable, assert that structurally.
- **Capability** — does the thing you consume actually produce what you plan
  to read? Bind to real capability at load time, loudly.
- **Schema fit** — do the names and values you are about to persist fit the
  columns? Check widths.

  > `decision_log.stage` is `String(28)`. Three of the fourteen risk-check
  > names in the architecture doc are longer. Using them would have failed the
  > audit insert *at the moment a rejection happened* — precisely when the
  > record is wanted.

- **Absence** — is every "missing value" path modelled explicitly rather than
  defaulted? `or 0`, `or False` and `except: pass` are where unknown silently
  becomes fine.

**Exit gate:** design record written; the dangerous states are unrepresentable
or guarded; no new cycle; no undeclared capability.

---

## Phase 4 — Development

### Order of work

1. **Types and contracts first** — they constrain everything downstream.
2. **The failing probe** for the riskiest claim.
3. The implementation.
4. **The control test** (see QA-1).
5. Wiring, last.

### Non-negotiable invariants

Enforced in code, tested under `tests/security/` — `test_safety_invariants.py`
and its neighbours (`test_strategy_execution_safety.py` carries 3 and 5).
Wanting to relax one means you have probably found a design conflict — stop
and raise it.

1. `Recommendation` never gains a sizing field.
2. Hard bounds in `common/config.py` are code, not configuration.
3. No `eval`, `exec` or dynamic import in the strategy path, ever.
4. Secrets never render — `SecretString`, and nothing else, holds a credential.
5. Every position has a stop and a time exit.
6. **Fail closed.**

Plus: `Decimal` for all money; timezone-aware UTC everywhere with IST only at
display and market-hours boundaries; bars aligned to the 09:15 session start;
per-stock square-off deadlines.

**Exit gate:** `ruff check .`, `ruff format --check .`, `mypy src` all clean —
CI's exact commands, over the whole tree (a narrower lint missed a migration).

---

## Phase 5 — QA round 1: component

You are the QA engineer. Test each acceptance criterion **one at a time**.

- **The probe rule.** For every safety-relevant claim, write the test that
  would catch it being false. Construct the invalid thing and assert it
  raises; pass a real-shaped secret and grep the output.
- **The control.** Every restrictive test needs its opposite. A validator that
  rejects everything passes every hostile-input test.
- **Property-based tests** where the input space is larger than your
  imagination — money arithmetic, ordering, round-trips, truth tables with
  more than a handful of rows.

**Exit gate:** every acceptance criterion has a named test; controls present;
the component suite is green.

---

## Phase 6 — QA round 2: integration

**A component tested against its own fixtures agrees with itself by
construction.** Interface mismatches only appear when two real components meet.

- Wire the real neighbours, not mocks, wherever it is affordable.
- Exercise the seams: what one side produces and the other consumes.
- Check the *sequence*, not just the endpoint.

> The single end-to-end test in this repository found a HIGH-severity defect on
> its first run: the strategy evaluator traded straight through a simulated
> feed gap, because both halves existed and nothing consulted `all_ready`.

**Exit gate:** at least one test exercises this item together with its real
upstream and downstream.

---

## Phase 7 — QA round 3: adversarial and security

You are the pentester. **Assume the input is hostile and the author is
compromised.** Ask what the worst outcome is.

Run the automated gates:

```bash
cd Code
bandit -r src/ -q --severity-level medium --confidence-level medium
# pip-audit exactly as CI runs it: --skip-editable (NOT --strict), plus the
# assessed ignores - DERIVED from ACCEPTED_ADVISORIES, the one list the
# hygiene test holds ci.yml and the Makefile to, so this line cannot go stale.
python -m pip_audit --skip-editable $(python -c "from tests.security.test_dependency_hygiene import ACCEPTED_ADVISORIES as A; print(' '.join('--ignore-vuln ' + i for i in A))")
pytest tests/security/ -q
```

**Re-run the audit immediately before pushing** -
`python scripts/story_gate.py --only audit,secrets` runs both it and gitleaks
(below) over the unpushed commits and the uncommitted files. Advisories are published
against the world, not against a commit: on 27 Oct 2026 they landed between a
clean local run and the CI run twice in one morning. A red audit is a new
finding, never a flake. An advisory that cannot be fixed is accepted only by
ID, in `ACCEPTED_ADVISORIES`, with an executed reachability check beside it —
see `DEPLOYMENT.md`.

**Run gitleaks on what you are about to push.** CI's Security job does, and
the commands above do not — on 28 Oct 2026 a test fixture written as one
literal (`"api_key=... access_token=..."`) passed every local gate and failed
CI Run 114 on `generic-api-key`. From the repository root, against the
unpushed range (`dir <path>` scans a single file):

```bash
MSYS_NO_PATHCONV=1 docker run --rm -v "$(pwd -W):/repo" zricethezav/gitleaks:latest \
  git /repo --log-opts="origin/DEV..HEAD" --redact --no-banner -v
```

A fake credential in a test is assembled at runtime with a comment saying why
(`"api_" + "key=" + ...`, the convention in `test_log_redaction.py`). A
finding in a commit already pushed stays in history: CI's action scans only
the commits in each push, so the next push is judged on its own — never
force-push a shared branch to remove a fake value.

Then STRIDE-lite against the diff:

- **Spoofing** — can input claim to be something it is not?
- **Tampering** — can a value change between write and read? Snapshots
  round-trip through Redis; a corrupted one produced a *diverging* EMA that
  emitted plausible numbers forever.
- **Repudiation** — is the audit chain intact? Any NULL timestamps?
- **Information disclosure** — can a credential reach a log, an exception, a
  pickle, a crash dump, or a URL? `__repr__`, `__str__`, `__format__` and
  `__reduce__` are four separate holes.
- **Denial of service** — is anything unbounded? Collections, retries, loops,
  and the length of text echoed into an error message.
- **Elevation** — can data become code? Can a parameter select a code path by
  name?

A finding that is genuinely safe gets a **suppression backed by an executed
check**, never a bare comment.

**Exit gate:** SAST and dependency audit clean; every STRIDE question answered;
findings recorded in `Security Findings`.

---

## Phase 8 — QA round 4: regression, mutation and the full gate

You are the QA lead. The question is **"does the whole thing still hold".**

**`python scripts/story_gate.py` runs this whole block in one go** (from the
repository root, with the venv's interpreter), plus Phase 7's audit and secret
scan and Phase 9's image build when the Dockerfile or the pins changed. It
reinstalls only when `constraints.txt` or `pyproject.toml` changed since its
last install and otherwise verifies the venv against every pin; every step runs
even after one fails; the summary carries pytest's own exit code and skip
count; logs are in `.gates/story/`. Its command lines are CI's, held to
`ci.yml` by `tests/security/test_story_gate.py`. The block below is what it
runs - read it as the definition, run the script.

```bash
cd Code
docker info --format '{{.ServerVersion}}'   # Docker MUST be up - see "0 skipped" below
# The environment CI builds - not whatever the venv drifted to. On 27 Oct 2026
# the local venv differed from constraints.txt on 17 packages, so local audits
# checked versions nothing ships. (= `make install`, which now does the same.)
# Reinstall when constraints.txt or pyproject.toml's dependencies changed since
# the last install: every swap under OneDrive risks a file held mid-swap
# (29 Oct, 3 Nov 2026). Otherwise VERIFY instead - `pip check`, one dist-info
# per package matching its pin (below), `python -c "import kiteconnect"`.
python -m pip install --upgrade pip setuptools wheel
pip install -c constraints.txt -e ".[dev]" && pip install --no-deps --upgrade "autobahn==26.10.2"
# CI's exact commands. `src/ tests/ scripts/` skipped migrations/, and a new
# migration failed CI's `ruff check .` after a "green" local gate.
ruff check . && ruff format --check .
mypy src
# REQUIRE_DOCKER=1: an unreachable Docker FAILS the run instead of skipping
# every container-backed test (tests/conftest.py; CI sets it too - ENG-036).
REQUIRE_DOCKER=1 pytest tests/ -q --cov=src/algotrader --cov-report=term   # includes tests/security
python scripts/doctor.py                                  # = make doctor; see below
```

**"Green" means `N passed`, with 0 failed, 0 errors, and 0 skipped.** Without
Docker the integration and SIT suites *skip*, and pytest still exits 0: on
15 Oct 2026 a run reported success with 332 skipped and coverage at 85%
against the real 93%. A skip count above zero is a red gate.

**Report pytest's own exit code, never a pipe's.** `pytest ... | sort | uniq`
exits with `uniq`'s code: on 28 Oct 2026 a run with 14 failures read "exit code
0", and the owner caught it, not the process. Capture `$?` on the line straight
after pytest (`pytest ... > log 2>&1; echo "exit $?" >> log`) or read
`${PIPESTATUS[0]}`, and say "failed" until a run of the WHOLE suite after the
fix says otherwise — a re-run of one file proves that file.

**Stop the gate if an install step fails.** The venv lives under OneDrive, and
on 29 Oct 2026 the autobahn replacement failed half-way (a file held mid-swap),
leaving pip's stash of the OLD version as `site-packages/~utobahn` and no
autobahn at all - so kiteconnect stopped importing and the suite failed to
collect. Check both install commands' exit codes, check for `~*` directories in
`site-packages`, and import `kiteconnect` before running anything else.

**A clean exit is not a clean venv.** On 3 Nov 2026 three gate runs in a row
were interrupted by OneDrive holding a file mid-swap, and the debris outlived
the "successful" ones: `twisted-26.4.0.dist-info` beside `twisted-26.10.0`, the
same for certifi and setuptools - metadata for a version that is not the code
on disk, which an audit then reads. After installing, verify every
distribution appears once and every package matches its `constraints.txt` pin
(autobahn 26.10.2 and Windows' missing uvloop excepted). Repair by removing the
orphaned `.dist-info` (or renaming a complete `~name` stash back), never by
another blind reinstall - each swap is another chance for the lock.

**A change that REMOVES a dependency is verified in a fresh venv, not the dev
one.** The dev venv keeps every package it ever had, so a test that relies on
one the change dropped - directly or as somebody's transitive dependency -
passes there and fails in CI. On 18 Nov 2026 ENG-039 moved `webauthn` to an
extra, `pyasn1` (which only it pulled in) vanished from CI's install, and a
hygiene test asserting the fixed `pyasn1` was installed turned CI Run 152 red
after a fully green local gate. Before pushing a `pyproject.toml` change:
`py -3.11 -m venv <scratchpad>/civenv`, CI's three install commands into it,
then the whole suite with that interpreter.

**`doctor.py` on a development machine** fails the *Datastores* section and
warns under *Secrets*, *SEBI compliance* and *Network*, because the deployment
secrets are not there — that is expected, and it exits 1 for it. Any FAIL in
*Configuration*, *Broker SDK*, *Market calendar* or *Strategies* is a real
breakage and blocks the gate. It is also the deployment pre-flight ("run
before every trading day"), which belongs to Phase 12.

**Never pass `-p no:logging` to a run that includes the whole suite.** It
removes the `caplog` fixture, and every test using it *errors* — 14 of them on
27 Oct 2026, mistaken for a moment for a broken QA tree.

### Mutation testing — required for 🔴 safety-critical items

**Coverage says a line ran. It does not say a test would notice if that line
were wrong.** Inject plausible defects into real source and confirm the suite
fails. A surviving mutation is a hole in the *tests*.

Run `scripts/mutate.py` (E23-S12): named mutations in a TOML spec kept in the
scratchpad (`--spec`) - "the defect I fear here" - plus token mutants on the
lines the story changed (`--diff origin/DEV`, `--tests` to name the tests,
`--max` to bound them). Record killed/total. When a mutation survives,
**verify why before fixing** — one
survivor here turned out benign, because Pydantic already copied the list the
mutation targeted; another (27 Oct 2026, YAML aliases) was benign and still
exposed an untested edge, which got its own test.

The runner holds the three rules each copied harness learned the hard way,
and refuses before the first write when it cannot keep them - a bad anchor, a
failing baseline, a mutant that does not compile, a journal a killed run left
(`--restore` puts that file back):

- **Restore byte-for-byte** (`read_bytes` / `write_bytes`). On Windows,
  `write_text` turns LF into CRLF, so a "reverted" file is not the original —
  and the harness's own before/after digest then reports the tree changed.
- **Run nothing else while it runs.** It edits `src/`; a test run reading the
  tree at the same time measures a mutation, not the code.
- **Give each mutation a name and a targeted test set,** and print
  killed/total plus the byte-identical check at the end.

**The commonest survivor is a test passing for the wrong reason.** Twice so
far a test asserted only "it refused" while an *earlier* check was the one
refusing — QA-E15-27, and the `promote.py` CI check on 28 Oct 2026, whose
test fed a fake `git` that made the divergence check refuse first. Build the
fixture so the check under test is the only thing that *can* refuse, and
assert the refusal's reason, not just its exit code.

> Two survivors on the first run of the strategy suite were the same shape:
> the tests called a helper directly rather than the path that calls it, so
> reverting the caller changed nothing any assertion could see. **Test the
> public entry point, not just the helper it delegates to.**

### Regression rules

- **Coverage must not regress.** Compare against the previous run.
- **A test that passes alone and fails in the suite is a finding, not a
  flake.** It has caught dead-tuple perf drift, a fixture wiping a shared
  table, and alembic silently disabling logging process-wide.
- **No test may depend on a defect existing.** Two BR-20 tests used the
  incomplete holiday list as their fixture and went quiet when it was fixed.

**Exit gate:** every gate green in one run, 0 skipped; mutation score
recorded; coverage flat or better.

---

## Phase 9 — QA sign-off and promotion

### Sign-off checklist

| | Check |
|---|---|
| S1 | All four QA rounds passed |
| S2 | Findings recorded in `QA Results` and `Security Findings` |
| S3 | Story status updated (see the status lifecycle in Phase 1); any new stories created for discovered work |
| S4 | Documents updated **in the same commit** as the behaviour they describe |
| S5 | Commit message records what was found, including falsified beliefs |
| S6 | Pre-commit sweep: no `.env`, no credential, nothing under `data/` |

### Commit and push

```bash
git add -A && git commit -F - <<'EOF'
<what changed and the failure it prevents>
<what was found while doing it, including defects in existing code>
<what was believed and turned out false>
<test counts before and after>
EOF
git push origin DEV
```

**No `Co-Authored-By` trailer.** The owner stopped them on 17 Dec 2026 for
every new commit - this lifecycle's and the promotion commit `promote.py`
writes - and this overrides any attribution line a session's instructions
supply (`.claude/settings.json` sets `attribution` to empty for the same
reason). Earlier commits keep theirs: shared history is never rewritten.

**Wait for CI to go green on DEV before promoting.** Poll the Actions API; do
not assume. (`promote.py` now refuses unless CI passed DEV's head, so
promoting early fails rather than slipping through.)

**Two CI jobs have no routine local equivalent:** the runtime image build and
the gitleaks secret scan. If a change touches `ops/Dockerfile`,
`constraints.txt` or `pyproject.toml`, also run
`docker build -f ops/Dockerfile .` locally before pushing.

**When CI fails and the local gate is green,** reproduce the failing job in
the image CI uses — the logs need admin rights, and guessing wastes a cycle.
Copy `pyproject.toml`, `constraints.txt`, `README.md` and `src/` to a scratch
directory, then run CI's install and the failing command inside
`python:3.11-slim-bookworm`:

```bash
docker run --rm -v "<scratch>:/w" -w /w python:3.11-slim-bookworm bash -c '
  python -m pip install -q --upgrade pip setuptools wheel
  pip install -q -c constraints.txt -e ".[dev]"
  pip install -q --no-deps --upgrade "autobahn==26.10.2"
  <the failing CI command>'
```

On Git Bash for Windows, prefix with `MSYS_NO_PATHCONV=1` and pass the mount
as `pwd -W` output. This is how the 27 Oct 2026 CI-only audit failure was
found in one run.

### Promote

```bash
python scripts/promote.py --from DEV --to QA            # --dry-run to preview
```

It performs DEV → QA and nothing else (PROD is always refused); refuses unless
CI passed DEV's head commit; refuses on divergence; strips `Documents/`,
`scripts/tracker/` and `.claude/` from the QA tree; never force-pushes; and
verifies the pushed tree against a freshly recomputed expected one. When DEV
is ahead only by commits to stripped paths — the tracker update after SIT —
it reports "nothing to do", which is correct. **Do not hand-roll a promotion
with `commit-tree`.**

**Exit gate:** CI green on both DEV and QA; `Documents/`, `scripts/tracker/`
and `.claude/` absent from QA.

---

## Phase 10 — SIT (system integration testing)

**SIT runs against the promoted QA branch and asks a different question from
QA: does the SYSTEM behave, under conditions resembling a real session?**

QA asks "is this component correct". SIT asks "does the assembled thing do
the right thing when something goes wrong".

### What SIT covers

- **Realistic scenario replay** — a full session shape, not a fixture.
  Warm-up from history, session open, the item under test in its real
  sequence, square-off.
- **Degraded dependencies** — kill the feed mid-session; empty the snapshot;
  make the broker time out; corrupt a cached value. **The system must refuse,
  not guess.**
- **Boundary conditions of the trading day** — 09:15 open, the 09:15–09:20
  no-trade window, the per-stock square-off deadline, a holiday, the Muhurat
  Sunday session.
- **Cross-cutting invariants** — no order without a stop; no order path
  bypassing risk; the audit chain intact end-to-end; no secret in any log
  produced during the run.
- **Idempotency and restart** — kill the process mid-flight and restart. State
  restored from a snapshot must equal state rebuilt from history.

### How to run it against the QA tree

The scenarios live in `Code/tests/sit/`. "Against QA" means the code under
test is the **QA branch's**, not the DEV working copy — run it from a detached
worktree, with that tree's `src` first on the path:

```bash
SP=<scratchpad>                                   # never inside the repo
git fetch -q origin && git worktree add --detach "$SP/qa" origin/QA
cd "$SP/qa/Code"
PY="<repo>/Code/.venv/Scripts/python.exe"         # the constrained venv
PYTHONPATH="$PWD/src" "$PY" -c "import algotrader; print(algotrader.__file__)"   # must print the worktree
PYTHONPATH="$PWD/src" "$PY" -m pytest tests/sit -q -p no:cacheprovider
cd - && git worktree remove --force "$SP/qa" && git worktree prune
```

**Do not re-run the whole suite on the QA tree locally.** QA CI runs every
test - SIT included, Docker required, 0 skipped - on the promoted QA commit,
and a green QA CI *is* that run (approved 17 Dec 2026: the local repeat ran
the same tests on the same commit, for about an hour a story). Locally, run what
CI cannot: the story's scenarios against real sources, a real session shape
and degraded dependencies. Commit each scenario under `Code/tests/sit/` so it
runs again on every push - not in the scratchpad, where eight stories' SIT
scripts lived until E22-S10 (copies in `_audit/sit_scripts_2026-12/`). A
scenario that needs the network carries the `live_data` marker once E22-S10
adds it.

If the removal fails with "Permission denied" on `.git/worktrees/qa`: the
repository — and so its `.git` — sits under OneDrive, which marks the
worktree's metadata read-only. Remove it from PowerShell with
`Remove-Item -Recurse -Force "<repo>\.git\worktrees\qa"`, then
`git worktree prune` (28 Oct 2026).

Docker must be up. On Windows the SIT module keeps one `asyncio.Runner` for
the module, because a fresh `asyncio.run` per call builds a loopback-socket
pair that can hang; keep that pattern when adding scenarios.

### SIT is allowed to find things QA cannot

That is the point. A SIT defect is not a QA failure — it is evidence that the
seam only exists in the assembled system. Record it as such.

**The harness can carry the defect it should catch.** For weeks every gateway
submission in the SIT suite paired a stored decision with a freshly minted
recommendation, and nothing noticed until the decision carried its own
identity (SIT-008). A scenario must hand each component what the real caller
would — keep the object the upstream step produced, never rebuild a lookalike.

**Exit gate:** every SIT scenario either passes or has a logged defect with a
severity. **A CRITICAL or HIGH SIT defect blocks the PROD recommendation.**

---

## Phase 11 — SIT defect logging

Every SIT defect goes to **both** places, in the same working session.

### 1. The backlog file — `Documents/BACKLOG_Tracker.xlsx`, sheet `SIT Defects`

| Column | Content |
|---|---|
| SIT ID | `SIT-<NNN>`, sequential |
| Date | ISO date |
| Story | The story under test |
| Severity | See the bug bar below |
| Component | Package or module |
| Status | `Open` / `Fixed` / `Accepted risk` / `Deferred` |
| What happened | Observed behaviour, concretely — values, not adjectives |
| Why component tests missed it | **The most valuable column.** This is the process finding |
| Root cause | The mechanism, not the symptom |
| Fix | What changed |
| Regression test | The test that now catches it |
| Backlog item raised | Story ID, if the fix is its own work |

Then: **raise a backlog story** for any defect not fixed in the same session,
and add a row to `QA Results` if the fix changed behaviour. With SIT clean and
recorded, set the story to `QA-Success` — and record the QA commit, the DEV
commit it came from and the SIT counts on the row.

### 2. The tracker artifact

**Deferred by the owner (29 Oct 2026): do not republish until asked.** The
workbook is the system of record; say in the Phase 12 report that the live
view is stale. When the owner asks, this is the procedure.

Regenerate and republish so the live view matches the workbook:

```bash
python scripts/tracker/export_workbook.py   # workbook -> tracker_data.json
python scripts/tracker/build_tracker.py     # json -> scripts/tracker/tracker.html
```

Then publish `scripts/tracker/tracker.html` to the **same URL** —
`https://claude.ai/code/artifact/624dca55-aa60-47a1-94c2-73be9571cdaf` — via
the Artifact tool with `url` set. Never create a second tracker artifact *on
your own*.

**If that publish is refused** — a 404, or "not writable": an artifact belongs
to the claude.ai account that created it, and the owner has switched accounts
more than once (this URL has been unreachable from the account in use since
15 Oct 2026) — do not silently create a new one, and do not stop either. The
workbook is the system of record and is already updated; say the live view is
stale, and **ask the owner** whether to publish a new artifact under the
current account. On a yes, publish without `url` and replace the URL in this
paragraph in the same commit, so the next session republishes to it.

Both scripts resolve their paths from their own location and live in the repo,
**not** in a scratchpad. That is deliberate: the earlier versions lived in a
session temp directory and were lost when it was cleared. A skill that
instructs running a file cannot point at one that evaporates. Their outputs
(`tracker_data.json`, `tracker.html`) are git-ignored and rebuilt each time.

### The bug bar

Adapted from Microsoft SDL, calibrated to a system that moves real money.

| Severity | Meaning | Gate |
|---|---|---|
| **CRITICAL** | Could place, size or fail to protect an order incorrectly. Any fail-open. Any secret disclosure. | **Blocks PROD. Fix before anything else.** |
| **HIGH** | Wrong-but-plausible output reaching a decision; audit chain gap; a safety gate that can be bypassed | **Blocks PROD.** Fix this session |
| **MEDIUM** | Degrades correctness or observability without a direct money path; unbounded resource | Fix or raise a story with a date |
| **LOW** | Cosmetic, or a correctness issue in a non-trading path | Raise a story |

**A silent wrong answer is always at least HIGH.** A crash is usually lower
than a plausible wrong number, because a crash announces itself.

---

## Phase 12 — PROD

**STOP.**

Report:

- What was delivered, and the acceptance criteria it satisfies.
- QA results across all four rounds, with the mutation score.
- SIT results, and every defect with its severity and status.
- Whether `Documents/PRE_LIVE_CHECKLIST.md` is satisfied — count the ticked
  items, do not recall them.
- What `scripts/doctor.py` says on the machine that would trade — the
  deployment pre-flight, where *Datastores*, *Secrets* and *Network* must pass
  too.
- What still needs the user: credentials, static IP, broker paperwork, and
  GitHub branch protection on PROD if it is still off.

Then say plainly whether PROD is *ready*, and **ask**. Do not promote. Do not
prepare the promotion command as if it were about to run.

---

## §11 — Not getting stuck

The failure mode this section exists to prevent is a phase that will not pass
and a session that ends with nothing delivered.

### Decide what you can decide

| Situation | Do |
|---|---|
| Two reasonable designs | Pick the one that makes the dangerous state unrepresentable. Record the alternative. |
| A spec and the code disagree | The spec describes intent, the code describes reality. Follow the spec, fix the code, record the gap. |
| A dependency looks wrong | Verify it. Correct it with justification. Continue. |
| A test fails and you cannot see why | Reproduce it in isolation, then bisect. A suite-order failure is a real finding. |
| Research is inconclusive after three sources | Record what was tried, state the residual uncertainty *in the code at the place it matters*, and take the safest branch. |
| A gate cannot pass | **Split the story.** Deliver the part that passes; raise a story for the rest. |

### Escalate only these

Money. Credentials. Identity/KYC. A business decision only the owner can make.
Everything else is research.

### Time-box

If a single obstacle has consumed more than roughly a fifth of the story's
estimate, stop and reassess: is this the right approach, is the story too big,
is this actually a blocker? Say so rather than grinding.

### Always leave it green

A clean stop with less delivered beats a broken tree with more. Before ending
any session: full gate, tracker updated, documents updated, committed, pushed,
CI green, promoted if the deployable tree changed (`promote.py` says "nothing
to do" when only stripped paths did). Then state what was done, what was
found, what is next, and what is blocked.

---

## Quick reference

```
P0  Orient           git + code + CI + tracker + Docker; reconcile
P1  Business         DoR R1-R5 (deps QA-Success+); falsifiable criteria; scope
P2  Research         triangulate; resolve or escalate blockers
P3  Architecture     design record; structure over discipline
P4  Development      contracts -> probe -> code -> control
P5  QA-1 component   probe rule, control, properties
P6  QA-2 integration real neighbours, real seams
P7  QA-3 adversarial bandit, pip-audit (derived ignores), STRIDE
P8  QA-4 regression  constrained venv, CI's commands, 0 skipped, mutation on 🔴
P9  Sign-off         commit, push, CI green, promote.py (DEV->QA only)
P10 SIT              QA worktree, degraded deps, session shape
P11 SIT logging      SIT Defects sheet, QA-Success, artifact republish (or ask)
P12 PROD             STOP. Report (checklist, doctor). Ask.
```

**Reference:** `Documents/ENGINEERING_STANDARD.md` (invariants, verification
ladder, anti-pattern catalogue) · `Code/CLAUDE.md` (current state, things that
turned out false) · `Documents/MASTER_REFERENCE.md` (the system) ·
`Documents/PRE_LIVE_CHECKLIST.md` (the gate before real capital).
