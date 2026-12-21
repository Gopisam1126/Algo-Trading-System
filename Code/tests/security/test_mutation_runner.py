"""The mutation runner (``scripts/mutate.py``, E23-S12): it plants a defect, lets
the tests look, and puts the file back exactly - or refuses before touching it.

Before 17 Dec 2026 every story copied its own harness into a scratchpad; one run
printed a score over 38 of 59 intended mutations because the script that added
the other 21 never found its anchor in a CRLF file. The tests here hold the shared
runner to the rules those harnesses learned one at a time: restore byte for byte
(timestamps too), refuse a bad anchor or a failing baseline before the first write,
count a kill only when the tests really failed, and leave a journal a killed run
can be undone from.

Only the control (AC3) and the timeout run real pytest; the rest drive the runner
with a fake that records what the file held while the "tests" ran.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "mutate.py"
TARGET = "Code/src/pkg/limits.py"

LIMITS = (
    "def within(value: int, cap: int) -> bool:\n"
    '    """True when value may be used - "<=" both ends."""\n'
    "    return 0 <= value <= cap  # value == cap is allowed\n"
    "\n"
    "\n"
    "def label(flag: bool) -> str:\n"
    '    return "on" if flag else "off"\n'
)
TESTS = (
    "from pkg.limits import within\n"
    "\n"
    "\n"
    "def test_the_cap_is_inclusive():\n"
    "    assert within(5, 5)\n"
    "\n"
    "\n"
    "def test_above_the_cap_is_refused():\n"
    "    assert not within(6, 5)\n"
)
PLANTED = {"name": "the cap is exclusive", "file": TARGET, "old": "<= cap", "new": "< cap"}


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("mutate_tool", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


mutate = _load()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository the runner can work on: Code/src/pkg/limits.py and its tests."""
    root = tmp_path / "repo"
    (root / "Code" / "src" / "pkg").mkdir(parents=True)
    (root / "Code" / "tests").mkdir()
    (root / "Code" / "pytest.ini").write_bytes(b"[pytest]\npythonpath = src\n")
    (root / "Code" / "src" / "pkg" / "__init__.py").write_bytes(b"")
    (root / TARGET).write_bytes(LIMITS.encode())
    (root / "Code" / "tests" / "test_limits.py").write_bytes(TESTS.encode())
    return root


def _spec(root: Path, *entries: dict[str, object], tests: Sequence[str] = ()) -> Path:
    """A TOML spec. JSON's string and list syntax is valid TOML for plain text."""
    lines = [f"tests = {json.dumps(list(tests or ['tests/test_limits.py']))}"]
    for entry in entries:
        lines.append("[[mutation]]")
        lines += [f"{key} = {json.dumps(value)}" for key, value in entry.items()]
    path = root.parent / "spec.toml"
    path.write_bytes("\n".join(lines).encode())
    return path


class FakeRunner:
    """Answers with the given pytest exit codes and records the target's bytes at each call."""

    def __init__(self, root: Path, *answers: int | BaseException | None) -> None:
        self.root = root
        self.answers = list(answers)
        self.seen: list[bytes] = []
        self.pythons: list[str] = []

    def __call__(
        self, python: str, code: Path, tests: Sequence[str], timeout: float
    ) -> tuple[int | None, str]:
        self.seen.append((self.root / TARGET).read_bytes())
        self.pythons.append(python)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer, f"fake pytest exit {answer}"


def _main(root: Path, *argv: str, runner: object = None) -> int:
    extra = {"runner": runner} if runner is not None else {}
    return int(mutate.main([*argv, "--root", str(root), "--python", sys.executable], **extra))


def _state(path: Path) -> tuple[bytes, int]:
    return path.read_bytes(), path.stat().st_mtime_ns


# ------------------------------------------------------------------ AC3


