# Every check before a promotion: then and now (E23-S12 AC2)

The **old lifecycle** is this skill as it stood on 18 Nov 2026 (commit
`0860698`), before the delivery changes the owner approved on 17 Dec 2026.
Each check it ran before `promote.py` still runs before `promote.py`. The
table says where each check runs now and what holds it.

- **gate:** a step of `scripts/story_gate.py`. Its command lines are CI's own,
  held to `ci.yml` by `tests/security/test_story_gate.py`.
- **script:** another committed tool that refuses by itself.
- **judgement:** the session's own work against the story. No script can do it,
  and it is listed so that a step done by hand cannot drop out unnoticed.

Change this table in the same commit as any change to a phase.

## Before promotion

| Phase | Check (old lifecycle) | Where it runs now | Held by | Changed? |
|---|---|---|---|---|
| P0 | DEV, QA and HEAD revisions; working tree state | P0 commands (driver) | judgement | - |
| P0 | Is anything deployable unpromoted? | P0 `promote.py --dry-run` | script | - |
| P0 | CI state per branch, from the public Actions page | P0 | judgement | - |
| P0 | Docker is up | P0; gate `docker` | gate | now also a gate step |
| P0 | The tracker reconciled with the code; the code wins | P0 | judgement | - |
| P0 | - | P0 `next_story.py`: dependency loops, unknown stories, milestone closure; ready stories ranked by critical path | script | **added** |
| P1 | Definition of Ready R1-R5 | P1; `next_story.py` ranks only stories whose criteria are written and owner-approved (R1, 23 Dec 2026) | script + judgement | stronger |
| P1 | Dependencies are `QA-Success` or `Closed` | P1; `next_story.py` lists only READY stories | script + judgement | stronger |
| P1 | Falsifiable criteria; scope written | P1: proposed to the owner, never rewritten by the lifecycle | judgement | changed |
| P2 | Primary sources; triangulation; installed artifact; dated facts | P2 | judgement | - |
| P2 | Blockers researched, escalated only if they need the owner, recorded | P2 | judgement | - |
| P3 | Design record (decision, alternative, failure prevented, what would make it wrong) | P3 | judgement | - |
| P3 | Structure over discipline | P3 | judgement | - |
| P3 | Layering (the import graph run), purity, capability, schema fit, absence | P3 | judgement; tests in `tests/security` hold several | - |
| P4 | The six invariants | P4; `tests/security/test_safety_invariants.py` and its neighbours, in the whole suite; the pre-commit hook "safety invariants must hold" | tests + hook | - |
| P4 | `ruff check .`, `ruff format --check .`, `mypy src` over the whole tree | gate `lint`, `types` | gate | - |
| P5 | A named test per AC; probe rule; controls; property tests | P5 | judgement | - |
| P6 | At least one test with the real upstream and downstream | P6 | judgement | - |
| P7 | `bandit -r src/` at medium/medium | gate `sast` | gate | - |
| P7 | pip-audit `--skip-editable`, ignores derived from `ACCEPTED_ADVISORIES` | gate `audit` | gate | - |
| P7 | `pytest tests/security/` | gate `tests` (the whole suite, which contains it) | gate | folded into the whole-suite run |
| P7 | The audit re-run immediately before the push | P9 `story_gate.py --only audit,secrets` | gate | - |
| P7 | gitleaks over the unpushed range | gate `secrets`: the unpushed commits AND a copy of the uncommitted, non-ignored files | gate | wider |
| P7 | STRIDE-lite against the diff; suppressions only behind an executed check; `Security Findings` | P7 | judgement | - |
| P8 | `REQUIRE_DOCKER=1`, so an unreachable Docker fails rather than skips | gate: every command runs under CI's `REQUIRE_DOCKER` | gate | - |
| P8 | CI's three install commands from `constraints.txt` | gate `install` when `constraints.txt` or `pyproject.toml` changed (or `--install`); otherwise `venv` verifies every pin | gate | **changed**: reinstalled only when the pins change (approved 17 Dec 2026); each reinstall under OneDrive risked a file held mid-swap |
| P8 | Each install command's exit code; no `~*` stash in site-packages; kiteconnect imports | gate `install` stops at a failed line; gate `venv` checks the stash and the import every run | gate | now checked on every run, not only after an install |
| P8 | Each distribution once; every package on its pin (autobahn 26.10.2 and Windows' uvloop excepted) | gate `venv` | gate | - |
| P8 | - | gate `venv`: `algotrader` imports from this tree's `Code/src`, which is put on `PYTHONPATH` for every command | gate | **added** (lanes) |
| P8 | The whole suite with coverage | gate `tests` | gate | on four xdist workers, as CI (E22-S09); coverage combined across them; a serial run remains a valid control |
| P8 | "Green" is N passed, 0 failed, 0 errors, 0 skipped | gate `tests`, read from pytest's JUnit report | gate | - |
| P8 | pytest's own exit code, never a pipe's | gate `tests` | gate | - |
| P8 | Coverage does not regress | gate `coverage`: `coverage_gate.py`, and no fall below the last passing run | gate | `coverage_gate.py` now runs locally too; the old Phase 8 block left it to CI, though `Code/CLAUDE.md` listed it |
| P8 | doctor: no FAIL in Configuration, Broker SDK, Market calendar or Strategies | gate `doctor` (sections parsed; a missing section fails) | gate | - |
| P8 | A change that removes a dependency is tested in a fresh venv | P8 | judgement | - |
| P8 | Never `-p no:logging` on a whole-suite run | gate `tests` runs CI's line | gate | now structural |
| P8 | Mutation on red-tier items; byte-for-byte restore; nothing else runs meanwhile; named mutations with targeted tests; survivors verified before fixing | P8 `scripts/mutate.py`, which refuses what it cannot keep: anchor not found exactly once, failing baseline, non-compiling mutant, leftover journal, concurrent run | script + judgement (survivors) | one committed runner instead of a harness copied per story |
| P8 | A test that passes alone and fails in the suite is a finding; no test depends on a defect | P8 | judgement | - |
| P9 | Sign-off S1-S6 | P9 | judgement; S6 also held by the pre-commit hooks (gitleaks, `.env`, private keys) and the guard (staging `.env` or `data/`) | - |
| P9 | The commit message records findings and falsified beliefs | P9 | judgement | the trailer dropped (owner, 17 Dec 2026) |
| P9 | DEV CI green before promoting | `promote.py` refuses unless CI passed DEV's head | script | - |
| P9 | The image built when `ops/Dockerfile`, `constraints.txt` or `pyproject.toml` changed | gate `image` | gate | - |
| P9 | DEV -> QA only; no divergence; `Documents/`, `scripts/tracker/`, `.claude/` stripped; the pushed tree verified; never forced | `promote.py` | script | - |
| P9 | No push to PROD or QA by hand | `promote.yml`'s `exit 1`, `promote.py`, the guard and the deny rules | script + hook | the guard and deny rules **added** (E23-S13) |

## After promotion

Listed so that nothing moves without a record. None of these is a check before
a promotion.

| Phase | Old lifecycle | Now | Why |
|---|---|---|---|
| QA CI | Green on the QA commit | Unchanged | - |
| P10 | `tests/sit` run locally on a QA worktree (`tests/` for a broad change) | QA CI runs the WHOLE suite on the QA commit, SIT included, with Docker required and 0 skipped. Locally, only what CI cannot run: the story's scenarios against real sources, a real session shape and degraded dependencies. Each scenario is committed under `Code/tests/sit/` | Approved 17 Dec 2026. The local repeat ran the same tests on the same commit, for about an hour a story |
| P11 | SIT defects and `QA-Success` recorded; the tracker artifact republished | Recorded the same way; the artifact republish is deferred | The owner, 29 Oct 2026 |
| Milestone | - | The verification pipeline over the milestone's prose (`milestones.md`) | It ran once, outside the lifecycle (E07-S04); now it has a place in it |

## Batch and lanes

A batch runs these checks for every story, before each story's own promotion.
A lane runs them in its worktree. After it rebases onto DEV it runs the gate
again on the rebased tree before DEV moves (`batch-and-lanes.md`), because a
lane's earlier green proves a tree that no longer exists.
