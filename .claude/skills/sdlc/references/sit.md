# Phases 10-11 in full: SIT and recording it

Moved from SKILL.md on 21 Dec 2026 (E23-S12), unchanged except that the bug
bar now lives in SKILL.md, where every phase can see it.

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
| Severity | See the bug bar in `SKILL.md` |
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

