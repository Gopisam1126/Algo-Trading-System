"""The story gate (``scripts/story_gate.py``, E23-S12) runs what CI runs, judges it
the way /sdlc says green is judged, and runs every step even after one fails.

Each verdict here is one a gate script got wrong before: 332 skipped read as green
(15 Oct 2026), pytest's exit read through a pipe (28 Oct), a venv adrift from its
pins (27 Oct), pip's half-swapped stash (29 Oct). The first test holds the gate's
command lines to ``.github/workflows/ci.yml`` itself, so "CI's exact commands" is
checked rather than remembered.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "story_gate.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("story_gate_tool", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


gate = _load()


def _ci_runs() -> str:
    """Every ``run:`` block of the workflow, continuation lines joined, spaces collapsed."""
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    runs = [
        step["run"]
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if "run" in step
    ]
    assert runs, "the workflow has no run steps"
    return " ".join(" ".join(runs).replace("\\\n", " ").split())


# ------------------------------------------------------ CI's exact commands


CI_LINES = [
    *gate.CI_INSTALL,
    *gate.CI_LINT,
    *gate.CI_TYPES,
    *gate.CI_SAST,
    *gate.CI_AUDIT,
    *gate.CI_TESTS,
    *gate.CI_COVERAGE,
]


@pytest.mark.parametrize("line", CI_LINES)
def test_each_command_the_gate_runs_is_ci_s_own(line: str) -> None:
    assert " ".join(line.split()) in _ci_runs(), f"ci.yml no longer runs `{line}`"


def test_the_gate_runs_under_ci_s_environment() -> None:
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    assert gate.CI_ENV == {"REQUIRE_DOCKER": workflow["env"]["REQUIRE_DOCKER"]}


def test_the_autobahn_the_gate_expects_is_the_one_ci_installs() -> None:
    assert f'"autobahn=={gate.AUTOBAHN}"' in gate.CI_INSTALL[2]


def test_a_ci_line_runs_through_the_venv_with_its_reports_under_gates(tmp_path: Path) -> None:
    ctx = gate.Context(root=tmp_path, python="PY", base="origin/DEV")
    out = (tmp_path / ".gates" / "story").as_posix()
    assert gate.argv("ruff check .", ctx) == ["PY", "-m", "ruff", "check", "."]
    assert gate.argv("pip-audit --desc --skip-editable", ctx) == [
        "PY", "-m", "pip_audit", "--desc", "--skip-editable",
    ]  # fmt: skip
    assert gate.argv(gate.CI_TESTS[0], ctx) == [
        "PY", "-m", "pytest", "-q", "-n", "4", f"--junitxml={out}/junit.xml",
        "--cov=src/algotrader", "--cov-report=term", f"--cov-report=json:{out}/coverage.json",
    ]  # fmt: skip
    assert gate.argv(gate.CI_COVERAGE[0], ctx) == [
        "PY", "scripts/coverage_gate.py", f"{out}/coverage.json",
    ]  # fmt: skip


def test_a_command_with_no_venv_form_is_refused(tmp_path: Path) -> None:
    ctx = gate.Context(root=tmp_path, python="PY", base="origin/DEV")
    with pytest.raises(ValueError, match="no venv form for 'make'"):
        gate.argv("make test", ctx)


def test_a_step_s_command_runs_under_ci_s_environment_and_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From Code/, as CI's steps run. REQUIRE_DOCKER is cleared first: under the
    mutation runner, which sets it, the child inherited it and this test passed with
    the gate's own setting removed (found by mutation)."""
    monkeypatch.delenv("REQUIRE_DOCKER", raising=False)
    (tmp_path / "Code").mkdir()
    (tmp_path / ".gates" / "story").mkdir(parents=True)
    ctx = gate.Context(root=tmp_path, python=sys.executable, base="origin/DEV")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "elsewhere"))
    probe = (
        "import os, sys; print(os.environ['REQUIRE_DOCKER']); print(os.getcwd());"
        " print(os.environ['PYTHONPATH']); sys.exit(3)"
    )
    code, text = ctx.capture("probe", [sys.executable, "-c", probe])
    docker, cwd, path = text.splitlines()
    assert (code, docker) == (3, "1")
    assert Path(cwd).resolve() == (tmp_path / "Code").resolve()
    # this tree's src, whatever the caller had: from a worktree the venv's editable
    # install would otherwise hand the tests another checkout's code
    assert path == str(tmp_path / "Code" / "src")
    log = (tmp_path / ".gates" / "story" / "probe.log").read_text(encoding="utf-8")
    assert log.startswith("$ ")
    assert log.rstrip().endswith(f"{path}\n[exit 3]")


