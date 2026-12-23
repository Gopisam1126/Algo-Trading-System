---
name: sdlc
description: Drive backlog items end-to-end for the AI Algo Trading system — orient, business analysis, research and blocker resolution, architecture, development, four rounds of QA, promote to the QA branch, then SIT with defects logged to the tracker. One story, a batch of stories in sequence, or parallel lanes in worktrees. Stops hard before PROD. Use when asked to build the next thing, take a story to QA, continue development, or run the full delivery lifecycle.
disable-model-invocation: true
---

# SDLC — the delivery lifecycle for this project

**Invoked with no argument, this means: find the next item, take it all the way
to SIT, and stop.**

- `/sdlc E14-S02` means that item.
- `/sdlc batch N`, or `/sdlc E11-S04 E11-S05 ...`, means N stories in sequence,
  each through every phase, with one report at the end.
- `/sdlc lanes E11-S04 E14-S11` means 2-3 independent stories at once, each in
  its own worktree. Integration, promotion, SIT and tracker writes happen one
  lane at a time.

Before a batch or lanes, read `references/batch-and-lanes.md`. Neither mode
skips a phase: the owner declined a lighter process for low-risk stories
(17 Dec 2026).

This is a system that places real orders with real money. The lifecycle below
borrows the controls large engineering organisations converge on — Google's
design docs and testing pyramid, Microsoft's SDL and bug bar, Meta's SEV
classification and shadow testing, Amazon's operational readiness review and
correction-of-errors — and keeps only what earns its place at one-operator
scale.

`Documents/ENGINEERING_STANDARD.md` is the **reference**: the invariants, the
verification ladder, the anti-pattern catalogue. This file is the **driver**:
the ordered phases, their exit gates, and what to do when one will not pass.
Each phase's full procedure is in `references/`: its commands, its reasons, and
the incidents behind each rule. **Read the phase's reference file before
starting the phase**, every time, not from memory. Where they disagree on
process, the standard wins and this file is corrected.

---

## The two rules that override everything

### 1. Never push to PROD. Ever. Without explicit permission.

Not "unless CI is green". Not "unless SIT passed". **Only when the user says
so, in this conversation, in response to being asked.** When SIT is clean,
report that PROD is *ready* and **stop**.

These gates hold it. All of them stay: do not remove them, do not work around
them, do not suggest removing them.

- `promote.yml` carries an unconditional `exit 1` on the PROD path.
- `scripts/promote.py` refuses every promotion except DEV → QA before it
  touches git.
- `scripts/hooks/claude_guard.py` and the deny rules in `.claude/settings.json`
  refuse:
  - a push naming PROD or QA in any form;
  - a force, `--all` or `--mirror` push;
  - staging `.env` or anything under `data/`.

  **A refusal is a stop sign, not an obstacle.** Never route around it with a
  script, an alias, another tool or an agent.

GitHub branch protection on PROD is off. Turning it on is the owner's action
and is recommended: it is the only gate that also covers a hand-typed push.
The history of each gate is in `references/promotion.md`.

### 2. Do not get stuck, and do not guess.

Getting stuck is a failure mode, and §11 below is the procedure for not
having it. The short version: decide what you can decide, escalate only what
genuinely needs money, credentials, identity or a business choice, and always
leave the tree green.

A requirement is a business choice. A missing, contradictory or untestable
acceptance criterion, business rule, threshold or NFR number is never
researched into existence or decided in code: stop that item, write the
question in its row's `Comments` cell and in the report, and take the next
ready item. In a
batch the item waits and the batch goes on. Moving to other work is how you
avoid getting stuck; inventing the answer is not. (Owner, 23 Dec 2026, review
CL5.)

---

## Rules for every phase

- **Ground truth, not memory.** Code first, then the tracker, then CI. Never a
  previous turn's summary.
- **Green means `N passed`, with 0 failed, 0 errors and 0 skipped.**
- **Report pytest's own exit code, never a pipe's.** Say "failed" until a
  whole-suite run after the fix says otherwise.
