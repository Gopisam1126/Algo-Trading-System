"""The whole suite runs on parallel workers without sharing a datastore (E22-S09).

CI's Tests job took 25.5 of its 30 minutes serially (Run 270). It now runs on
four pytest-xdist workers, as the local gate does. That is safe only because of
a property nothing else states: **each worker is its own pytest session**, so
every session-scoped fixture - the Postgres and Redis containers in
``tests/conftest.py`` - is created once PER WORKER and never shared. The child
run below proves that property rather than assuming it.

What parallel runs exposed, each held here or beside the test it concerns:

- Hypothesis's per-example deadline measured the neighbours, not the code
  (317 ms then 0.04 ms for one example at twelve workers): no deadline under a
  worker, the default otherwise.
- A wall-clock budget cannot tell the COPY path from the row path on a shared
  machine: ``test_100k_bars_in_under_10_seconds`` asserts the path every run and
  the clock only outside xdist.
- Twelve workers on a 12-CPU machine were no faster than four, and the
  deployed-stack Postgres timed out starting: the count is four, not ``auto``.
"""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml
from hypothesis import settings
from hypothesis._settings import is_in_ci

REPO = Path(__file__).resolve().parents[3]
DIST_EACH = ("--dist", "each", "-p", "no:cacheprovider")

PROBE = """
import os
import pytest

@pytest.fixture(scope="session")
def datastore():
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    # One file per worker: two processes appending to one file can interleave.
    path = os.path.join(os.environ["PROBE_OUT"], worker)
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{worker} {os.getpid()}\\n")
    return object()

@pytest.mark.parametrize("n", range(4))
def test_uses_the_datastore(datastore, n):
    assert datastore is not None
"""


def _tests_job() -> dict[str, Any]:
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    return dict(workflow["jobs"]["test"])


def test_ci_runs_the_suite_on_four_workers_with_coverage() -> None:
    job = _tests_job()
    (run,) = [s["run"] for s in job["steps"] if s.get("name") == "pytest"]
    words = run.split()
    assert words[:2] == ["pytest", "-q"] and "-n" in words, run
    assert words[words.index("-n") + 1] == "4", "four workers; see the module docstring"
    assert "--cov=src/algotrader" in words and "--cov-report=json:coverage.json" in words
    assert job["timeout-minutes"] == 30


def test_each_worker_is_its_own_session_with_its_own_fixtures(tmp_path: Path) -> None:
    """Two workers, four tests each on one session-scoped fixture: the fixture is
    built once per worker, in that worker's process. A datastore built there is
    therefore never shared - the premise of running the suite in parallel."""
    (tmp_path / "test_probe.py").write_text(PROBE, encoding="utf-8")
    out = tmp_path / "sessions"
    out.mkdir()
    result = subprocess.run(  # this interpreter, a fixed command
        # --dist each: every test on every worker, so BOTH workers build the
        # fixture on every run (load scheduling may hand one worker all 4).
        [sys.executable, "-m", "pytest", "test_probe.py", "-q", "-n", "2", *DIST_EACH],
        cwd=tmp_path,
        env=dict(os.environ, PROBE_OUT=str(out)),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "8 passed" in result.stdout
    built = [
        line.split() for f in sorted(out.iterdir()) for line in f.read_text("utf-8").splitlines()
    ]
    workers = {worker for worker, _ in built}
    pids = {pid for _, pid in built}
    assert workers == {"gw0", "gw1"}, built  # control: both workers ran tests
    assert len(built) == 2 and len(pids) == 2, f"one fixture per worker process: {built}"
    assert str(os.getpid()) not in pids, "the fixture was built in a worker, not here"


def test_hypothesis_has_no_deadline_only_under_a_worker() -> None:
    """The conftest profile: a parallel run drops the per-example deadline and
    changes nothing else; a serial run keeps the profile Hypothesis chose - its
    ``default`` locally, its own ``ci`` under CI (which has no deadline either:
    CI Run 289's serial Security job failed an assertion of 200 ms here). The
    control: a serial run proves the parallel profile is not loaded everywhere."""
    current = settings.get_current_profile_name()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        assert current == "parallel" and settings.default.deadline is None
        parent = settings.get_profile("ci" if is_in_ci() else "default")
        for name in ("derandomize", "database", "max_examples", "suppress_health_check"):
            assert getattr(settings.default, name) == getattr(parent, name), name
    else:
        assert current == ("ci" if is_in_ci() else "default"), current
        if not is_in_ci():
            assert settings.default.deadline == dt.timedelta(milliseconds=200)
