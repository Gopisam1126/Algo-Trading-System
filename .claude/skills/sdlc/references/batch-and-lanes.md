# Batch mode and parallel lanes

Approved by the owner on 17 Dec 2026 with the rest of the delivery research,
which also asked for **no lighter process for low-risk stories**. Both modes
change how many stories one run carries. Neither removes a phase or a check.
Every story still goes through Phases 0-11, and each story's promotion is
preceded by every check in `promotion-checks.md`. The PROD rule does not
change: a batch or a set of lanes ends in ONE Phase 12 report and one
question.

Both modes use the owner's Claude usage faster than one story at a time. The
owner's rule is to stop at a safe point near 90% usage. A safe point is a
story boundary: committed, pushed, CI green, promoted, SIT done, recorded. It
can also be a story not yet started. It is never a story halfway through.

---

## Batch mode - `/sdlc batch N`, or `/sdlc E11-S04 E11-S05 ...`

N stories in sequence, each taken all the way through, one report at the end.

**Picking.** With `batch N`, re-run Phase 0 after each story is recorded and
take `next_story.py`'s top story again. The story just made `QA-Success` may
have made another ready, and the ranking changes with it. With named stories,
take them in the order given. If one depends on another in the list, check
with `next_story.py` and put the dependency first.

**Sessions** (owner, 23 Dec 2026, review OQ-33): continue in the same
session. Each story ends committed, pushed, promoted and recorded before the
next starts. Start a fresh session at a milestone boundary, or sooner if
quality drops in a long session.

**Between stories.** Phase 0 again, from ground truth: git, the tracker, CI.
Never start from the previous story's summary. Each story starts on a green
tree. The previous story is committed, pushed, CI green on DEV and QA,
promoted, SIT done and recorded.

**One CI run saved per story.** A story's tracker record (`Documents/` only,
Phase 11) may ride in the NEXT story's first commit instead of a commit of
its own. Until the docs-only CI path exists (plan step 6), a documents-only
commit still costs a full CI run. Rules:

- the record still describes only its own story, and the commit message says so;
- the last story's record gets its own commit;
- a record never rides past the end of the batch, or past a stop.

`promote.py` strips `Documents/`, so this changes nothing on QA.

**Stop the batch** after bringing the current story to a safe point when:

- a CRITICAL or HIGH defect cannot be fixed in this session;
- CI stays red after one reproduce-and-fix cycle (Phase 9);
- a blocker needs the owner (money, credentials, identity, a business decision)
  and holds every remaining story. A requirement question (a missing,
  contradictory or untestable criterion, rule, threshold or number, or criteria
  not yet approved) holds only its own story: write it on the row and in the
  report, and the batch goes on (SKILL.md Rule 2);
- the guard refuses something (a refusal is a stop sign);
- usage nears 90%.

A story whose gate cannot pass is split as §11 says. The part that passes is
delivered and recorded, a story is raised for the rest, and the batch goes on.

**Checkpoint.** Keep a batch log outside git, in the scratchpad or `_audit/`.
Write one line at every phase boundary: story, phase, commit, CI run, what is
next. A batch stopped by usage or a crash then resumes from the log, checked
against git, not from memory.

**The report.** For each story:

- what was delivered against which ACs;
- the four QA rounds with the mutation score;
- SIT and every defect with its severity;
- the status set, the DEV and QA commits.

Then the batch's totals and what the owner must do. Then whether PROD is
ready, and the question.

---

## Parallel lanes - `/sdlc lanes E11-S04 E14-S11`

Two or three stories at once, each in its own git worktree, each reviewed by
a context that did not write it. A lane is a worktree plus the session that
works in it: a second Claude Code session the owner opens there, or a subagent
started for it with the story ID, this skill's path and the lane's worktree.
The **driver** is the session that started the lanes. It alone does the
serialised steps below.

### Choosing lanes

- Every story is READY per `next_story.py`, and none depends on another.
- Their files do not overlap. Read each story's tasks and name the modules
  each will touch. Two stories that edit the same module, the same shared
  document or the migration chain are not parallel: two new Alembic
  revisions on one head fork it.
