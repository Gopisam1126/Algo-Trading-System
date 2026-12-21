"""Mutation runner: would a test notice if this code were wrong?

    python scripts/mutate.py --spec mutations.toml          # named mutations
    python scripts/mutate.py --diff origin/DEV              # mutants on the changed lines
    python scripts/mutate.py --diff origin/DEV --tests tests/unit/test_x.py --max 60
    python scripts/mutate.py --diff origin/DEV --path Code/src/algotrader/x.py
    python scripts/mutate.py --spec mutations.toml --dry-run   # list them, touch nothing
    python scripts/mutate.py --restore                      # after a run that was killed

Exit codes: 0 every mutant killed (or recorded benign) and every file byte-identical;
1 a mutant survived, errored, or a changed file has no test; 2 bad arguments
(argparse); 3 refused before anything was written (a bad spec, a failing baseline,
nothing to mutate); 4 a file could not be restored - run ``--restore``.

Run it with the constrained venv's interpreter; paths resolve from this file. Each
mutant is written into the real file, the tests named for it run (``pytest -x``
from ``Code/``), and the file is put back byte for byte with its timestamps. **Run
nothing else that reads those files until it finishes** - a test run beside it
measures a mutant, not the code (/sdlc Phase 8).

A spec is TOML. ``file`` is relative to the repository; ``tests`` are pytest node
ids relative to ``Code/``; a top-level ``tests`` is the default for every entry::

    tests = ["tests/unit/test_scoring.py"]

    [[mutation]]
    name = "the weight floor is not enforced"
    file = "Code/src/algotrader/common/config.py"
    old = '''ge=0, le=1'''
    new = '''le=1'''
    # benign = "why this survivor cannot be told apart - and the check that showed it"

## The design record

**The decision.** One runner for both kinds of mutant: named mutations from a spec
(old text -> new text, found exactly once, with the tests that should notice) and
token mutants generated on the lines a diff changed. Before any file is touched,
every mutant is applied in memory, must change the text and - for Python - still
compile, and every test set must pass on the unmutated tree. A mutant counts as
killed only on pytest exit 1 (a test failed), exit 2 (collection broke - it
compiled, so the mutant caused it) or a timeout.

**The alternative rejected.** mutmut or cosmic-ray. Both mutate whole modules (hours
over this tree), neither takes a hand-written "this is the defect I fear" mutation,
and both add a dependency to the constrained environment. Before this file each
story copied a harness of up to 340 lines into a scratchpad - 29 copies by 17 Dec
2026 - and one run printed a score over 38 of 59 intended mutations because the
script adding the other 21 could not find its anchor in a file with CRLF endings.

**The failure it prevents.** A test that passes for the wrong reason (QA-E15-27, the
promote.py CI check) survives a mutant, so survivors exit 1. A restore through
``write_text`` turns LF into CRLF on Windows, so restores are bytes, checked after
every mutant. A baseline that already fails "kills" every mutant, so it stops the
run before the first write. A mutant that does not compile is "killed" by any
import, which proves nothing, so it is refused. A run killed outright leaves a
journal, and the next run refuses until ``--restore`` puts the file back. Two
runs at once would measure each other's mutants and share one journal, so a run
holds an exclusive lock. Diff mutants judged by tests that never import their
file survive for nothing, so with ``--tests`` such a file is left alone and named.

**What would make this wrong.** Tests outside the set named for a mutant that would
have caught it (it survives only because the wrong tests ran - a survivor is
investigated, never fixed blind), or code whose defects rarely look like the token
swaps below (then named mutations carry the weight).
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import tokenize
import tomllib
import warnings
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Where a run keeps the original of the file it has mutated (git-ignored).
JOURNAL = Path(".gates") / "mutate"

#: Token swaps for generated mutants. ``not`` is removed rather than swapped.
SWAPS: dict[str, str] = {
    "==": "!=",
    "!=": "==",
    "<": "<=",
    "<=": "<",
    ">": ">=",
    ">=": ">",
    "and": "or",
    "or": "and",
    "True": "False",
    "False": "True",
    "+": "-",
    "-": "+",
    "is": "is not",
    "in": "not in",
    "break": "continue",
    "continue": "break",
}

#: The trees diff mode mutates. ``scripts/tracker`` is left out: it is stripped from
#: QA, so no test under ``Code/tests`` can name it, and it carries its own --self-test.
DIFF_SCOPE = ("Code/src/", "Code/scripts/", "scripts/")
DIFF_EXCLUDED = ("scripts/tracker/",)

_SPEC_KEYS = {"tests", "mutation"}
_ENTRY_KEYS = {"name", "file", "old", "new", "tests", "benign"}
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_INT = re.compile(r"\d[\d_]*")


class SpecError(Exception):
    """The mutants cannot be run as given; nothing was touched (exit 3)."""


class RestoreError(Exception):
    """A file is not what it was before the run (exit 4)."""


@dataclass(frozen=True)
class Mutant:
    """One defect to plant: ``old`` becomes ``new`` in ``file``.

    ``at`` is the (line, column) of a generated mutant; a named one has none and
    is found by its text, which must occur exactly once.
    """

    name: str
    file: str
    old: str
    new: str
    tests: tuple[str, ...]
    benign: str = ""
    at: tuple[int, int] | None = None

    def apply(self, text: str) -> str:
        if self.at is None:
            old, new = _anchor(self, text)
            return text.replace(old, new, 1)
        row, col = self.at
        lines = _lines(text)
        line = lines[row - 1] if 0 < row <= len(lines) else ""
        if line[col : col + len(self.old)] != self.old:
            raise SpecError(f"{self.name}: the file changed after the mutants were generated")
        tail = line[col + len(self.old) :]
        if not self.new and tail.startswith(" "):
            tail = tail[1:]
        lines[row - 1] = line[:col] + self.new + tail
        return "".join(lines)


@dataclass(frozen=True)
class Outcome:
    mutant: Mutant
    verdict: str  # KILLED, SURVIVED, BENIGN, ERROR
    detail: str
    seconds: float


Runner = Callable[[str, Path, Sequence[str], float], tuple[int | None, str]]


# ----------------------------------------------------------------- the spec


def _lines(text: str) -> list[str]:
    """Lines as tokenize numbers them - split after each newline only."""
    return re.findall(r"[^\n]*\n|[^\n]+\Z", text)


def _anchor(m: Mutant, text: str) -> tuple[str, str]:
    """The anchor as it occurs in the file: a spec written with LF matches CRLF too."""
    if text.count(m.old) == 1:
        return m.old, m.new
    if "\r\n" in text and "\r\n" not in m.old:
        old, new = m.old.replace("\n", "\r\n"), m.new.replace("\n", "\r\n")
        if text.count(old) == 1:
            return old, new
    raise SpecError(
        f"{m.name}: the text to replace occurs {text.count(m.old)} times in {m.file};"
        " it must occur exactly once"
    )


def inside(root: Path, rel: str, what: str) -> Path:
    """``rel`` resolved under ``root``; anything that could leave it is refused."""
    path = Path(rel)
    if not rel.strip() or "\x00" in rel or path.is_absolute() or path.drive:
        raise SpecError(f"{what} {rel!r} must be a path relative to the repository")
    if ".." in path.parts or ".git" in path.parts:
        raise SpecError(f"{what} {rel!r} must not use '..' or reach into .git")
    full = (root / path).resolve()
    if not full.is_relative_to(root.resolve()):
        raise SpecError(f"{what} {rel!r} resolves outside the repository")
    return full


def check_test(root: Path, node: str) -> str:
    """A pytest node id under ``Code/tests`` - never an option for pytest's command line."""
    if not node.strip() or node.lstrip().startswith("-"):
        raise SpecError(
            f"test {node!r} is not a node id: a leading '-' would reach pytest as an option"
        )
    path = node.split("::", 1)[0]
    full = inside(root / "Code", path, f"test {node!r}")
    if not full.is_relative_to((root / "Code" / "tests").resolve()):
        raise SpecError(f"test {node!r} must be under Code/tests")
    if not full.exists():
        raise SpecError(f"test {node!r}: {path} does not exist under Code/")
    return node