def test_the_default_root_is_the_repository_this_file_sits_in() -> None:
    assert gate.ROOT == REPO


def test_a_program_that_cannot_start_is_exit_127_not_a_crash(tmp_path: Path) -> None:
    (tmp_path / "Code").mkdir()
    (tmp_path / ".gates" / "story").mkdir(parents=True)
    ctx = gate.Context(root=tmp_path, python=sys.executable, base="origin/DEV")
    assert ctx.capture("probe", [str(tmp_path / "no-such-program")]) == (127, "")
    assert "[could not start:" in (tmp_path / ".gates" / "story" / "probe.log").read_text("utf-8")


# ------------------------------------------------------------ green means


SUITES = (
    '<testsuites name="pytest tests"><testsuite name="pytest" errors="{e}" failures="{f}"'
    ' skipped="{s}" tests="{t}" time="1.0"><testcase/></testsuite></testsuites>'
)


def test_the_junit_totals_add_every_suite() -> None:
    xml = SUITES.format(e=1, f=2, s=3, t=40) + SUITES.format(e=0, f=1, s=0, t=2)
    assert gate.junit_counts(xml) == gate.Counts(tests=42, failures=3, errors=1, skipped=3)


def test_a_report_with_no_suite_is_refused() -> None:
    with pytest.raises(ValueError, match="no <testsuite> in the report"):
        gate.junit_counts('<testsuites name="pytest tests"></testsuites>')


@pytest.mark.parametrize(
    ("code", "counts", "ok", "says"),
    [
        (0, (6922, 0, 0, 0), True, "pytest exit 0: 6922 tests, 0 failed, 0 errors, 0 skipped"),
        (0, (6590, 0, 0, 332), False, "332 skipped - a skip is a red gate"),
        (1, (6922, 14, 0, 0), False, "pytest exit 1: 6922 tests, 14 failed"),
        (1, (6922, 0, 0, 0), False, "pytest exit 1"),  # the report and the exit disagree
        (0, (6922, 0, 2, 0), False, "2 errors"),
        (0, (0, 0, 0, 0), False, "no test ran"),
        (2, None, False, "pytest exit 2; no JUnit report was written"),
    ],
)
def test_green_is_pytest_s_own_exit_with_nothing_failed_errored_or_skipped(
    code: int, counts: tuple[int, int, int, int] | None, ok: bool, says: str
) -> None:
    result = gate.tests_verdict(code, gate.Counts(*counts) if counts else None)
    assert result.ok is ok
    assert says in result.note


DOCTOR = """\
\x1b[1mEnvironment\x1b[0m
-----------
  \x1b[32m[ OK ]\x1b[0m kiteconnect
Configuration
-------------
  [ OK ] config valid
Datastores
----------
  \x1b[31m[FAIL]\x1b[0m postgres: no password
Broker SDK
----------
  [ OK ] kiteconnect 5.2.1
Market calendar
---------------
  [ OK ] holiday list verified
Strategies
----
  [ OK ] orb_classic
"""


def test_the_doctor_s_datastores_fail_is_expected_on_a_development_machine() -> None:
    result = gate.doctor_verdict(DOCTOR)
    assert result.ok
    assert result.note == "expected without deployment secrets: Datastores FAIL x1"


def test_a_fail_in_a_section_a_dev_machine_can_pass_fails_the_gate() -> None:
    text = DOCTOR.replace("[ OK ] holiday list verified", "[FAIL] holiday list stale")
    result = gate.doctor_verdict(text)
    assert not result.ok
    assert "FAIL in Market calendar x1" in result.note


def test_a_doctor_missing_a_required_section_fails_rather_than_passing_over_nothing() -> None:
    result = gate.doctor_verdict(DOCTOR.split("Strategies")[0])
    assert not result.ok
    assert "missing sections ['Strategies']" in result.note


def test_strict_doctor_counts_every_fail() -> None:
    result = gate.doctor_verdict(DOCTOR, strict=True)
    assert not result.ok
    assert "FAIL in Datastores x1" in result.note


# ------------------------------------------------------ the venv and its pins


PINS = (
    "# comment\nalpha==1.0\nautobahn==19.11.2\nuvloop==0.22.1\n"
    "beta[extra]==2.0 # why\nmarked==3.0 ; sys_platform == 'linux'\n"
)
CLEAN = {"alpha": ["1.0"], "autobahn": [gate.AUTOBAHN], "beta": ["2.0"], "extra-tool": ["9"]}