- At most three. More lanes means more integration rebases and more usage, not
  more throughput.

### Setting up a lane

```bash
git fetch -q origin
git worktree add -b lane/E11-S04 "<outside-the-repo>/lane-E11-S04" origin/DEV
```

**The venv is shared, and its editable install names the MAIN checkout's
`Code/src`.** pytest's config adds no `src`, so a test run in a lane imports
the main checkout's code unless told otherwise. `story_gate.py` and
`mutate.py` put the lane's own `Code/src` on `PYTHONPATH` themselves (E23-S12).
The gate's venv step fails if `algotrader` comes from anywhere else. Run the
LANE's copy of each script with the main venv's interpreter, so the script
resolves the lane as its root:

```bash
"<repo>/Code/.venv/Scripts/python.exe" "<lane>/scripts/story_gate.py"
"<repo>/Code/.venv/Scripts/python.exe" "<lane>/scripts/mutate.py" --spec ... --diff origin/DEV ...
```

Any pytest run by hand in a lane needs `PYTHONPATH=<lane>/Code/src`, checked
first with `python -c "import algotrader; print(algotrader.__file__)"`. It
must print the lane.

Two full gates at once share one machine and one Docker. testcontainers gives
each run its own containers on free ports, so they do not collide, but each
runs at about half speed. Stagger them where you can. The mutation runner's
lock is per tree (`<lane>/.gates/mutate/`), so two lanes can mutate at once.
Each lane's runner reads only its own files.

### What a lane does on its own

Phases 1-8 in its worktree:

- business analysis, research, design and code;
- the four QA rounds, with its own gate and mutation runs;
- its commits, on its lane branch.

**It does not write the tracker or any shared document.** For the tracker it
writes a record script (to the scratchpad): the status, notes, QA rows and
security rows its story needs. Lessons for `Documents/ENGINEERING_HISTORY.md`
(and `Code/CLAUDE.md`'s index, for a rule every story needs), the design
documents or this skill go in the same handoff. The driver applies them.

**The fresh-context review.** Before a lane's work is integrated, a context
that did not write it reads the lane's diff against the story's acceptance
criteria and the invariants. That is a subagent or a separate session, given
the diff and the story row and nothing of the lane's reasoning, so it cannot
inherit the author's blind spots. The lane fixes each finding or records why
it stands.

### What is serialised, and done by the driver alone

Take one lane at a time, in the order its story became ready.

1. **Integrate into DEV.** Rebase the lane branch onto the current
   `origin/DEV`, then run `story_gate.py` on the rebased tree. The lane's
   earlier green proves a tree that no longer exists. Two greens do not make a
   green: the combination was never tested. Then fast-forward DEV to the
   lane branch and push (`git push origin DEV`).
2. **Promote.** Wait for DEV CI, then run `promote.py --from DEV --to QA` and
   wait for QA CI. One promotion at a time. `promote.py` refuses unless CI
   passed DEV's head, so the next lane waits for its own green run.
3. **SIT** against the QA tree that now contains this lane's story (Phase 10).
4. **Record.** The driver runs the lane's record script against
   `Documents/BACKLOG_Tracker.xlsx`. The workbook is one binary file git
   cannot merge, so only one writer ever touches it. The driver also applies
   the lane's shared-document edits, then commits the record (no trailer) and
   pushes.

Then the next lane, from step 1. Its rebase picks up everything the previous
lane landed.

### Cleaning up

```bash
git worktree remove "<outside-the-repo>/lane-E11-S04" && git worktree prune
git branch -d lane/E11-S04
```

Under OneDrive the worktree's metadata can be marked read-only. If removal
fails with "Permission denied", remove `<repo>\.git\worktrees\lane-E11-S04`
from PowerShell with `Remove-Item -Recurse -Force`, then `git worktree prune`.
The SIT worktree has the same note (`sit.md`, 28 Oct 2026). Lane branches are
local. Never push one, and never force-push anything.
