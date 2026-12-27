"""The story gate: every check /sdlc runs on a story before its commit is pushed.

    python scripts/story_gate.py                        # every step
    python scripts/story_gate.py --only audit,secrets   # again, just before the push
    python scripts/story_gate.py --list
    python scripts/story_gate.py --install              # reinstall even if nothing changed

Run it with the constrained venv's interpreter (``Code/.venv``); paths resolve from
this file. Every step runs even after one fails, each writes ``.gates/story/<step>.log``,
and the summary - pytest's OWN exit code and its skip count among it - is printed and
kept in ``.gates/story/summary.txt``. Exit 0 only when every step selected passed;
1 when one failed; 2 for bad arguments.

This is the story-level gate (/sdlc Phases 8 and 9). ``scripts/gates.sh`` is the
verification pipeline's milestone gatekeeper and is changed only with the owner's
approval; nothing here touches it.

## The design record

**The decision.** One script runs CI's own command lines - held verbatim below and
compared with ``.github/workflows/ci.yml`` by ``tests/security/test_story_gate.py`` -
plus the checks CI cannot make for a story: the venv against its pins, the
reinstall when the pins changed, the coverage against the last run, the doctor's
sections, gitleaks over the unpushed commits AND the uncommitted files, and the
image build when its inputs changed.

**The alternative rejected.** A gate script copied per story: twelve copies in one
scratchpad by 17 Dec 2026, each run under ``bash``, each reporting "exit" for the
command its author remembered to capture. Or extending ``gates.sh``, whose changes
need a ledger row and whose G5-G7 judge milestone evidence, not a story.

**The failure it prevents.** Each was a real incident: a run with 332 skipped read
as green (15 Oct 2026); pytest's exit read through a pipe as 0 with 14 failures
(28 Oct); a venv 17 packages adrift from ``constraints.txt`` (27 Oct); pip's
half-swapped ``~utobahn`` stash and orphaned ``.dist-info`` (29 Oct, 3 Nov, 7 Dec);
a local lint narrower than CI's that missed a migration; gitleaks run only by CI
(Run 114). Each is a step here, and a step that cannot run is a FAIL.

**What would make this wrong.** A CI job this file does not mirror (the image's
``/app`` assertions run only in CI), or a check that only a fresh venv can make -
a REMOVED dependency still passes here, so the image step names that case.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = Path(".gates") / "story"

#: CI's command lines (.github/workflows/ci.yml), verbatim and run from Code/ with
#: CI's environment. test_story_gate holds each one to the workflow.
CI_ENV = {"REQUIRE_DOCKER": "1"}
CI_INSTALL = (
    "python -m pip install --upgrade pip setuptools wheel",
    'pip install -c constraints.txt -e ".[dev]"',
    'pip install --no-deps --upgrade "autobahn==26.10.2"',
)
CI_LINT = ("ruff check .", "ruff format --check .")
CI_TYPES = ("mypy src",)
CI_SAST = ("bandit -r src/ -q --severity-level medium --confidence-level medium",)
CI_AUDIT = ("pip-audit --desc --skip-editable",)
CI_TESTS = (
    "pytest -q -n 4 --junitxml=test-results.xml --cov=src/algotrader --cov-report=term"
    " --cov-report=json:coverage.json",
)
CI_COVERAGE = ("python scripts/coverage_gate.py coverage.json",)

#: CI replaces kiteconnect's declared autobahn pin on purpose (B7); Windows has no uvloop.
AUTOBAHN = "26.10.2"
WINDOWS_ABSENT = frozenset({"uvloop"})

#: Doctor sections that must have no FAIL on a development machine. Datastores,
#: Secrets, SEBI compliance and Network depend on the deployment's secrets.
DOCTOR_REQUIRED = ("Environment", "Configuration", "Broker SDK", "Market calendar", "Strategies")

IMAGE_INPUTS = ("Code/ops/Dockerfile", "Code/constraints.txt", "Code/pyproject.toml")
GITLEAKS = "zricethezav/gitleaks:latest"
_MODULES = {
    "ruff": "ruff",
    "mypy": "mypy",
    "bandit": "bandit",
    "pytest": "pytest",
    "pip": "pip",
    "pip-audit": "pip_audit",
}
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


@dataclass(frozen=True)
class Result:
    ok: bool
    note: str


@dataclass(frozen=True)
class Counts:
    tests: int
    failures: int
    errors: int
    skipped: int


@dataclass
class Context:
    root: Path
    python: str
    base: str
    force_install: bool = False
    strict_doctor: bool = False
    coverage_reason: str = ""
    started: float = field(default_factory=time.time)
    facts: dict[str, object] = field(default_factory=dict)

    @property
    def code(self) -> Path:
        return self.root / "Code"

    @property
    def out(self) -> Path:
        return self.root / OUT

    def capture(
        self,
        step: str,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        """Run ``argv`` (no shell), append its output to the step's log, return both."""
        log = self.out / f"{step}.log"
        environment = {
            **os.environ,
            **CI_ENV,
            "PYTHONIOENCODING": "utf-8",
            # This tree's code, not the checkout the venv's editable install names:
            # from a worktree (a /sdlc lane) the gate would otherwise test another tree.
            "PYTHONPATH": str(self.code / "src"),
            **(env or {}),
        }
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"$ {shlex.join(argv)}\n")
            fh.flush()
            try:
                run = subprocess.run(  # noqa: S603 - argv lists built in this file, no shell
                    list(argv),
                    cwd=cwd or self.code,
                    env=environment,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
            except OSError as exc:
                fh.write(f"[could not start: {exc}]\n")
                return 127, ""
            fh.write(run.stdout + run.stderr + f"[exit {run.returncode}]\n")
        return run.returncode, run.stdout + run.stderr


@dataclass(frozen=True)
class Step:
    name: str
    what: str
    run: Callable[[Context], Result]


# ------------------------------------------------------------- pure checks


def argv(line: str, ctx: Context) -> list[str]:
    """A CI line as the venv runs it, with its two report files under .gates/story."""
    tokens = shlex.split(line)
    head, rest = tokens[0], tokens[1:]
    if head == "python":
        command = [ctx.python]
    elif head in _MODULES:
        command = [ctx.python, "-m", _MODULES[head]]
    else:
        raise ValueError(f"no venv form for {head!r}")
    moved = {"test-results.xml": ctx.out / "junit.xml", "coverage.json": ctx.out / "coverage.json"}
    for token in rest:
        for name, path in moved.items():
            if token == name:
                token = path.as_posix()
            elif token.endswith(("=" + name, ":" + name)):
                token = token[: -len(name)] + path.as_posix()
        command.append(token)
    return command


def junit_counts(xml: str) -> Counts:
    """The totals over every ``<testsuite>`` of pytest's JUnit report."""
    totals = dict.fromkeys(("tests", "failures", "errors", "skipped"), 0)
    suites = re.findall(r"<testsuite\b([^>]*)>", xml)
    if not suites:
        raise ValueError("no <testsuite> in the report")
    for attributes in suites:
        for key, value in re.findall(r'(\w+)="(\d+)"', attributes):
            if key in totals:
                totals[key] += int(value)
    return Counts(**totals)


def tests_verdict(code: int, counts: Counts | None) -> Result:
    """Green is N passed with 0 failed, 0 errors and 0 skipped - pytest's own exit."""
    if counts is None:
        return Result(False, f"pytest exit {code}; no JUnit report was written")
    note = (
        f"pytest exit {code}: {counts.tests} tests, {counts.failures} failed,"
        f" {counts.errors} errors, {counts.skipped} skipped"
    )
    ok = code == 0 and counts.tests > 0 and not (counts.failures or counts.errors or counts.skipped)
    if counts.skipped:
        note += " - a skip is a red gate (is Docker up?)"
    if not counts.tests:
        note += " - no test ran"
    return Result(ok, note)


def doctor_verdict(output: str, *, strict: bool = False) -> Result:
    """No FAIL in a required section, and every required section present."""
    lines = [_ANSI.sub("", line).rstrip() for line in output.splitlines()]
    section = ""
    seen: set[str] = set()
    fails: dict[str, int] = {}
    for i, line in enumerate(lines):
        if i + 1 < len(lines) and re.fullmatch(r"-{3,}", lines[i + 1].strip()) and line.strip():
            section = line.strip()
            seen.add(section)
        elif "[FAIL]" in line:
            fails[section] = fails.get(section, 0) + 1
    missing = [s for s in DOCTOR_REQUIRED if s not in seen]
    blocking = {s: n for s, n in fails.items() if strict or s in DOCTOR_REQUIRED}
    expected = {s: n for s, n in fails.items() if s not in blocking}
    parts = []
    if missing:
        parts.append(f"missing sections {missing}")
    if blocking:
        parts.append("FAIL in " + ", ".join(f"{s} x{n}" for s, n in sorted(blocking.items())))
    if expected:
        parts.append(
            "expected without deployment secrets: "
            + ", ".join(f"{s} FAIL x{n}" for s, n in sorted(expected.items()))
        )
    return Result(not missing and not blocking, "; ".join(parts) or "no FAIL in any section")


def normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def pin_problems(
    constraints: str, installed: dict[str, list[str]], *, windows: bool
) -> tuple[list[str], list[str]]:
    """What is wrong with the venv against constraints.txt, and what it holds unpinned.

    Wrong: a distribution installed twice, a pin not installed, a version other than
    the pin - except autobahn, which CI replaces with AUTOBAHN, and on Windows the
    packages that have no Windows build. A pin with an environment marker may be
    absent."""
    problems = [
        f"{n} is installed {len(v)} times ({', '.join(v)})"
        for n, v in sorted(installed.items())
        if len(v) > 1
    ]
    pinned: set[str] = set()
    for raw in constraints.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?==([^\s;]+)\s*(;.*)?", line)
        if not match:
            problems.append(f"constraints.txt line not understood: {line!r}")
            continue
        name, version, marker = normalise(match[1]), match[2], match[3]
        pinned.add(name)
        want = AUTOBAHN if name == "autobahn" else version
        have = installed.get(name)
        if not have:
            if not marker and not (windows and name in WINDOWS_ABSENT):
                problems.append(f"{name} {version} is pinned and not installed")
        elif have[0] != want:
            problems.append(f"{name} is {have[0]}, pinned {want}")
    return problems, sorted(set(installed) - pinned)


def install_needed(stamp: Path, digest: str, *, force: bool) -> bool:
    if force or not stamp.exists():
        return True
    return stamp.read_text(encoding="utf-8").strip() != digest


def install_digest(code: Path) -> str:
    h = sha256()
    for name in ("constraints.txt", "pyproject.toml"):
        h.update((code / name).read_bytes())
    return h.hexdigest()


def coverage_verdict(total: float, previous: float | None, reason: str) -> Result:
    """Coverage flat or better than the last run that passed - or a recorded reason."""
    if previous is None:
        return Result(True, f"total {total:.2f}% (no earlier run on this machine to compare)")
    if round(total, 2) >= round(previous, 2):
        return Result(True, f"total {total:.2f}% (last run {previous:.2f}%)")
    note = f"total {total:.2f}% fell from {previous:.2f}%"
    if reason:
        return Result(True, f"{note} - accepted: {reason}")
    return Result(
        False, f"{note} - coverage must not regress (--coverage-drop-reason to record why)"
    )


def fresh(path: Path, since: float) -> bool:
    """The file exists and was written by this run, not left by an earlier one."""
    return path.exists() and path.stat().st_mtime >= since


def select(steps: Sequence[Step], only: str, skip: str) -> list[Step]:
    names = {s.name for s in steps}
    wanted = [n for n in only.split(",") if n] if only else []
    dropped = [n for n in skip.split(",") if n] if skip else []
    unknown = sorted(set(wanted + dropped) - names)
    if unknown:
        raise ValueError(f"no step named {unknown}; the steps are {[s.name for s in steps]}")
    return [s for s in steps if (not wanted or s.name in wanted) and s.name not in dropped]


def run_steps(
    steps: Iterable[Step], ctx: Context, out: Callable[[str], None] = print
) -> tuple[list[tuple[Step, Result, float]], int]:
    """Every step, even after one fails; a step that raises is a FAIL, not a crash."""
    ctx.out.mkdir(parents=True, exist_ok=True)
    done: list[tuple[Step, Result, float]] = []
    for step in steps:
        (ctx.out / f"{step.name}.log").write_text("", encoding="utf-8")
        start = time.monotonic()
        try:
            result = step.run(ctx)
        except Exception as exc:  # one broken step must not hide the others
            result = Result(False, f"the step could not run: {type(exc).__name__}: {exc}")
        took = time.monotonic() - start
        done.append((step, result, took))
        out(f"{step.name:<9} {'PASS' if result.ok else 'FAIL'} {took:7.1f}s  {result.note}")
    return done, 0 if done and all(r.ok for _, r, _ in done) else 1


# --------------------------------------------------------------- git


def git(root: Path, *args: str) -> str:
    run = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", "-C", str(root), *args],  # noqa: S607 - git from PATH, as every hook here
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if run.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {run.stderr.strip()}")
    return run.stdout


def uncommitted_files(root: Path) -> list[str]:
    """Tracked files changed since HEAD and untracked files git does not ignore -
    never an ignored one, so never a .env or anything under data/."""
    names = git(root, "diff", "--name-only", "HEAD").splitlines()
    names += git(root, "ls-files", "--others", "--exclude-standard").splitlines()
    return sorted({n for n in names if n and (root / n).is_file()})


def changed_since(root: Path, base: str) -> set[str]:
    names = git(root, "diff", "--name-only", base).splitlines()
    names += git(root, "ls-files", "--others", "--exclude-standard").splitlines()
    return {n for n in names if n}


# ------------------------------------------------------------------ steps


def step_docker(ctx: Context) -> Result:
    code, text = ctx.capture("docker", ["docker", "info", "--format", "{{.ServerVersion}}"])
    if code:
        return Result(
            False, "Docker is not reachable - with REQUIRE_DOCKER=1 the container tests fail"
        )
    return Result(True, f"Docker {text.strip()}")


def _venv(ctx: Context) -> tuple[Path, Path, bool]:
    probe = (
        "import json,sys,sysconfig;print(json.dumps("
        "[sys.prefix,sysconfig.get_paths()['purelib'],sys.prefix!=sys.base_prefix]))"
    )
    code, text = ctx.capture("venv", [ctx.python, "-I", "-c", probe])
    if code:
        raise RuntimeError(f"{ctx.python} did not start")
    prefix, purelib, is_venv = json.loads(text.strip().splitlines()[-1])
    return Path(prefix), Path(purelib), bool(is_venv)


def step_install(ctx: Context) -> Result:
    prefix, _, is_venv = _venv(ctx)
    if not is_venv:
        return Result(
            False, f"{ctx.python} is not a virtual environment - refusing to install into it"
        )
    stamp, digest = prefix / ".story_gate_install", install_digest(ctx.code)
    if not install_needed(stamp, digest, force=ctx.force_install):
        return Result(
            True, "not needed: constraints.txt and pyproject.toml unchanged since the last install"
        )
    stamp.unlink(missing_ok=True)
    for line in CI_INSTALL:
        code, _ = ctx.capture("install", argv(line, ctx))
        if code:
            return Result(False, f"`{line}` exit {code} - stop and check site-packages for debris")
    stamp.write_text(digest + "\n", encoding="utf-8")
    return Result(True, "CI's three install commands ran (the pins changed, or --install)")


def step_venv(ctx: Context) -> Result:
    _, purelib, _ = _venv(ctx)
    probe = (
        "import importlib.metadata as m,json;print(json.dumps("
        "[[d.metadata['Name'] or '',d.version] for d in m.distributions()]))"
    )
    code, text = ctx.capture("venv", [ctx.python, "-I", "-c", probe])
    if code:
        return Result(False, "could not list the distributions")
    installed: dict[str, list[str]] = {}
    nameless = 0
    for name, version in json.loads(text.strip().splitlines()[-1]):
        if name:
            installed.setdefault(normalise(name), []).append(version)
        else:
            nameless += 1
    constraints = (ctx.code / "constraints.txt").read_text(encoding="utf-8")
    problems, unpinned = pin_problems(constraints, installed, windows=os.name == "nt")
    if nameless:
        problems.append(f"{nameless} distribution(s) with no name - an orphaned .dist-info")
    stash = sorted(p.name for p in purelib.glob("~*"))
    if stash:
        problems.append(f"pip's interrupted-swap debris in site-packages: {stash}")
    code, _ = ctx.capture("venv", [ctx.python, "-I", "-c", "import kiteconnect"])
    if code:
        problems.append("kiteconnect does not import")
    own = (ctx.code / "src").resolve()
    code, text = ctx.capture(
        "venv", [ctx.python, "-c", "import algotrader;print(algotrader.__file__)"]
    )
    where = Path(text.strip().splitlines()[-1]).resolve() if not code and text.strip() else None
    if where is None or not where.is_relative_to(own):
        problems.append(f"algotrader imports from {where or 'nowhere'}, not this tree's {own}")
    if problems:
        return Result(False, "; ".join(problems))
    return Result(
        True,
        f"{len(installed)} distributions, each once, every pin matched;"
        f" unpinned: {', '.join(unpinned) or 'none'}",
    )


def _ci(ctx: Context, step: str, lines: Sequence[str]) -> Result:
    failed = []
    for line in lines:
        code, _ = ctx.capture(step, argv(line, ctx))
        if code:
            failed.append(f"`{line}` exit {code}")
    return Result(
        not failed, "; ".join(failed) or " and ".join(f"`{line}`" for line in lines) + " clean"
    )


def step_audit(ctx: Context) -> Result:
    code, text = ctx.capture(
        "audit",
        [
            ctx.python,
            "-c",
            "from tests.security.test_dependency_hygiene import ACCEPTED_ADVISORIES as A;"
            "print(' '.join(A))",
        ],
    )
    if code:
        return Result(False, "could not read ACCEPTED_ADVISORIES")
    accepted = text.split()
    ignores = [part for vuln in accepted for part in ("--ignore-vuln", vuln)]
    code, _ = ctx.capture("audit", argv(CI_AUDIT[0], ctx) + ignores)
    return Result(code == 0, f"pip-audit exit {code}; {len(accepted)} accepted advisories ignored")


def step_tests(ctx: Context) -> Result:
    junit, coverage = ctx.out / "junit.xml", ctx.out / "coverage.json"
    junit.unlink(missing_ok=True)
    coverage.unlink(missing_ok=True)
    code, text = ctx.capture("tests", argv(CI_TESTS[0], ctx))
    counts = junit_counts(junit.read_text(encoding="utf-8")) if fresh(junit, ctx.started) else None
    ctx.facts["tests"] = counts
    result = tests_verdict(code, counts)
    summary = [line for line in text.splitlines() if re.search(r"\d+ (passed|failed|error)", line)]
    return Result(result.ok, result.note + (f" | {summary[-1].strip('= ')}" if summary else ""))


def step_coverage(ctx: Context) -> Result:
    report = ctx.out / "coverage.json"
    if not fresh(report, ctx.started):
        return Result(False, "no coverage report from this run - the tests step writes it")
    code, _ = ctx.capture("coverage", argv(CI_COVERAGE[0], ctx))
    total = float(json.loads(report.read_text(encoding="utf-8"))["totals"]["percent_covered"])
    last_path = ctx.out / "last.json"
    last = json.loads(last_path.read_text(encoding="utf-8")) if last_path.exists() else {}
    verdict = coverage_verdict(total, last.get("coverage"), ctx.coverage_reason)
    ok = code == 0 and verdict.ok
    if ok:
        counts = ctx.facts.get("tests")
        record = {
            "coverage": total,
            "tests": counts.tests if isinstance(counts, Counts) else None,
            "head": git(ctx.root, "rev-parse", "HEAD").strip(),
            "when": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        last_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return Result(ok, f"coverage_gate.py exit {code}; {verdict.note}")


def step_doctor(ctx: Context) -> Result:
    code, text = ctx.capture("doctor", [ctx.python, "scripts/doctor.py"], env={"NO_COLOR": "1"})
    result = doctor_verdict(text, strict=ctx.strict_doctor)
    return Result(result.ok, f"doctor exit {code}; {result.note}")


def _gitleaks(mount: Path, target: str, *args: str) -> list[str]:
    """CI's secret scanner in its container, as /sdlc Phase 7 runs it."""
    volume = f"{mount.as_posix()}:{target}"
    return ["docker", "run", "--rm", "-v", volume, GITLEAKS, *args, "--redact", "--no-banner", "-v"]


def main_checkout(root: Path) -> Path:
    """The checkout that holds the repository ``root`` belongs to. In a linked
    worktree ``.git`` is a file naming a folder outside it, which a container that
    is given only the worktree cannot open."""
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    return Path(common).parent


def step_secrets(ctx: Context) -> Result:
    notes, ok = [], True
    commits = int(git(ctx.root, "rev-list", "--count", f"{ctx.base}..HEAD").strip())
    if commits:
        # By hash: HEAD in the main checkout is another branch's.
        ends = [git(ctx.root, "rev-parse", ref).strip() for ref in (ctx.base, "HEAD")]
        scan_commits = _gitleaks(
            main_checkout(ctx.root), "/repo", "git", "/repo", f"--log-opts={'..'.join(ends)}"
        )
        code, text = ctx.capture("secrets", scan_commits)
        # gitleaks exits 0 when its own git command fails: nothing read, no leak found.
        read = "fatal:" not in text and "commits scanned" in text
        ok &= code == 0 and read
        notes.append(
            f"{commits} unpushed commit(s): gitleaks exit {code}"
            + ("" if read else ", but it could not read them")
        )
    files = uncommitted_files(ctx.root)
    if files:
        scan = ctx.out / "leakscan"
        shutil.rmtree(scan, ignore_errors=True)
        for name in files:
            (scan / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ctx.root / name, scan / name)
        code, _ = ctx.capture("secrets", _gitleaks(scan, "/scan", "dir", "/scan"))
        shutil.rmtree(scan, ignore_errors=True)
        ok &= code == 0
        notes.append(f"{len(files)} uncommitted file(s): gitleaks exit {code}")
    return Result(
        ok, "; ".join(notes) or f"nothing unpushed past {ctx.base} and nothing uncommitted"
    )


def step_image(ctx: Context) -> Result:
    touched = sorted(changed_since(ctx.root, ctx.base) & set(IMAGE_INPUTS))
    if not touched:
        return Result(True, f"not needed: no change to {', '.join(IMAGE_INPUTS)} since {ctx.base}")
    code, _ = ctx.capture(
        "image", ["docker", "build", "-f", "ops/Dockerfile", "-t", "algotrader:story-gate", "."]
    )
    note = f"docker build exit {code} ({', '.join(touched)} changed)"
    if "Code/pyproject.toml" in touched:
        note += "; if a dependency was REMOVED, run the suite in a fresh venv too (/sdlc Phase 8)"
    return Result(code == 0, note)


STEPS = (
    Step("docker", "Docker is up (the container tests need it)", step_docker),
    Step(
        "install", "CI's install, only when constraints.txt or pyproject.toml changed", step_install
    ),
    Step(
        "venv",
        "each distribution once, every pin matched, no pip debris, kiteconnect imports",
        step_venv,
    ),
    Step("lint", "ruff check . ; ruff format --check .", lambda ctx: _ci(ctx, "lint", CI_LINT)),
    Step("types", "mypy src", lambda ctx: _ci(ctx, "types", CI_TYPES)),
    Step("sast", "bandit, medium severity and confidence", lambda ctx: _ci(ctx, "sast", CI_SAST)),
    Step("audit", "pip-audit as CI runs it, ignores derived from ACCEPTED_ADVISORIES", step_audit),
    Step("tests", "the whole suite, REQUIRE_DOCKER=1: 0 failed, 0 errors, 0 skipped", step_tests),
    Step("coverage", "coverage_gate.py, and no fall from the last passing run", step_coverage),
    Step("doctor", "doctor.py: no FAIL in the sections a dev machine can pass", step_doctor),
    Step("secrets", "gitleaks over the unpushed commits and the uncommitted files", step_secrets),
    Step("image", "docker build, when the Dockerfile or the pins changed", step_image),
)


def default_python(root: Path) -> str:
    for candidate in (
        root / "Code" / ".venv" / "Scripts" / "python.exe",
        root / "Code" / ".venv" / "bin" / "python",
    ):
        if candidate.exists():
            return str(candidate)
    return sys.executable


def main(argv_: Sequence[str] | None = None, steps: Sequence[Step] = STEPS) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--only", default="", help="comma-separated steps to run")
    parser.add_argument("--skip", default="", help="comma-separated steps to leave out")
    parser.add_argument("--base", default="origin/DEV", help="what 'unpushed' is measured from")
    parser.add_argument(
        "--install", action="store_true", help="run CI's install even if nothing changed"
    )
    parser.add_argument(
        "--strict-doctor", action="store_true", help="every doctor FAIL counts (deployment)"
    )
    parser.add_argument(
        "--coverage-drop-reason", default="", help="accept a lower total, recording why"
    )
    parser.add_argument("--python", help="the venv interpreter (default: Code/.venv)")
    parser.add_argument("--list", action="store_true", help="list the steps")
    parser.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv_)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    if args.list:
        for step in steps:
            print(f"{step.name:<9} {step.what}")
        return 0
    try:
        chosen = select(steps, args.only, args.skip)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    root = args.root.resolve()
    try:
        head = git(root, "rev-parse", "--short", "HEAD").strip()
        git(root, "rev-parse", "--verify", "--quiet", f"{args.base}^{{commit}}")
    except RuntimeError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    ctx = Context(
        root=root,
        python=args.python or default_python(root),
        base=args.base,
        force_install=args.install,
        strict_doctor=args.strict_doctor,
        coverage_reason=args.coverage_drop_reason,
    )
    dirty = " + uncommitted changes" if uncommitted_files(root) else ""
    header = (
        f"story gate - HEAD {head}{dirty}, base {args.base}, {datetime.now(UTC):%Y-%m-%d %H:%M} UTC"
    )
    print(header, flush=True)
    done, code = run_steps(chosen, ctx, out=lambda line: print(line, flush=True))
    passed = sum(r.ok for _, r, _ in done)
    word = "PASS" if code == 0 else "FAIL"
    verdict = f"GATE {word} ({passed}/{len(done)} steps)   logs: {OUT.as_posix()}/"
    print(verdict)
    lines = [header] + [
        f"{s.name:<9} {'PASS' if r.ok else 'FAIL'} {t:7.1f}s  {r.note}" for s, r, t in done
    ]
    (ctx.out / "summary.txt").write_text("\n".join([*lines, verdict]) + "\n", encoding="utf-8")
    return code


if __name__ == "__main__":
    sys.exit(main())