def _strings(value: object, what: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        raise SpecError(f"{what} must be a non-empty list of strings")
    return tuple(value)


def load_spec(root: Path, spec: Path) -> list[Mutant]:
    try:
        data = tomllib.loads(spec.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise SpecError(f"{spec}: {exc}") from exc
    unknown = set(data) - _SPEC_KEYS
    if unknown:
        raise SpecError(f"{spec}: unknown top-level keys {sorted(unknown)}")
    default = _strings(data["tests"], f"{spec}: tests") if "tests" in data else ()
    entries = data.get("mutation")
    if not isinstance(entries, list) or not entries:
        raise SpecError(f"{spec}: no [[mutation]] entries")
    mutants: list[Mutant] = []
    for i, entry in enumerate(entries, 1):
        where = f"{spec}: mutation {i}"
        if not isinstance(entry, dict):
            raise SpecError(f"{where} is not a table")
        unknown = set(entry) - _ENTRY_KEYS
        if unknown:
            raise SpecError(f"{where}: unknown keys {sorted(unknown)}")
        for key in ("name", "file", "old", "new"):
            if not isinstance(entry.get(key), str):
                raise SpecError(f"{where}: '{key}' must be text")
        if not entry["name"].strip() or not entry["old"]:
            raise SpecError(f"{where}: 'name' and 'old' must not be empty")
        benign = entry.get("benign", "")
        if not isinstance(benign, str):
            raise SpecError(f"{where}: 'benign' must be text - the reason")
        tests = _strings(entry["tests"], f"{where}: tests") if "tests" in entry else default
        if not tests:
            raise SpecError(f"{where}: no tests named, and the spec has no default")
        mutants.append(
            Mutant(
                name=entry["name"].strip(),
                file=entry["file"].replace("\\", "/"),
                old=entry["old"],
                new=entry["new"],
                tests=tests,
                benign=benign.strip(),
            )
        )
    return mutants


# ------------------------------------------------------------ the diff mode


def changed_lines(diff: str) -> dict[str, set[int]]:
    """New-side line numbers each file's hunks add, from ``git diff -U0``."""
    found: dict[str, set[int]] = {}
    current: str | None = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            target = line[4:]
            if target.startswith('"'):
                raise SpecError(f"git quoted the path {target}; rename it or pass --spec")
            current = None if target == "/dev/null" else target.removeprefix("b/")
        elif line.startswith("@@") and current is not None:
            hunk = _HUNK.match(line)
            if hunk:
                start, count = int(hunk[1]), 1 if hunk[2] is None else int(hunk[2])
                found.setdefault(current, set()).update(range(start, start + count))
    return {path: rows for path, rows in found.items() if rows}


def _compiles(text: str, name: str) -> bool:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            compile(text, name, "exec", dont_inherit=True)
        except (SyntaxError, ValueError):
            return False
    return True


def token_mutants(rel: str, text: str, rows: set[int], tests: tuple[str, ...]) -> list[Mutant]:
    """Every swap from SWAPS (and each ``not`` removed, each integer plus one) on
    ``rows`` that still compiles. Strings and comments are never touched."""
    found: list[Mutant] = []
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError) as exc:
        raise SpecError(f"{rel} does not tokenize: {exc}") from exc
    for tok in tokens:
        row, col = tok.start
        if row not in rows or tok.end[0] != row:
            continue
        if tok.type not in (tokenize.OP, tokenize.NAME, tokenize.NUMBER):
            continue
        if tok.string in SWAPS:
            new = SWAPS[tok.string]
        elif tok.string == "not":
            new = ""
        elif tok.type == tokenize.NUMBER and _INT.fullmatch(tok.string):
            new = str(int(tok.string.replace("_", "")) + 1)
        else:
            continue
        label = new or "(removed)"
        mutant = Mutant(
            name=f"{rel}:{row}:{col + 1} {tok.string} -> {label}",
            file=rel,
            old=tok.string,
            new=new,
            tests=tests,
            at=(row, col),
        )
        if _compiles(mutant.apply(text), rel):
            found.append(mutant)
    return found


def _git(root: Path, *args: str) -> str:
    run = subprocess.run(  # noqa: S603 - an argv list, no shell; args are this file's own
        ["git", "-C", str(root), *args],  # noqa: S607 - git from PATH, as every hook here
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if run.returncode != 0:
        raise SpecError(f"git {' '.join(args)}: {run.stderr.strip() or run.returncode}")
    return run.stdout


def _in_scope(rel: str) -> bool:
    return (
        rel.endswith(".py")
        and rel.startswith(DIFF_SCOPE)
        and not rel.startswith(DIFF_EXCLUDED)
        and "/tests/" not in f"/{rel}"
    )


class TestIndex:
    """Which test files name a module - by import, or by its dotted path or file
    name in a string (``monkeypatch.setattr("algotrader.x.f")``, ``REPO / "x.py"``)."""

    def __init__(self, root: Path) -> None:
        self.code = root / "Code"
        self.files: list[tuple[str, str, set[str]]] = []
        for path in sorted((self.code / "tests").rglob("*.py")):
            text = path.read_text(encoding="utf-8", errors="replace")
            try:
                tree = ast.parse(text)
            except SyntaxError:
                tree = ast.Module(body=[], type_ignores=[])
            self.files.append((path.relative_to(self.code).as_posix(), text, _imports(tree)))

    def tests_for(self, rel: str) -> tuple[str, ...]:
        if rel.startswith("Code/src/"):
            module = rel.removeprefix("Code/src/").removesuffix(".py").replace("/", ".")
            module = module.removesuffix(".__init__")
            named = re.compile(r"(?<![\w.])" + re.escape(module) + r"(?!\w)")
            return tuple(
                f
                for f, text, imports in self.files
                if any(i == module or i.startswith(module + ".") for i in imports)
                or named.search(text)
            )
        quoted = re.compile(r"[\"']" + re.escape(Path(rel).name) + r"[\"']")
        return tuple(f for f, text, _ in self.files if quoted.search(text))


def _imports(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def diff_mutants(
    root: Path, base: str, tests: tuple[str, ...] | None, paths: Sequence[str] = ()
) -> tuple[list[Mutant], list[str], list[str]]:
    """Mutants on the lines changed since ``base`` (working tree included, new
    files whole, only under ``paths`` when given); the changed files no test
    names; and, when ``tests`` are given, the changed files none of them names -
    those are left alone rather than judged by tests that cannot see them."""
    _git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    scope = [s.rstrip("/") for s in DIFF_SCOPE]
    rows = changed_lines(
        _git(root, "diff", "-U0", "--no-color", "--no-ext-diff", base, "--", *scope)
    )
    for rel in _git(root, "ls-files", "--others", "--exclude-standard", "--", *scope).splitlines():
        if rel.endswith(".py"):
            count = len(_lines((root / rel).read_bytes().decode("utf-8")))
            rows[rel] = set(range(1, count + 1))
    index = TestIndex(root)
    given = {t.split("::", 1)[0] for t in tests or ()}
    prefixes = tuple(p.replace("\\", "/") for p in paths)
    mutants: list[Mutant] = []
    untested: list[str] = []
    unnamed: list[str] = []
    for rel in sorted(r for r in rows if _in_scope(r)):
        path = root / rel
        if not path.exists() or (prefixes and not rel.startswith(prefixes)):
            continue
        derived = index.tests_for(rel)
        if tests and not given.intersection(derived):
            unnamed.append(rel)
            continue
        if not tests and not derived:
            untested.append(rel)
            continue
        named = tests or derived
        mutants.extend(token_mutants(rel, path.read_bytes().decode("utf-8"), rows[rel], named))
    return mutants, untested, unnamed


def sample(mutants: list[Mutant], limit: int) -> list[Mutant]:
    """At most ``limit``, spread evenly over the list - deterministic."""
    if limit <= 0 or len(mutants) <= limit:
        return mutants
    return [mutants[(i * len(mutants)) // limit] for i in range(limit)]


# ------------------------------------------------------------- the journal


class Journal:
    """The original of the file a run has mutated, kept until it is restored.

    The blob is written before the record, and the record removed before the
    blob, so a record always has its original beside it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.dir = root / JOURNAL
        self.record_path = self.dir / "journal.json"
        self.blob = self.dir / "original.bin"
        self.lock_path = self.dir / "run.lock"

    def lock(self) -> None:
        """One run at a time: a second run would measure the first one's mutant,
        and the two would write one journal. Taken exclusively by the OS."""
        self.refuse_if_locked()
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            handle = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            self.refuse_if_locked()
            raise
        os.write(handle, str(os.getpid()).encode())
        os.close(handle)

    def unlock(self) -> None:
        self.lock_path.unlink(missing_ok=True)

    def refuse_if_locked(self) -> None:
        if self.lock_path.exists():
            raise SpecError(
                f"another mutation run is in progress ({self.lock_path} exists) - one run at a"
                " time. If none is running, a stopped run left it: --restore clears it"
            )

    def refuse_if_pending(self) -> None:
        pending = self.pending()
        if pending:
            raise RestoreError(
                f"a previous run stopped with {pending.get('file')} mutated:"
                " run 'python scripts/mutate.py --restore' first"
            )

    def pending(self) -> dict[str, object] | None:
        if not self.record_path.exists():
            return None
        loaded = json.loads(self.record_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise RestoreError(f"{self.record_path} is not a journal record")
        return loaded

    def record(self, rel: str, original: bytes, stat: os.stat_result) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.blob.write_bytes(original)
        entry = {
            "file": rel,
            "sha256": hashlib.sha256(original).hexdigest(),
            "atime_ns": stat.st_atime_ns,
            "mtime_ns": stat.st_mtime_ns,
        }
        self.record_path.write_text(json.dumps(entry), encoding="utf-8")

    def clear(self) -> None:
        self.record_path.unlink(missing_ok=True)
        self.blob.unlink(missing_ok=True)

    def restore(self) -> str:
        """Put back the file a stopped run left mutated, and clear its lock. Only
        when no run is in progress: this is how a killed one is undone."""
        said: list[str] = []
        entry = self.pending()
        if entry is not None:
            original = self.blob.read_bytes()
            if hashlib.sha256(original).hexdigest() != entry["sha256"]:
                raise RestoreError(
                    f"{self.blob} does not match its record; restore by hand from git"
                )
            rel = str(entry["file"])
            path = inside(self.root, rel, "journal file")
            put_back(path, original, int(str(entry["atime_ns"])), int(str(entry["mtime_ns"])))
            self.clear()
            said.append(f"restored {rel} byte for byte")
        if self.lock_path.exists():
            self.unlock()
            said.append("cleared the lock a stopped run left")
        return "; ".join(said) or "nothing to restore"


def put_back(path: Path, original: bytes, atime_ns: int, mtime_ns: int) -> None:
    path.write_bytes(original)
    os.utime(path, ns=(atime_ns, mtime_ns))
    if path.read_bytes() != original:
        raise RestoreError(f"{path} is not byte-identical after the restore")


# ------------------------------------------------------------------ running


def default_python(root: Path) -> str:
    for candidate in (
        root / "Code" / ".venv" / "Scripts" / "python.exe",
        root / "Code" / ".venv" / "bin" / "python",
    ):
        if candidate.exists():
            return str(candidate)
    return sys.executable


def run_pytest(
    python: str, code: Path, tests: Sequence[str], timeout: float
) -> tuple[int | None, str]:
    """pytest's exit code (None on a timeout) and its last line."""
    env = dict(os.environ, REQUIRE_DOCKER="1", PYTHONIOENCODING="utf-8")
    # No .pyc from a mutant: a restore in the same second with the same size would
    # leave the mutant's bytecode looking current to every later run.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # This tree's code: the venv's editable install points at ONE checkout's src,
    # so from a worktree the tests would import that checkout's code and every
    # mutant written here would survive unseen (/sdlc parallel lanes).
    env["PYTHONPATH"] = str(code / "src")
    try:
        # An argv list, no shell; every node id passed check_test (no leading '-',
        # under Code/tests), so a spec cannot hand pytest an option.
        run = subprocess.run(  # noqa: S603
            [python, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", *tests],
            cwd=code,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None, f"timed out after {timeout:.0f}s"
    lines = (run.stdout + run.stderr).strip().splitlines()
    return run.returncode, lines[-1] if lines else "(no output)"


def _verdict(m: Mutant, code: int | None) -> str:
    if code in (1, 2) or code is None:
        return "KILLED"
    if code == 0:
        return "BENIGN" if m.benign else "SURVIVED"
    return "ERROR"


def prepare(root: Path, mutants: Iterable[Mutant]) -> list[Mutant]:
    """Every mutant checked in memory before anything is written."""
    checked: list[Mutant] = []
    names: set[str] = set()
    for m in mutants:
        if m.name in names:
            raise SpecError(f"two mutants are named {m.name!r}")
        names.add(m.name)
        path = inside(root, m.file, f"{m.name}: file")
        if not path.is_file():
            raise SpecError(f"{m.name}: {m.file} is not a file")
        for node in m.tests:
            check_test(root, node)
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SpecError(f"{m.name}: {m.file} is not UTF-8") from exc
        mutated = m.apply(text)
        if mutated == text:
            raise SpecError(f"{m.name}: the mutant does not change {m.file}")
        if m.file.endswith(".py") and not _compiles(mutated, m.file):
            raise SpecError(
                f"{m.name}: the mutant does not compile - any import would 'kill' it,"
                " which proves nothing"
            )
        checked.append(m)
    if not checked:
        raise SpecError("nothing to mutate")
    return checked


def run(
    root: Path,
    mutants: list[Mutant],
    python: str,
    *,
    runner: Runner = run_pytest,
    timeout_factor: float = 4.0,
    out: Callable[[str], None] = print,
) -> tuple[list[Outcome], bool]:
    """Baseline, then each mutant; returns the outcomes and whether every file
    ended byte-identical to how it started."""
    journal = Journal(root)
    journal.refuse_if_locked()  # under a held lock, a journal is a live run's mutant
    journal.refuse_if_pending()
    journal.lock()
    try:
        return _mutate_all(root, journal, mutants, python, runner, timeout_factor, out)
    finally:
        journal.unlock()


def _mutate_all(
    root: Path,
    journal: Journal,
    mutants: list[Mutant],
    python: str,
    runner: Runner,
    timeout_factor: float,
    out: Callable[[str], None],
) -> tuple[list[Outcome], bool]:
    code = root / "Code"
    limits: dict[tuple[str, ...], float] = {}
    for tests in dict.fromkeys(m.tests for m in mutants):
        start = time.monotonic()
        rc, tail = runner(python, code, tests, 3600.0)
        took = time.monotonic() - start
        if rc != 0:
            raise SpecError(
                f"baseline: the tests fail before any mutant (exit {rc}): {' '.join(tests)}"
                f" :: {tail}"
            )
        limits[tests] = max(60.0, timeout_factor * took + 30.0)
        out(f"baseline ok ({took:.1f}s): {' '.join(tests)}")
    files = sorted({m.file for m in mutants})
    before = {f: hashlib.sha256((root / f).read_bytes()).hexdigest() for f in files}
    out(f"mutating {len(files)} file(s) in place: run nothing else that reads them")
    outcomes: list[Outcome] = []
    width = len(str(len(mutants)))
    for i, m in enumerate(mutants, 1):
        path = root / m.file
        original = path.read_bytes()
        stat = path.stat()
        mutated = m.apply(original.decode("utf-8")).encode("utf-8")
        journal.record(m.file, original, stat)
        start = time.monotonic()
        try:
            path.write_bytes(mutated)
            rc, tail = runner(python, code, m.tests, limits[m.tests])
        finally:
            put_back(path, original, stat.st_atime_ns, stat.st_mtime_ns)
            journal.clear()
        took = time.monotonic() - start
        verdict = _verdict(m, rc)
        detail = tail if rc is not None else f"timeout - {tail}"
        if verdict == "ERROR":
            detail = f"pytest exit {rc}, neither a failure nor a pass: {tail}"
        outcomes.append(Outcome(m, verdict, detail, took))
        note = f" (benign: {m.benign})" if verdict == "BENIGN" else ""
        out(f"{verdict:<8} [{i:>{width}}/{len(mutants)}] {m.name}{note} ({took:.1f}s) :: {detail}")
    after = {f: hashlib.sha256((root / f).read_bytes()).hexdigest() for f in files}
    return outcomes, before == after


def summary(outcomes: list[Outcome], identical: bool) -> tuple[str, int]:
    count = {
        v: sum(o.verdict == v for o in outcomes) for v in ("KILLED", "BENIGN", "SURVIVED", "ERROR")
    }
    lines = [
        f"{count['KILLED']}/{len(outcomes)} killed, {count['BENIGN']} benign,"
        f" {count['SURVIVED']} survived, {count['ERROR']} errors; byte-identical: {identical}"
    ]
    lines += [
        f"  {o.verdict.lower()}: {o.mutant.name}"
        for o in outcomes
        if o.verdict in ("SURVIVED", "ERROR")
    ]
    if not identical:
        return "\n".join(lines), 4
    return "\n".join(lines), 1 if count["SURVIVED"] or count["ERROR"] else 0


def main(argv: Sequence[str] | None = None, *, runner: Runner = run_pytest) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--spec", type=Path, action="append", default=[], help="a TOML spec")
    parser.add_argument("--diff", metavar="BASE", help="mutate the lines changed since BASE")
    parser.add_argument("--tests", nargs="+", help="tests for the diff mutants (node ids)")
    parser.add_argument("--path", action="append", default=[], help="diff mode: only these files")
    parser.add_argument("--max", type=int, default=40, help="diff mutants to run (0 = all)")
    parser.add_argument("--only", help="run only the mutants whose name contains this")
    parser.add_argument("--python", help="the interpreter that runs pytest")
    parser.add_argument("--timeout-factor", type=float, default=4.0)
    parser.add_argument("--dry-run", action="store_true", help="list the mutants, touch nothing")
    parser.add_argument("--restore", action="store_true", help="undo a run that was killed")
    parser.add_argument("--json", type=Path, help="write the outcomes here")
    parser.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # pytest's last line can be any text
    untested: list[str] = []
    try:
        if args.restore:
            print(Journal(root).restore())
            return 0
        if not args.spec and not args.diff:
            parser.error("give --spec, --diff, or both")
        # First: over a file a killed run left mutated, or one a running run is
        # mutating now, every anchor and baseline lies. The lock before the journal:
        # while a run holds it, the journal is that run's mutant in progress, and
        # "--restore first" would put the file back under the live run.
        Journal(root).refuse_if_locked()
        Journal(root).refuse_if_pending()
        mutants: list[Mutant] = []
        for spec in args.spec:
            mutants += load_spec(root, spec)
        if args.diff:
            tests = tuple(args.tests) if args.tests else None
            generated, untested, unnamed = diff_mutants(root, args.diff, tests, args.path)
            for rel in untested:
                print(f"UNTESTED {rel}: no test under Code/tests names it - pass --tests")
            for rel in unnamed:
                print(
                    f"NOT MUTATED {rel}: none of the tests given with --tests imports or names it"
                )
            chosen = sample(generated, args.max)
            if len(chosen) < len(generated):
                print(f"sampled {len(chosen)} of {len(generated)} diff mutants (--max {args.max})")
            mutants += chosen
            if untested and not mutants:
                return 1
        if args.only:
            mutants = [m for m in mutants if args.only in m.name]
        mutants = prepare(root, mutants)
        if args.dry_run:
            for m in mutants:
                print(f"{m.name}  [{' '.join(m.tests)}]")
            print(f"{len(mutants)} mutants; nothing was touched")
            return 1 if untested else 0
        outcomes, identical = run(
            root,
            mutants,
            args.python or default_python(root),
            runner=runner,
            timeout_factor=args.timeout_factor,
        )
    except SpecError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    except RestoreError as exc:
        print(f"RESTORE FAILED: {exc}", file=sys.stderr)
        return 4
    except KeyboardInterrupt:
        print("interrupted - the file in hand was restored", file=sys.stderr)
        return 130
    text, code = summary(outcomes, identical)
    print(text)
    if untested:
        code = max(code, 1)
    if args.json:
        args.json.write_text(
            json.dumps(
                [
                    {
                        "name": o.mutant.name,
                        "file": o.mutant.file,
                        "verdict": o.verdict,
                        "detail": o.detail,
                        "seconds": round(o.seconds, 2),
                    }
                    for o in outcomes
                ],
                indent=2,
            ),
            encoding="utf-8",
        )
    return code


if __name__ == "__main__":
    sys.exit(main())
