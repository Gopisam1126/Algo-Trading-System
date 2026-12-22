# The PROD rule, Phase 9 (sign-off and promotion) and Phase 12 (PROD) in full

Moved from SKILL.md on 21 Dec 2026 (E23-S12). One sentence changed: Phase 9
said to poll the Actions API, which Phase 0 says not to do.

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

---

## Phase 9 — QA sign-off and promotion

### Sign-off checklist

| | Check |
|---|---|
| S1 | All four QA rounds passed |
| S2 | Findings recorded in `QA Results` and `Security Findings` |
| S3 | Story status updated (see the status lifecycle in Phase 1); any new stories created for discovered work |
| S4 | Documents updated **in the same commit** as the behaviour they describe; the story's lessons in `Documents/ENGINEERING_HISTORY.md`, not `Code/CLAUDE.md` (capped at 300 lines, E23-S12) |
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

**Wait for CI to go green on DEV before promoting.** Watch the run on the
public Actions page (Phase 0, `orient-and-ready.md`), not the API; do not
assume. (`promote.py` now refuses unless CI passed DEV's head, so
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