- **The six invariants (Phase 4) are never relaxed.** Wanting to relax one is a
  design conflict: stop and raise it.
- **Commits carry no `Co-Authored-By` trailer and no other AI build marker**
  (owner, 17 and 23 Dec 2026). A commit never holds a `.env`, a credential, or
  anything under `data/`.
- **Never force-push a shared branch, and never hand-roll a promotion.**
- **A test that passes alone and fails in the suite is a finding, not a flake.**
- **Run nothing that reads `src/` while `scripts/mutate.py` runs.**
- **Leave a checkpoint at every phase boundary** so a stopped run resumes from
  facts.

---

## The phases

### Phase 0 — Orient · `references/orient-and-ready.md`

```bash
git fetch -q origin
git rev-parse origin/DEV origin/QA HEAD | cut -c1-7    # NOT --short: it takes one revision
git status --short
python scripts/promote.py --from DEV --to QA --dry-run # is anything DEPLOYABLE unpromoted?
python scripts/tracker/next_story.py --milestone M1    # which story next; exit 1 = fix the graph first
docker info --format '{{.ServerVersion}}'              # the integration and SIT suites need it
```

- Check CI on the public Actions page, not the API, which has an hourly quota
  that `promote.py` needs.
- Check what is built: an `__init__.py`-only package is empty.
- Reconcile the tracker with the code. The code is right; record the
  correction.

**Exit gate:** you can state, in one sentence each, what is built, what is
next, and what is blocking. If a previous run left work unpromoted or CI red,
that is the next item.

### Phase 1 — Business analysis · `references/orient-and-ready.md`

Check the Definition of Ready:

- R1: the story exists with an ID, estimate, risk tier and priority, and
  acceptance criteria the owner approved: the owner-only `AC Approved` column
  is filled. `next_story.py` ranks nothing else.
- R2: its dependencies are `QA-Success` or `Closed`.
- R3: no open blocker covers it.
- R4: the governing design document was read this session.
- R5: you can state the acceptance criteria without looking them up.

Verify a wrongly stated dependency and correct it with the reason. Only a
*build* dependency blocks. Write down what is out of scope.

Where R1 fails (criteria missing, vague or not approved) or a criterion is not
falsifiable, propose the criteria or a falsifiable rewrite to the owner. Do not
write, rewrite or reinterpret a criterion in the tracker yourself, and do not
start the item until the owner approves; take the next ready item meanwhile.
Never fill `AC Approved` or `AC Approved By`.

**Exit gate:** DoR satisfied (or a dependency correction recorded), criteria
falsifiable and owner-approved, scope boundary written.

### Phase 2 — Research and blockers · `references/orient-and-ready.md`

- Use primary sources first.
- Cross-check anything that becomes code against a second source.
- Inspect the installed artifact, not its documentation.
- Record the date of each fact.

A blocker is something code cannot resolve. Research it first, and escalate
only what needs money, credentials, identity or a business decision. De-risk
it with a one-command check, and record it in `Blockers`.

**Exit gate:** every fact the design depends on is either verified or recorded
as an explicit assumption with its risk.

### Phase 3 — Architecture · `references/design-and-build.md`

- **Design record:** the decision, the alternative rejected, the failure it
  prevents, and what would make it wrong. A decision that crosses stories,
  changes what another story consumes, or that the owner would notice is an
  ADR in `Documents/decisions/` and the owner's call; update every story it
  affects. A module docstring is enough only for a local decision.
- **Structure over discipline**, strongest first:
  1. the dangerous state cannot be represented;
  2. construction validates it;
  3. a runtime check raises;
  4. a test asserts it;
  5. a comment says so.
- **Review checklist:** layering (run the import graph), purity, capability,
  schema fit, absence.

**Exit gate:** design record written; the dangerous states are unrepresentable
or guarded; no new cycle; no undeclared capability.

### Phase 4 — Development · `references/design-and-build.md`

Work in this order: types and contracts, the failing probe, the
implementation, the control test, wiring last.