def test_a_venv_that_matches_its_pins_has_no_problem_and_names_what_is_unpinned() -> None:
    assert gate.pin_problems(PINS, CLEAN, windows=True) == ([], ["extra-tool"])


@pytest.mark.parametrize(
    ("installed", "windows", "problem"),
    [
        ({**CLEAN, "alpha": ["1.1"]}, True, "alpha is 1.1, pinned 1.0"),
        ({**CLEAN, "autobahn": ["19.11.2"]}, True, f"autobahn is 19.11.2, pinned {gate.AUTOBAHN}"),
        ({**CLEAN, "alpha": ["1.0", "0.9"]}, True, "alpha is installed 2 times (1.0, 0.9)"),
        (
            {k: v for k, v in CLEAN.items() if k != "beta"},
            True,
            "beta 2.0 is pinned and not installed",
        ),
        (CLEAN, False, "uvloop 0.22.1 is pinned and not installed"),  # absent only on Windows
    ],
)
def test_each_way_a_venv_drifts_from_its_pins_is_named(
    installed: dict[str, list[str]], windows: bool, problem: str
) -> None:
    problems, _ = gate.pin_problems(PINS, installed, windows=windows)
    assert problems == [problem]


def test_a_constraints_line_the_gate_cannot_read_is_a_problem_not_a_skip() -> None:
    problems, _ = gate.pin_problems("alpha>=1.0\n", {"alpha": ["1.0"]}, windows=True)
    assert problems == ["constraints.txt line not understood: 'alpha>=1.0'"]


def test_the_install_runs_only_when_the_pins_changed_or_it_is_forced(tmp_path: Path) -> None:
    stamp = tmp_path / ".story_gate_install"
    assert gate.install_needed(stamp, "abc", force=False)  # never installed by the gate
    stamp.write_text("abc\n", encoding="utf-8")
    assert not gate.install_needed(stamp, "abc", force=False)
    assert gate.install_needed(stamp, "abd", force=False)  # constraints or pyproject moved
    assert gate.install_needed(stamp, "abc", force=True)


def test_the_install_digest_covers_both_pin_files(tmp_path: Path) -> None:
    (tmp_path / "constraints.txt").write_bytes(b"a==1\n")
    (tmp_path / "pyproject.toml").write_bytes(b"[project]\n")
    before = gate.install_digest(tmp_path)
    (tmp_path / "pyproject.toml").write_bytes(b"[project]\nname='x'\n")
    middle = gate.install_digest(tmp_path)
    (tmp_path / "constraints.txt").write_bytes(b"a==2\n")
    assert len({before, middle, gate.install_digest(tmp_path)}) == 3


# ----------------------------------------------------------------- coverage


@pytest.mark.parametrize(
    ("total", "previous", "reason", "ok", "says"),
    [
        (95.43, None, "", True, "no earlier run on this machine"),
        (95.43, 95.43, "", True, "total 95.43% (last run 95.43%)"),
        (95.50, 95.43, "", True, "last run 95.43%"),
        (95.42, 95.43, "", False, "fell from 95.43% - coverage must not regress"),
        (95.20, 95.43, "removed the dead CSV path", True, "accepted: removed the dead CSV path"),
    ],
)
def test_coverage_may_not_fall_without_a_recorded_reason(
    total: float, previous: float | None, reason: str, ok: bool, says: str
) -> None:
    result = gate.coverage_verdict(total, previous, reason)
    assert result.ok is ok
    assert says in result.note


def test_a_report_left_by_an_earlier_run_is_not_this_run_s(tmp_path: Path) -> None:
    report = tmp_path / "coverage.json"
    report.write_bytes(b"{}")
    old = time.time() - 3600
    os.utime(report, (old, old))
    assert not gate.fresh(report, time.time() - 60)
    assert gate.fresh(report, old - 1)
    assert not gate.fresh(tmp_path / "absent.json", 0.0)


# --------------------------------------------------- every step, every time


def _step(name: str, outcome: bool | Exception, ran: list[str]) -> object:
    def run(ctx: object) -> object:
        ran.append(name)
        if isinstance(outcome, Exception):
            raise outcome
        return gate.Result(outcome, f"{name} said {outcome}")

    return gate.Step(name, name, run)


