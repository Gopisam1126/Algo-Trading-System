# Phases 5-8 in full: the four QA rounds

Moved from SKILL.md on 21 Dec 2026 (E23-S12). Phase 8 gained two paragraphs:
the gate tests its own tree's code, and what the mutation runner refuses.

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

**It tests its own tree's code, wherever the tree is.** Every command it
runs has that tree's `Code/src` first on `PYTHONPATH`, and its venv step
fails if `algotrader` imports from anywhere else. The venv's editable install
names ONE checkout's `src`, and `pytest`'s config adds none, so from a
worktree - a lane (`batch-and-lanes.md`) - a gate without this would test
the main checkout's code and pass. `scripts/mutate.py` sets the same path
for the same reason: otherwise every mutant written in a worktree survives.
Any `pytest` run by hand in a worktree needs `PYTHONPATH=<tree>/Code/src`,
checked with `python -c "import algotrader; print(algotrader.__file__)"` (E23-S12).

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
REQUIRE_DOCKER=1 pytest tests/ -q -n 4 --cov=src/algotrader --cov-report=term   # four workers, as CI
python scripts/doctor.py                                  # = make doctor; see below
```

**The suite runs on four pytest-xdist workers (E22-S09)**, locally and in CI,
each its own session with its own containers. Four, not `auto`: twelve workers
on the 12-CPU development machine were no faster and timed out starting
databases. A test that passes serially and fails in parallel is a finding, the
same as one that passes alone and fails in the suite - parallel runs exposed a
Hypothesis deadline and a wall-clock budget that measured the neighbours
(`tests/security/test_parallel_run.py`). A serial run (`pytest tests/ -q`)
remains a valid control.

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

It also keeps to one run at a time: a run holds `.gates/mutate/run.lock`, a
second run (a dry run included) is refused while it does, and `--restore`
is for a run that was KILLED - never beside a live one, where it would put
the original back under the mutant being measured. With `--tests`, a changed
file none of those tests imports or names is left alone and listed (`NOT
MUTATED`); `--path` keeps diff mode to the files given. A diff mutant cannot
be marked benign: when sampling draws an equivalent swap the run exits 1, and
its survivors are read by hand against the named mutations' benign reasons.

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