The invariants, held under `tests/security/`:

1. `Recommendation` never gains a sizing field.
2. Hard bounds in `common/config.py` are code, not configuration.
3. No `eval`, `exec` or dynamic import in the strategy path, ever.
4. Secrets never render: `SecretString` holds every credential.
5. Every position has a stop and a time exit.
6. **Fail closed.**

Also: `Decimal` for money, timezone-aware UTC, bars aligned to the 09:15
session start, per-stock square-off deadlines.

**Exit gate:** `ruff check .`, `ruff format --check .` and `mypy src` are all
clean: CI's commands, over the whole tree.

### Phases 5-8 — Four rounds of QA · `references/qa.md`

- **QA-1 component:** a named test per acceptance criterion; the probe rule; a
  control for every restrictive test; property tests where the input space is
  large.
- **QA-2 integration:** real neighbours, the seams, the sequence and not just
  the endpoint. At least one test has the real upstream and downstream.
- **QA-3 adversarial:** bandit; pip-audit with ignores derived from
  `ACCEPTED_ADVISORIES`; gitleaks on what you will push; STRIDE-lite against
  the diff. A suppression needs an executed check behind it. Findings go in
  `Security Findings`.
- **QA-4 regression, mutation and the full gate.** Run both from the
  repository root:

  ```bash
  Code/.venv/Scripts/python.exe scripts/story_gate.py
  Code/.venv/Scripts/python.exe scripts/mutate.py --spec <scratchpad>/mutations.toml \
      --diff origin/DEV --tests <the story's tests> --max 40
  ```

  The gate runs CI's own commands in the constrained venv:

  - it reinstalls only when the pins changed, and verifies them otherwise;
  - the whole suite on four workers, with Docker required;
  - coverage and its gate, doctor, the audit and gitleaks;
  - the image build when its inputs changed.

  Every step runs even after one fails. It tests its own tree's code
  (`Code/src` on `PYTHONPATH`), wherever the tree is.

  Mutation is required for 🔴 items. Verify every survivor before fixing it.
  The commonest survivor is a test passing for the wrong reason.

**Exit gate:** each round's findings are recorded. Every gate is green in one
run with 0 skipped, the mutation score is recorded, and coverage is flat or
better.

### Phase 9 — Sign-off and promotion · `references/promotion.md`

No pull-request review precedes DEV: promotion to QA, after every check below
has passed, is the owner's review point (owner, 23 Dec 2026, review OQ-31).
PROD stays under Rule 1.

Sign-off checklist:

- S1: all four QA rounds passed.
- S2: findings recorded.
- S3: the story's status set, and stories raised for any discovered work.
- S4: documents updated in the same commit as the behaviour they describe;
  the story's lessons in `Documents/ENGINEERING_HISTORY.md`.
- S5: the commit message records what was found and what was believed and
  turned out false.
- S6: no `.env`, no credential, nothing under `data/`.

```bash
git commit -F <message>                                 # no trailer
python scripts/story_gate.py --only audit,secrets       # immediately before the push
git push origin DEV                                     # then wait for DEV CI (Actions page)
python scripts/promote.py --from DEV --to QA            # then wait for QA CI
```

If CI fails while the local gate is green, reproduce the job in
`python:3.11-slim-bookworm`. Do not guess: the job logs need admin rights.

**Exit gate:** CI green on DEV and QA; `Documents/`, `scripts/tracker/` and
`.claude/` absent from QA.

### Phase 10 — SIT on the QA tree · `references/sit.md`

The question: does the assembled system refuse rather than guess? Test it
under a real session shape, degraded dependencies, the trading day's
boundaries and a restart.

- Run the story's scenarios from a detached worktree of `origin/QA`, with that
  tree's `src` first on the path.
- Commit each scenario under `Code/tests/sit/`.
- **Do not re-run the whole suite on the QA tree locally.** QA CI's green run
  is that run.