def test_every_step_runs_after_one_fails_and_a_step_that_raises_is_a_fail(tmp_path: Path) -> None:
    ran: list[str] = []
    steps = [
        _step("first", False, ran),
        _step("second", RuntimeError("docker vanished"), ran),
        _step("third", True, ran),
    ]
    lines: list[str] = []
    ctx = gate.Context(root=tmp_path, python="PY", base="origin/DEV")
    done, code = gate.run_steps(steps, ctx, out=lines.append)
    assert ran == ["first", "second", "third"]
    assert code == 1
    assert [r.ok for _, r, _ in done] == [False, False, True]
    assert "the step could not run: RuntimeError: docker vanished" in lines[1]


def test_the_gate_passes_only_when_every_step_passed(tmp_path: Path) -> None:
    ran: list[str] = []
    ctx = gate.Context(root=tmp_path, python="PY", base="origin/DEV")
    _, code = gate.run_steps([_step("a", True, ran), _step("b", True, ran)], ctx, out=ran.append)
    assert code == 0
    _, nothing = gate.run_steps([], ctx, out=ran.append)
    assert nothing == 1  # a gate over no step passes nothing


def test_steps_are_chosen_by_name_and_an_unknown_name_is_refused() -> None:
    names = [s.name for s in gate.select(gate.STEPS, "audit,secrets", "")]
    assert names == ["audit", "secrets"]
    assert "tests" not in [s.name for s in gate.select(gate.STEPS, "", "tests,coverage")]
    with pytest.raises(ValueError, match=r"no step named \['secret'\]"):
        gate.select(gate.STEPS, "secret", "")