def test_a_planted_mutant_is_killed_and_the_file_restored_byte_for_byte(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC3 (CONTROL), with real pytest: the mutant is killed, exit 0, and the file -
    bytes and modification time - is exactly what it was."""
    target = repo / TARGET
    before = _state(target)
    code = _main(repo, "--spec", str(_spec(repo, PLANTED)))
    out = capsys.readouterr().out
    assert code == 0, out
    assert re.search(r"KILLED   \[1/1\] the cap is exclusive \([\d.]+s\) :: 1 failed in ", out)
    assert "1/1 killed, 0 benign, 0 survived, 0 errors; byte-identical: True" in out
    assert _state(target) == before
    assert not (repo / ".gates" / "mutate" / "journal.json").exists()
    assert not (repo / ".gates" / "mutate" / "run.lock").exists()


def test_while_the_tests_run_the_mutant_is_in_the_file(repo: Path) -> None:
    runner = FakeRunner(repo, 0, 1)
    assert _main(repo, "--spec", str(_spec(repo, PLANTED)), runner=runner) == 0
    baseline, during = runner.seen
    assert baseline == LIMITS.encode()
    assert during == LIMITS.replace("<= cap", "< cap", 1).encode()


def test_a_crlf_file_is_mutated_by_an_lf_spec_and_restored_with_its_crlf(repo: Path) -> None:
    target = repo / TARGET
    target.write_bytes(LIMITS.replace("\n", "\r\n").encode())
    two_lines = dict(
        PLANTED, old='ends."""\n    return 0 <= value <= cap', new='ends."""\n    return 0'
    )
    before = _state(target)
    runner = FakeRunner(repo, 0, 1)
    assert _main(repo, "--spec", str(_spec(repo, two_lines)), runner=runner) == 0
    assert b'ends."""\r\n    return 0  # value' in runner.seen[1]
    assert _state(target) == before


# ------------------------------------------------------ what counts as killed


@pytest.mark.parametrize(
    ("answer", "benign", "verdict", "exit_code"),
    [
        (1, "", "KILLED", 0),  # a test failed
        (2, "", "KILLED", 0),  # collection broke - it compiled, so the mutant did it
        (None, "", "KILLED", 0),  # timed out
        (0, "", "SURVIVED", 1),
        (0, "Pydantic already copies the list, so the copy removed is a no-op", "BENIGN", 0),
        (5, "", "ERROR", 1),  # no tests collected: neither caught nor missed
        (3, "", "ERROR", 1),  # pytest's internal error
    ],
)
def test_the_verdict_follows_pytest_s_exit_code(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    answer: int | None,
    benign: str,
    verdict: str,
    exit_code: int,
) -> None:
    entry = dict(PLANTED, benign=benign) if benign else PLANTED
    runner = FakeRunner(repo, 0, answer)
    assert _main(repo, "--spec", str(_spec(repo, entry)), runner=runner) == exit_code
    note = f" (benign: {benign})" if benign else ""  # the reason shows only on a benign survivor
    assert f"{verdict:<8} [1/1] the cap is exclusive{note} (" in capsys.readouterr().out
    assert (repo / TARGET).read_bytes() == LIMITS.encode()


def test_the_summary_names_each_survivor_and_error_and_nothing_else(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """And each mutant's time is its own, not a clock reading (both found by mutation)."""
    floor = {
        "name": "the floor is exclusive",
        "file": TARGET,
        "old": "0 <= value",
        "new": "0 < value",
    }
    label = {"name": "the label is swapped", "file": TARGET, "old": '"on" if', "new": '"off" if'}
    benign = dict(label, name="the off label", old='else "off"', new='else "of"', benign="why")
    started = time.monotonic()
    runner = FakeRunner(repo, 0, 1, 0, 5, 0)
    spec = _spec(repo, PLANTED, floor, label, benign)
    assert _main(repo, "--spec", str(spec), runner=runner) == 1
    elapsed = time.monotonic() - started
    out = capsys.readouterr().out
    tail = out[out.index("1/4 killed") :].splitlines()
    assert tail == [
        "1/4 killed, 1 benign, 1 survived, 1 errors; byte-identical: True",
        "  survived: the floor is exclusive",
        "  error: the label is swapped",
    ]
    seconds = [float(s) for s in re.findall(r"\(([\d.]+)s\) :: ", out)]
    assert len(seconds) == 4
    assert all(0 <= s <= elapsed + 0.1 for s in seconds)


def test_help_opens_with_what_the_runner_is_for(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        mutate.main(["--help"])
    assert stopped.value.code == 0
    assert "\n\nMutation runner: would a test notice if this code were wrong?\n\n" in (
        capsys.readouterr().out
    )


def test_a_failing_baseline_stops_the_run_before_any_write(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Otherwise every mutant would be "killed" by a test that was already failing."""
    target = repo / TARGET
    before = _state(target)
    runner = FakeRunner(repo, 1)
    assert _main(repo, "--spec", str(_spec(repo, PLANTED)), runner=runner) == 3
    assert "baseline: the tests fail before any mutant (exit 1)" in capsys.readouterr().err
    assert runner.seen == [LIMITS.encode()]  # the baseline ran on the pristine file, alone
    assert _state(target) == before


def test_a_timeout_is_reported_as_one(repo: Path) -> None:
    """run_pytest's own timeout path, with real pytest and a test that sleeps."""
    (repo / "Code" / "tests" / "test_slow.py").write_bytes(
        b"import time\n\n\ndef test_sleeps():\n    time.sleep(60)\n"
    )
    code, tail = mutate.run_pytest(sys.executable, repo / "Code", ["tests/test_slow.py"], 2.0)
    assert code is None
    assert tail == "timed out after 2s"


def test_the_tests_import_this_tree_s_code_not_the_venv_s_checkout(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no ``pythonpath`` in pytest's config - the repository's own case - the
    tests still import the package under Code/src: the venv's editable install
    names ONE checkout, and from a worktree (a /sdlc lane) every mutant written
    there would otherwise survive unseen."""
    (repo / "Code" / "pytest.ini").write_bytes(b"[pytest]\n")
    monkeypatch.delenv("PYTHONPATH", raising=False)
    rc, tail = mutate.run_pytest(sys.executable, repo / "Code", ["tests/test_limits.py"], 120)
    assert (rc, tail.split(" in ")[0]) == (0, "2 passed")


def test_no_bytecode_is_written_for_the_code_under_test(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mutant's .pyc must not outlive its restore: with the same size and the
    same second's timestamp, later runs would import the mutant as current.

    The variable is cleared first: under the runner itself (mutating this file) it
    is inherited, and this test passed with the protection removed."""
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    code, _ = mutate.run_pytest(sys.executable, repo / "Code", ["tests/test_limits.py"], 120.0)
    assert code == 0
    assert (repo / "Code" / "src" / "pkg" / "limits.py").exists()
    assert not (repo / "Code" / "src" / "pkg" / "__pycache__").exists()


# ------------------------------------------------- interrupted and killed runs


def test_an_interrupt_mid_run_restores_the_file_and_clears_the_journal(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = repo / TARGET
    before = _state(target)
    runner = FakeRunner(repo, 0, KeyboardInterrupt())
    assert _main(repo, "--spec", str(_spec(repo, PLANTED)), runner=runner) == 130
    assert "interrupted - the file in hand was restored" in capsys.readouterr().err
    assert runner.seen[1] != before[0]  # it really was mutated when the interrupt came
    assert _state(target) == before
    assert not (repo / ".gates" / "mutate" / "journal.json").exists()
    assert not (repo / ".gates" / "mutate" / "run.lock").exists()


def test_a_run_killed_outright_is_refused_until_restore_puts_the_file_back(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A process killed mid-mutant runs no ``finally``: the journal is the net."""
    target = repo / TARGET
    original, mtime = _state(target)
    mutate.Journal(repo).record(TARGET, original, target.stat())
    target.write_bytes(original.replace(b"<= cap", b"< cap"))  # ...and then the process died

    runner = FakeRunner(repo)
    assert _main(repo, "--spec", str(_spec(repo, PLANTED)), runner=runner) == 4
    assert "run 'python scripts/mutate.py --restore' first" in capsys.readouterr().err
    assert runner.seen == []  # not even the baseline ran over a mutated tree

    assert _main(repo, "--restore") == 0
    assert f"restored {TARGET} byte for byte" in capsys.readouterr().out
    assert _state(target) == (original, mtime)
    assert not (repo / ".gates" / "mutate" / "journal.json").exists()


def test_a_journal_whose_original_does_not_match_its_record_is_not_restored(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = repo / TARGET
    journal = mutate.Journal(repo)
    journal.record(TARGET, target.read_bytes(), target.stat())
    journal.blob.write_bytes(b"something else")
    mutated = target.read_bytes().replace(b"<= cap", b"< cap")
    target.write_bytes(mutated)
    assert _main(repo, "--restore") == 4
    assert "does not match its record; restore by hand from git" in capsys.readouterr().err
    assert target.read_bytes() == mutated  # nothing was written over it


def test_a_journal_that_points_outside_the_repository_is_refused(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tampered journal must not turn --restore into a write anywhere."""
    outside = repo.parent / "outside.py"
    outside.write_bytes(b"keep\n")
    mutate.Journal(repo).record("../outside.py", b"planted\n", outside.stat())
    assert _main(repo, "--restore") == 3
    assert "must not use '..' or reach into .git" in capsys.readouterr().err
    assert outside.read_bytes() == b"keep\n"


def test_a_second_run_is_refused_while_one_holds_the_lock(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Found when a dry run beside a running run was told "a previous run stopped"."""
    target = repo / TARGET
    before = _state(target)
    mutate.Journal(repo).lock()
    runner = FakeRunner(repo)
    for extra in ((), ("--dry-run",)):
        assert _main(repo, "--spec", str(_spec(repo, PLANTED)), *extra, runner=runner) == 3
        assert "another mutation run is in progress" in capsys.readouterr().err
    assert runner.seen == []
    assert _state(target) == before


def test_the_lock_is_taken_exclusively(repo: Path) -> None:
    journal = mutate.Journal(repo)
    journal.lock()
    with pytest.raises(mutate.SpecError, match="another mutation run is in progress"):
        journal.lock()
    journal.unlock()
    journal.lock()  # free again once released
    assert journal.lock_path.exists()


def test_two_runs_starting_together_cannot_both_take_the_lock(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The existence check passes for both; the OS's exclusive create decides."""
    first, second = mutate.Journal(repo), mutate.Journal(repo)
    monkeypatch.setattr(second, "refuse_if_locked", lambda: None)  # both saw no lock
    first.lock()
    with pytest.raises(FileExistsError):
        second.lock()


def test_restore_clears_the_lock_a_stopped_run_left(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mutate.Journal(repo).lock()
    assert _main(repo, "--restore") == 0
    assert capsys.readouterr().out.strip() == "cleared the lock a stopped run left"
    assert not (repo / ".gates" / "mutate" / "run.lock").exists()


def test_restore_with_no_journal_says_so(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _main(repo, "--restore") == 0
    assert capsys.readouterr().out.strip() == "nothing to restore"


class SecondRun(FakeRunner):
    """While each test run is going - the baseline's, then the mutant's - a second
    mutation run starts. Its own answers would let it mutate, were it not refused."""

    def __init__(self, root: Path, spec: Path, *answers: int) -> None:
        super().__init__(root, *answers)
        self.spec = spec
        self.second: list[tuple[int, str]] = []

    def __call__(
        self, python: str, code: Path, tests: Sequence[str], timeout: float
    ) -> tuple[int | None, str]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = _main(self.root, "--spec", str(self.spec), runner=FakeRunner(self.root, 0, 0))
        self.second.append((rc, err.getvalue()))
        return super().__call__(python, code, tests, timeout)


def test_a_run_holds_the_lock_while_its_tests_run(repo: Path) -> None:
    """Found by mutation: taking no lock at all survived, because no test started a
    second run DURING one. Beside the mutant the journal is pending too, and the lock
    must be checked first - checked second, the second run was told "a previous run
    stopped ... --restore first", and that --restore would have put the file back
    under the live run (a false survivor) and released its lock."""
    spec = _spec(repo, PLANTED)
    runner = SecondRun(repo, spec, 0, 1)
    assert _main(repo, "--spec", str(spec), runner=runner) == 0
    assert [rc for rc, _ in runner.second] == [3, 3]  # beside the baseline, beside the mutant
    for _, err in runner.second:
        assert "another mutation run is in progress" in err
        assert "previous run stopped" not in err
    assert runner.seen[1] == LIMITS.replace("<= cap", "< cap", 1).encode()
    assert (repo / TARGET).read_bytes() == LIMITS.encode()


def test_run_itself_checks_the_lock_before_the_journal(repo: Path) -> None:
    """main() checks both first; run() checks again, for a run that began in between -
    and a journal under a held lock is that run's mutant, not a stopped run's."""
    journal = mutate.Journal(repo)
    journal.lock()
    target = repo / TARGET
    journal.record(TARGET, target.read_bytes(), target.stat())
    runner = FakeRunner(repo)
    with pytest.raises(mutate.SpecError, match="another mutation run is in progress"):
        mutate.run(repo, [], sys.executable, runner=runner)
    assert runner.seen == []


class LockRemover(FakeRunner):
    """Removes the run's lock while its tests run - by hand, or a --restore beside it."""

    def __call__(
        self, python: str, code: Path, tests: Sequence[str], timeout: float
    ) -> tuple[int | None, str]:
        (self.root / ".gates" / "mutate" / "run.lock").unlink(missing_ok=True)
        return super().__call__(python, code, tests, timeout)


def test_a_run_whose_lock_was_removed_still_restores_and_reports(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its score, not a traceback from releasing a lock that is already gone."""
    runner = LockRemover(repo, 0, 1)
    assert _main(repo, "--spec", str(_spec(repo, PLANTED)), runner=runner) == 0
    assert "1/1 killed, 0 benign, 0 survived, 0 errors; byte-identical: True" in (
        capsys.readouterr().out
    )
    assert (repo / TARGET).read_bytes() == LIMITS.encode()


# ------------------------------------------------- refused before any write


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"old": "nowhere"}, "occurs 0 times in Code/src/pkg/limits.py"),
        ({"old": "return", "new": "yield"}, "occurs 2 times in Code/src/pkg/limits.py"),
        ({"file": "../outside.py"}, "must not use '..' or reach into .git"),
        ({"file": ".git/config"}, "must not use '..' or reach into .git"),
        ({"tests": ["-p", "evil_plugin"]}, "a leading '-' would reach pytest as an option"),
        ({"tests": ["src/pkg/limits.py"]}, "must be under Code/tests"),
        ({"tests": ["tests/test_missing.py"]}, "tests/test_missing.py does not exist"),
        ({"new": "<= cap)"}, "the mutant does not compile"),
        ({"new": "<= cap"}, "the mutant does not change"),
        ({"weight": 3}, "spec.toml: mutation 1: unknown keys ['weight']"),
        ({"tests": []}, "mutation 1: tests must be a non-empty list of strings"),
        ({"tests": [3]}, "mutation 1: tests must be a non-empty list of strings"),
        ({"name": "  "}, "'name' and 'old' must not be empty"),
    ],
)
def test_a_mutant_that_cannot_prove_anything_is_refused_before_any_write(
    repo: Path, capsys: pytest.CaptureFixture[str], change: dict[str, object], reason: str
) -> None:
    target = repo / TARGET
    before = _state(target)
    runner = FakeRunner(repo)
    assert _main(repo, "--spec", str(_spec(repo, dict(PLANTED, **change))), runner=runner) == 3
    assert reason in capsys.readouterr().err
    assert runner.seen == []
    assert _state(target) == before


def test_an_absolute_path_is_refused(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry = dict(PLANTED, file=str(repo / TARGET))
    assert _main(repo, "--spec", str(_spec(repo, entry)), runner=FakeRunner(repo)) == 3
    assert "must be a path relative to the repository" in capsys.readouterr().err


def test_a_rooted_or_drive_relative_path_is_refused_as_not_relative(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Windows: "C:outside.py" names a drive and no root; elsewhere "/outside.py" a root.
    bad = "C:outside.py" if os.name == "nt" else "/outside.py"
    entry = dict(PLANTED, file=bad)
    assert _main(repo, "--spec", str(_spec(repo, entry)), runner=FakeRunner(repo)) == 3
    assert f"file {bad!r} must be a path relative to the repository" in capsys.readouterr().err


def test_the_default_root_is_the_repository_this_file_sits_in() -> None:
    assert mutate.ROOT == REPO


def test_the_interpreter_named_is_the_one_that_runs_the_tests(repo: Path) -> None:
    runner = FakeRunner(repo, 0, 1)
    argv = ["--spec", str(_spec(repo, PLANTED)), "--root", str(repo), "--python", "custom-py"]
    assert mutate.main(argv, runner=runner) == 0
    assert runner.pythons == ["custom-py", "custom-py"]  # the baseline and the mutant


def test_the_default_interpreter_is_the_repository_s_venv(tmp_path: Path) -> None:
    assert mutate.default_python(tmp_path) == sys.executable
    venv_python = tmp_path / "Code" / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_bytes(b"")
    assert mutate.default_python(tmp_path) == str(venv_python)


def test_two_mutants_with_one_name_are_refused(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    second = dict(PLANTED, old="0 <=", new="1 <=")
    assert _main(repo, "--spec", str(_spec(repo, PLANTED, second)), runner=FakeRunner(repo)) == 3
    assert "two mutants are named 'the cap is exclusive'" in capsys.readouterr().err


def test_only_that_matches_nothing_is_refused(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ("--spec", str(_spec(repo, PLANTED)), "--only", "no such name")
    assert _main(repo, *argv, runner=FakeRunner(repo)) == 3
    assert "nothing to mutate" in capsys.readouterr().err


# ---------------------------------------------------------------- diff mode


def _git(root: Path, *args: str) -> None:
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, *args], check=True, capture_output=True)


@pytest.fixture
def committed(repo: Path) -> Path:
    _git(repo, "init", "-q", "-b", "DEV")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def test_diff_mutants_sit_on_the_changed_line_and_never_in_its_comment(
    committed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = committed / TARGET
    target.write_bytes(LIMITS.replace("value <= cap", "value <= cap + 0").encode())
    assert _main(committed, "--diff", "HEAD", "--dry-run") == 0
    names = [line.split("  [")[0] for line in capsys.readouterr().out.splitlines() if "  [" in line]
    assert names == [
        f"{TARGET}:3:12 0 -> 1",
        f"{TARGET}:3:14 <= -> <",
        f"{TARGET}:3:23 <= -> <",
        f"{TARGET}:3:30 + -> -",
        f"{TARGET}:3:32 0 -> 1",
    ]


def test_diff_mode_finds_the_tests_that_import_the_module(
    committed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (committed / TARGET).write_bytes(LIMITS.replace("flag else", "not flag else").encode())
    assert _main(committed, "--diff", "HEAD", "--dry-run") == 0
    assert f"{TARGET}:7:20 not -> (removed)  [tests/test_limits.py]" in capsys.readouterr().out


def test_a_new_file_no_test_names_is_reported_and_fails_the_run(
    committed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (committed / "Code" / "src" / "pkg" / "orphan.py").write_bytes(b"LIMIT = 1 + 1\n")
    assert _main(committed, "--diff", "HEAD", "--dry-run") == 1
    out = capsys.readouterr().out
    assert "UNTESTED Code/src/pkg/orphan.py: no test under Code/tests names it" in out


def test_an_untested_file_beside_a_tested_change_still_fails_the_run(
    committed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (committed / TARGET).write_bytes(LIMITS.replace("flag else", "not flag else").encode())
    (committed / "Code" / "src" / "pkg" / "orphan.py").write_bytes(b"LIMIT = 1 + 1\n")
    assert _main(committed, "--diff", "HEAD", "--dry-run") == 1
    out = capsys.readouterr().out
    assert "UNTESTED Code/src/pkg/orphan.py" in out
    assert "1 mutants; nothing was touched" in out


def test_a_new_file_with_a_test_is_mutated_from_its_first_line(
    committed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (committed / "Code" / "src" / "pkg" / "extra.py").write_bytes(b"LIMIT = 1 + 1\n")
    (committed / "Code" / "tests" / "test_extra.py").write_bytes(
        b"from pkg.extra import LIMIT\n\n\ndef test_limit():\n    assert LIMIT == 2\n"
    )
    assert _main(committed, "--diff", "HEAD", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "Code/src/pkg/extra.py:1:9 1 -> 2  [tests/test_extra.py]" in out
    assert "Code/src/pkg/extra.py:1:11 + -> -  [tests/test_extra.py]" in out


def test_the_tracker_scripts_are_outside_diff_mode(
    committed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """scripts/tracker is stripped from QA, so no test can name it (it self-tests)."""
    tool = committed / "scripts" / "tracker" / "tool.py"
    tool.parent.mkdir(parents=True)
    tool.write_bytes(b"LIMIT = 1 + 1\n")
    assert _main(committed, "--diff", "HEAD", "--dry-run") == 3
    captured = capsys.readouterr()
    assert "nothing to mutate" in captured.err
    assert "UNTESTED" not in captured.out


def _two_changes(root: Path) -> None:
    """limits.py changed (tests/test_limits.py names it) and a new extra.py
    (tests/test_extra.py names it)."""
    (root / TARGET).write_bytes(LIMITS.replace("flag else", "not flag else").encode())
    (root / "Code" / "src" / "pkg" / "extra.py").write_bytes(b"LIMIT = 1 + 1\n")
    (root / "Code" / "tests" / "test_extra.py").write_bytes(
        b"from pkg.extra import LIMIT\n\n\ndef test_limit():\n    assert LIMIT == 2\n"
    )


def test_path_keeps_diff_mode_to_the_files_named(
    committed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _two_changes(committed)
    assert _main(committed, "--diff", "HEAD", "--path", "Code/src/pkg/extra.py", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "3 mutants; nothing was touched" in out
    assert "limits.py" not in out


def test_a_changed_file_the_given_tests_never_name_is_not_mutated(
    committed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Judged by tests that never import it, every mutant of it would survive for
    nothing - which is what happened when this runner first mutated itself."""
    _two_changes(committed)
    assert _main(committed, "--diff", "HEAD", "--tests", "tests/test_extra.py", "--dry-run") == 0
    out = capsys.readouterr().out
    assert f"NOT MUTATED {TARGET}: none of the tests given with --tests imports or names it" in out
    assert "Code/src/pkg/extra.py:1:9 1 -> 2  [tests/test_extra.py]" in out
    assert "3 mutants; nothing was touched" in out


def test_nothing_changed_is_refused_rather_than_scored(
    committed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(committed, "--diff", "HEAD", "--dry-run") == 3
    assert "nothing to mutate" in capsys.readouterr().err


def test_a_swap_that_does_not_compile_is_never_offered() -> None:
    source = "for x in items:\n    if x is not None and not x.done:\n        pass\n"
    found = {(m.at, m.old, m.new) for m in mutate.token_mutants("m.py", source, {1, 2}, ("t",))}
    assert found == {
        ((2, 12), "not", ""),  # is not -> is
        ((2, 21), "and", "or"),
        ((2, 25), "not", ""),
    }  # 'in' -> 'not in' in the for, and 'is' -> 'is not not', do not compile


@pytest.mark.parametrize(
    ("diff", "expected"),
    [
        ("+++ b/a.py\n@@ -1 +1 @@\n", {"a.py": {1}}),
        ("+++ b/a.py\n@@ -10,0 +11,3 @@\n", {"a.py": {11, 12, 13}}),
        ("+++ b/a.py\n@@ -3,2 +2,0 @@\n", {}),  # lines removed, none added
        ("+++ /dev/null\n@@ -1,4 +0,0 @@\n", {}),  # a deleted file
        ("+++ b/a.py\n@@ -1 +1 @@\n+++ b/b.py\n@@ -5,2 +5,2 @@\n", {"a.py": {1}, "b.py": {5, 6}}),
    ],
)
def test_changed_lines_reads_the_new_side_of_each_hunk(
    diff: str, expected: dict[str, set[int]]
) -> None:
    assert mutate.changed_lines(diff) == expected


def test_a_sample_is_spread_over_the_list_and_deterministic() -> None:
    items = list(range(10))
    assert mutate.sample(items, 4) == [0, 2, 5, 7]
    assert mutate.sample(items, 0) == items  # 0 = all
    assert mutate.sample(items, 20) == items


def test_the_test_index_matches_whole_module_names_only(tmp_path: Path) -> None:
    tests = tmp_path / "Code" / "tests"
    tests.mkdir(parents=True)
    files = {
        "test_from.py": "from pkg.limits import within\n",
        "test_import.py": "import pkg.limits as limits\n",
        "test_string.py": 'TARGET = "pkg.limits.within"\n',
        "test_longer.py": "from pkg.limitsx import within\n",
        "test_parent.py": "import pkg\n",
        "test_script.py": 'SCRIPT = REPO / "scripts" / "tool.py"\n',
        "test_other_script.py": 'SCRIPT = REPO / "scripts" / "mytool.py"\n',
    }
    for name, text in files.items():
        (tests / name).write_bytes(text.encode())
    index = mutate.TestIndex(tmp_path)
    assert index.tests_for("Code/src/pkg/limits.py") == (
        "tests/test_from.py",
        "tests/test_import.py",
        "tests/test_string.py",
    )
    assert index.tests_for("scripts/tool.py") == ("tests/test_script.py",)