**Exit gate:** every SIT scenario either passes or has a logged defect with a
severity. **A CRITICAL or HIGH SIT defect blocks the PROD recommendation.**

### Phase 11 — Record · `references/sit.md`

1. Log each SIT defect in the `SIT Defects` sheet. Raise a story for any defect
   not fixed this session.
2. Add the `QA Results` rows. With SIT clean, set the story to `QA-Success`,
   with the QA commit, its DEV commit and the SIT counts.
3. Commit the record (no trailer), push, and wait for CI.
   `promote.py --dry-run` then says "nothing to do".

The tracker artifact republish is **deferred by the owner**: say the live view
is stale.

### At a milestone's close — the verification pipeline · `references/milestones.md`

When the story just recorded closes a milestone, run the verification pipeline
over the prose that milestone added, before the Phase 12 report. M1 is the
first full paper-trading day.

- **Never edit `scripts/gates.sh`.**
- Loosening a gate needs the owner's explicit approval and a ledger row.

### Phase 12 — PROD · `references/promotion.md`

**STOP.** Report:

- what was delivered, against which acceptance criteria;
- the four QA rounds, with the mutation score;
- SIT, and every defect with its severity;
- `PRE_LIVE_CHECKLIST.md`'s ticked items, counted rather than recalled;
- what `doctor.py` says on the machine that would trade;
- what needs the owner: credentials, the static IP, broker paperwork, PROD
  branch protection.

Then say plainly whether PROD is *ready*, and **ask**. Do not promote. Do not
prepare the promotion command as if it were about to run.

**Every check the old lifecycle ran before a promotion still runs before a
promotion.** `references/promotion-checks.md` maps each one, phase by phase,
to where it runs now. Change that map in the same commit as any phase.

---

## The bug bar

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
P0  Orient           git + promote dry-run + next_story + CI + Docker; reconcile
P1  Business         DoR R1-R5 (owner-approved AC; deps QA-Success+); propose, never write, AC
P2  Research         triangulate; resolve or escalate blockers
P3  Architecture     design record; structure over discipline
P4  Development      contracts -> probe -> code -> control
P5  QA-1 component   probe rule, control, properties
P6  QA-2 integration real neighbours, real seams
P7  QA-3 adversarial bandit, pip-audit (derived ignores), gitleaks, STRIDE
P8  QA-4 regression  story_gate.py (CI's commands, 0 skipped), mutate.py on 🔴
P9  Sign-off         commit (no trailer), push, CI green, promote.py (DEV->QA only)
P10 SIT              QA worktree, degraded deps, session shape; scenarios committed
P11 Record           SIT Defects, QA-Success, commit; artifact republish deferred
--  Milestone        verification pipeline over the milestone's prose
P12 PROD             STOP. Report (checklist, doctor). Ask.
```

**References in this skill:**

- `references/orient-and-ready.md`: Phases 0-2 in full.
- `references/design-and-build.md`: Phases 3-4.
- `references/qa.md`: Phases 5-8, including the venv lessons and the mutation
  runner's rules.
- `references/promotion.md`: the PROD gates' history, and Phases 9 and 12.
- `references/sit.md`: Phases 10-11, the SIT defect columns and the deferred
  artifact procedure.
- `references/batch-and-lanes.md`: batch mode, parallel lanes, and what is done
  one at a time.
- `references/milestones.md`: the verification pipeline.
- `references/promotion-checks.md`: every pre-promotion check, then and now
  (AC2).
- `references/evals.md`: the scenarios every change to this skill is run
  against, and where the results go.

**Elsewhere:**

- `Documents/ENGINEERING_STANDARD.md`: invariants, the verification ladder,
  the anti-pattern catalogue.
- `Code/CLAUDE.md`: standing guidance and the lessons index.
- `Documents/ENGINEERING_HISTORY.md`: how each package was built, and every
  belief that turned out false. A story's lessons go here.
- `Documents/MASTER_REFERENCE.md`: the system.
- `Documents/PRE_LIVE_CHECKLIST.md`: the gate before real capital.