def test_main_refuses_an_unknown_step_before_running_anything(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert gate.main(["--only", "everything"]) == 2
    assert "no step named ['everything']" in capsys.readouterr().err


# ------------------------------------------- each step, through its commands


class Scripted(gate.Context):
    """A context whose commands are answered by ``answer(step, argv)`` and recorded,
    so each step's own judgement is what a test sees."""

    def __init__(self, root: Path, answer: Callable[[str, list[str]], tuple[int, str]]) -> None:
        # started a little early: a report written in the same clock tick still counts
        super().__init__(root=root, python="PY", base="origin/DEV", started=time.time() - 5)
        self.answer = answer
        self.calls: list[tuple[str, list[str]]] = []

    def capture(
        self,
        step: str,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        self.calls.append((step, list(argv)))
        return self.answer(step, list(argv))


def _pins(root: Path, constraints: bytes = b"alpha==1.0\n") -> Path:
    code = root / "Code"
    code.mkdir(parents=True, exist_ok=True)
    (code / "constraints.txt").write_bytes(constraints)
    (code / "pyproject.toml").write_bytes(b"[project]\nname = 'x'\n")
    return code


def test_the_install_runs_ci_s_lines_stamps_only_a_clean_install_and_then_skips(
    tmp_path: Path,
) -> None:
    code_dir, prefix = _pins(tmp_path), tmp_path / "venv"
    prefix.mkdir()
    state = {"venv": True, "install": 0}

    def answer(step: str, argv: list[str]) -> tuple[int, str]:
        if step == "venv":
            return 0, json.dumps([str(prefix), str(prefix / "site"), state["venv"]]) + "\n"
        return int(state["install"]), ""

    ctx = Scripted(tmp_path, answer)
    stamp = prefix / ".story_gate_install"
    first = gate.step_install(ctx)
    assert first.ok, first.note
    assert [a for s, a in ctx.calls if s == "install"] == [
        gate.argv(line, ctx) for line in gate.CI_INSTALL
    ]
    assert stamp.read_text(encoding="utf-8").strip() == gate.install_digest(code_dir)

    ctx.calls.clear()
    again = gate.step_install(ctx)
    assert again.ok and again.note.startswith("not needed")
    assert [s for s, _ in ctx.calls] == ["venv"]  # nothing installed

    (code_dir / "constraints.txt").write_bytes(b"alpha==2.0\n")
    state["install"] = 1
    failed = gate.step_install(ctx)
    assert not failed.ok and "exit 1 - stop and check site-packages" in failed.note
    assert not stamp.exists()  # so the next run installs again

    state["venv"] = False
    refused = gate.step_install(ctx)
    assert not refused.ok and "is not a virtual environment" in refused.note


def test_the_venv_step_fails_on_an_unreadable_listing_and_on_each_problem(tmp_path: Path) -> None:
    _pins(tmp_path)
    site = tmp_path / "site"
    site.mkdir()
    good = (0, json.dumps([["alpha", "1.0"]]) + "\n")
    own = (0, str(tmp_path / "Code" / "src" / "algotrader" / "__init__.py") + "\n")
    state: dict[str, tuple[int, str]] = {"list": good, "kite": (0, ""), "own": own}

    def answer(step: str, argv: list[str]) -> tuple[int, str]:
        if "sysconfig" in argv[-1]:
            return 0, json.dumps([str(tmp_path), str(site), True]) + "\n"
        if "distributions" in argv[-1]:
            return state["list"]
        if "algotrader" in argv[-1]:
            assert "-I" not in argv  # -I would ignore the PYTHONPATH being checked
            return state["own"]
        return state["kite"]

    ctx = Scripted(tmp_path, answer)
    control = gate.step_venv(ctx)
    assert control.ok, control.note
    state["list"] = (1, "")
    assert gate.step_venv(ctx) == gate.Result(False, "could not list the distributions")
    state["list"] = good
    state["kite"] = (1, "")
    assert gate.step_venv(ctx) == gate.Result(False, "kiteconnect does not import")
    state["kite"] = (0, "")
    other = tmp_path / "main" / "Code" / "src" / "algotrader" / "__init__.py"
    state["own"] = (0, f"{other}\n")
    assert gate.step_venv(ctx) == gate.Result(
        False,
        f"algotrader imports from {other.resolve()}, not this tree's"
        f" {(tmp_path / 'Code' / 'src').resolve()}",
    )
    state["own"] = (1, "ModuleNotFoundError")
    assert "algotrader imports from nowhere" in gate.step_venv(ctx).note
    state["own"] = own
    (site / "~lpha").mkdir()
    debris = gate.step_venv(ctx)
    assert not debris.ok and "interrupted-swap debris in site-packages: ['~lpha']" in debris.note


def test_the_audit_runs_ci_s_line_with_each_accepted_advisory_ignored(tmp_path: Path) -> None:
    state = {"read": 0, "audit": 0}

    def answer(step: str, argv: list[str]) -> tuple[int, str]:
        if "ACCEPTED_ADVISORIES" in argv[-1]:
            return state["read"], "GHSA-aaaa CVE-2026-1\n"
        return state["audit"], ""

    ctx = Scripted(tmp_path, answer)
    clean = gate.step_audit(ctx)
    assert clean == gate.Result(True, "pip-audit exit 0; 2 accepted advisories ignored")
    assert ctx.calls[-1][1] == [
        *gate.argv(gate.CI_AUDIT[0], ctx),
        "--ignore-vuln", "GHSA-aaaa", "--ignore-vuln", "CVE-2026-1",
    ]  # fmt: skip
    state["audit"] = 1
    assert not gate.step_audit(ctx).ok
    state["read"] = 1
    assert gate.step_audit(ctx) == gate.Result(False, "could not read ACCEPTED_ADVISORIES")


def test_the_tests_step_judges_pytest_s_exit_and_this_run_s_report(tmp_path: Path) -> None:
    out = tmp_path / ".gates" / "story"
    out.mkdir(parents=True)
    state: dict[str, int | str | None] = {"exit": 0, "xml": SUITES.format(e=0, f=0, s=0, t=7)}

    def answer(step: str, argv: list[str]) -> tuple[int, str]:
        if state["xml"] is not None:
            (out / "junit.xml").write_text(str(state["xml"]), encoding="utf-8")
        return int(state["exit"] or 0), "7 passed in 1.00s\n"

    ctx = Scripted(tmp_path, answer)
    green = gate.step_tests(ctx)
    assert green.ok, green.note
    assert green.note.endswith("| 7 passed in 1.00s")
    assert ctx.calls == [("tests", gate.argv(gate.CI_TESTS[0], ctx))]
    assert ctx.facts["tests"] == gate.Counts(tests=7, failures=0, errors=0, skipped=0)
    state["exit"] = 1
    assert not gate.step_tests(ctx).ok
    state.update(exit=0, xml=None)  # the report an earlier run left is removed first
    (out / "junit.xml").write_text(SUITES.format(e=0, f=0, s=0, t=7), encoding="utf-8")
    stale = gate.step_tests(ctx)
    assert not stale.ok and "no JUnit report was written" in stale.note


def test_coverage_needs_the_coverage_gate_s_pass_and_only_a_pass_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / ".gates" / "story"
    out.mkdir(parents=True)
    monkeypatch.setattr(gate, "git", lambda root, *args: "abc123\n")
    state = {"exit": 1}
    ctx = Scripted(tmp_path, lambda step, argv: (state["exit"], ""))
    (out / "coverage.json").write_text(json.dumps({"totals": {"percent_covered": 93.5}}), "utf-8")
    failed = gate.step_coverage(ctx)
    assert not failed.ok and failed.note.startswith("coverage_gate.py exit 1;")
    assert not (out / "last.json").exists()
    assert ctx.calls == [("coverage", gate.argv(gate.CI_COVERAGE[0], ctx))]
    state["exit"] = 0
    assert gate.step_coverage(ctx).ok
    assert json.loads((out / "last.json").read_text("utf-8"))["coverage"] == 93.5


def test_the_secret_scan_with_nothing_to_scan_says_so_and_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "git", lambda root, *args: "0\n")
    monkeypatch.setattr(gate, "uncommitted_files", lambda root: [])
    ctx = Scripted(tmp_path, lambda step, argv: (99, ""))
    assert gate.step_secrets(ctx) == gate.Result(
        True, "nothing unpushed past origin/DEV and nothing uncommitted"
    )
    assert ctx.calls == []


def test_the_secret_scan_reads_the_unpushed_commits_and_a_copy_of_the_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_bytes(b"x = 1\n")
    scan = tmp_path / ".gates" / "story" / "leakscan"
    said = {"rev-list": "2\n", "origin/DEV": "aaa\n", "HEAD": "bbb\n"}
    said["--git-common-dir"] = f"{(tmp_path / 'main' / '.git').as_posix()}\n"
    monkeypatch.setattr(gate, "git", lambda root, *args: said.get(args[0]) or said[args[-1]])
    monkeypatch.setattr(gate, "uncommitted_files", lambda root: ["pkg/a.py"])
    copied: list[list[str]] = []
    state: dict[str, Any] = {"commits": 1, "text": "INF 2 commits scanned."}

    def answer(step: str, argv: list[str]) -> tuple[int, str]:
        if "dir" in argv:
            copied.append(sorted(p.relative_to(scan).as_posix() for p in scan.rglob("*.py")))
            return 0, ""
        return state["commits"], state["text"]

    ctx = Scripted(tmp_path, answer)
    found = gate.step_secrets(ctx)
    assert found == gate.Result(
        False, "2 unpushed commit(s): gitleaks exit 1; 1 uncommitted file(s): gitleaks exit 0"
    )
    assert ctx.calls[0][1] == gate._gitleaks(
        tmp_path / "main", "/repo", "git", "/repo", "--log-opts=aaa..bbb"
    )
    assert copied == [["pkg/a.py"]]
    assert not scan.exists()  # the copy is removed
    state["commits"] = 0
    assert gate.step_secrets(ctx).ok
    # What it printed for a lane on 27 Dec 2026, with exit 0; and no word at all.
    for blind in ("ERR [git] fatal: not a git repository: /repo/C:/x\nINF 0 commits scanned.", ""):
        state["text"] = blind
        unread = gate.step_secrets(ctx)
        assert not unread.ok
        assert "2 unpushed commit(s): gitleaks exit 0, but it could not read them" in unread.note


def test_a_linked_worktrees_commits_are_scanned_where_the_repository_is(tmp_path: Path) -> None:
    """A lane is one. Mounted alone, git in the container could not open it."""
    main, lane = tmp_path / "main", tmp_path / "lane"
    main.mkdir()
    git = ["git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q", "-b", "DEV"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    subprocess.run([*git, "worktree", "add", "-q", str(lane)], check=True, capture_output=True)
    assert (lane / ".git").is_file(), "control: the worktree holds no repository"
    assert gate.main_checkout(lane).resolve() == main.resolve()
    assert gate.main_checkout(main).resolve() == main.resolve()


# ------------------------------------------------ what the secret scan reads


def test_the_secret_scan_reads_changed_and_new_files_and_never_an_ignored_one(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    (root / ".gitignore").write_bytes(b".env\ndata/\n")
    (root / "kept.py").write_bytes(b"x = 1\n")
    (root / "gone.py").write_bytes(b"y = 1\n")
    subprocess.run([*git, "init", "-q", "-b", "DEV"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
    (root / "kept.py").write_bytes(b"x = 2\n")
    (root / "gone.py").unlink()
    (root / "new.py").write_bytes(b"z = 1\n")
    (root / ".env").write_bytes(b"KITE_API_SECRET=planted\n")
    (root / "data").mkdir()
    (root / "data" / "account.json").write_bytes(b"{}")
    assert gate.uncommitted_files(root) == ["kept.py", "new.py"]
