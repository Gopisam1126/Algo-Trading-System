"""Gatekeeper helpers for scripts/gates.sh. Deterministic only: no model calls, no judgment.

Installed in this repository on 7 Dec 2026 from the dry run of 19 Nov 2026
(_audit/verification_dryrun_2026-11-19, fixup version after G-0001). The
adaptations for this stack are ledger rows G-0002..G-0004 (verification/ledger.jsonl):
the Python project is Code/ (CODE below), G1 reads its runtime and [dev]
dependencies with markers evaluated, and G6 checks the ledger's artifacts only.

Subcommands:
  g1       registry confirms and imports every declared dependency (run inside the gate venv)
  g4       every skipped test has a ledger entry
  g5       re-run every exec evidence command; the recorded excerpt must appear in the output
  g6       markdown links and backticked paths resolve
  g7       ledger schema and status rules; file/web evidence must reproduce; downgrades applied
  verdict  milestone verdict from gate results + ledger; writes verification/gates_report.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

CATEGORIES = {
    "dependency",
    "api_signature",
    "cli_flag",
    "config_key",
    "path",
    "url",
    "number",
    "date",
    "behavior",
    "reference",
}
STATUSES = {"VERIFIED", "CONTRADICTED", "UNVERIFIABLE", "UNVERIFIED", "REMOVED"}
EVIDENCE_TYPES = {"exec", "file", "official_doc", "primary_web", "none"}
ROOT_CAUSES = {
    "stale_memory",
    "wrong_version",
    "nonexistent_api",
    "misremembered_signature",
    "invented_reference",
    "logic_error",
    "unverifiable_source",
    "extraction_miss",
}
STRICT_CATEGORIES = {"dependency", "api_signature", "cli_flag", "config_key", "path", "behavior"}
WEB_OK_CATEGORIES = {"reference", "url", "date"}
TIER_BY_TYPE = {"exec": {1}, "file": {2}, "official_doc": {2}, "primary_web": {3, 4}, "none": {5}}
REQUIRED_KEYS = {
    "id",
    "claim",
    "category",
    "artifact",
    "line",
    "status",
    "evidence",
    "verifier_run",
    "reviewer_model",
    "root_cause",
    "countermeasure",
}
# Documented extensions (see verification/README.md): quote, supersedes, history.
OPTIONAL_KEYS = {"quote", "supersedes", "history"}
# The one non-claim row kind (G-0001, 19 Nov 2026): a human-approved change to gate code.
GATE_CHANGE_KEYS = {"id", "kind", "at", "gate", "approver", "reason", "files"}
EVIDENCE_KEYS = {"type", "ref", "excerpt", "retrieved_at", "tier"}
EXEC_PROGRAMS = {"python", "python3", "py", "pytest", "ruff", "mypy", "pip", "curl"}
#: The Python project inside the repository root.
CODE = "Code"
GATE_IDS = {f"G{i}" for i in range(1, 8)}
USER_AGENT = "verification-gatekeeper/1.0"


# ----------------------------------------------------------------------------- helpers
def now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def norm(text: str) -> str:
    """Normalise for excerpt matching: entities, NFKC, case, quotes and all whitespace removed."""
    text = unicodedata.normalize("NFKC", html.unescape(text)).lower()
    return re.sub(r"[\s`*\"'“”‘’¶]", "", text)


def html_text(body: str) -> str:
    body = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", body)
    return re.sub(r"<[^>]+>", " ", body)


def load_allowlist(root: Path) -> list[str]:
    lines = (root / "verification" / "allowlist.txt").read_text(encoding="utf-8").splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]


def url_allowed(url: str, allow: list[str]) -> bool:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return False
    host_path = parts.hostname.lower() + (parts.path or "/")
    for entry in allow:
        if "/" in entry:
            if host_path.startswith(entry.lower()):
                return True
        elif parts.hostname.lower() == entry.lower():
            return True
    return False


def fetch(url: str) -> tuple[int, str, str]:
    """Return (status, final_url, body). Raises OSError on network failure."""
    req = urllib.request.Request(url.split("#")[0], headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.geturl(), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        return err.code, url, ""


def read_ledger(root: Path) -> list[dict[str, Any]]:
    path = root / "verification" / "ledger.jsonl"
    if not path.exists():
        return []
    rows = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as err:
                raise SystemExit(f"ledger line {n}: invalid JSON: {err}") from err
    return rows


def write_ledger(root: Path, rows: list[dict[str, Any]]) -> None:
    path = root / "verification" / "ledger.jsonl"
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    path.write_text(text, encoding="utf-8", newline="\n")


def record(row: dict[str, Any], status: str, by: str, note: str) -> None:
    row.setdefault("history", []).append({"at": now(), "by": by, "status": status, "note": note})
    row["status"] = status


def resolve_program(argv0: str, sut: Path) -> str | None:
    base = Path(argv0).name.lower().removesuffix(".exe")
    if base not in EXEC_PROGRAMS:
        return None
    scripts = sut / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    if "/" in argv0 or "\\" in argv0:
        cand = Path(argv0)
        cand = cand if cand.is_absolute() else sut / cand
        for c in (cand, cand.with_name(cand.name + ".exe")):
            if c.exists():
                return str(c)
        return None
    if base in {"python", "python3", "pytest", "ruff", "mypy", "pip"}:
        name = "python" if base in {"python", "python3"} else base
        for c in (scripts / f"{name}.exe", scripts / name):
            if c.exists():
                return str(c)
    import shutil

    return shutil.which(argv0)


def is_claim(row: dict[str, Any]) -> bool:
    """Claim rows carry no "kind"; gate_change rows do (checked by gate_change_errors)."""
    return "kind" not in row


def quote_gone(root: Path, row: dict[str, Any]) -> bool:
    """The claim's quote has left its artifact: the same test G7 applies before setting REMOVED."""
    if "quote" not in row:
        return False
    try:
        text = (root / str(row.get("artifact", ""))).read_text(encoding="utf-8")
    except OSError:
        return False  # unreadable artifact: evidence is re-run as before; G7 reports the schema
    return norm(str(row["quote"])) not in norm(text)


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ----------------------------------------------------------------------------- G1
def g1(root: Path) -> int:
    import importlib
    import importlib.metadata as md

    from packaging.requirements import Requirement

    pyproject = tomllib.loads((root / CODE / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    # What CI installs: the runtime dependencies and the [dev] extra. Other
    # extras (research, ai, ...) are not installed by `pip install -e ".[dev]"`.
    runtime = list(project.get("dependencies", []))
    optional = list(project.get("optional-dependencies", {}).get("dev", []))
    build = list(pyproject.get("build-system", {}).get("requires", []))
    failures: list[str] = []
    applicable = []
    for req in runtime + optional:
        parsed = Requirement(req)
        if parsed.marker is not None and not parsed.marker.evaluate({"extra": "dev"}):
            print(f"skip {req}: marker does not apply on this platform")
            continue
        if parsed.name.replace("_", "-").lower() == project["name"]:
            continue  # the project's own extras, e.g. algotrader[x]
        applicable.append(req)
    dist_to_modules: dict[str, list[str]] = {}
    for module, dists in md.packages_distributions().items():
        for dist in dists:
            dist_to_modules.setdefault(re.sub(r"[-_.]+", "-", dist).lower(), []).append(module)
    for req in applicable + build:
        name = re.match(r"[A-Za-z0-9._-]+", req)
        if not name:
            failures.append(f"unparseable requirement {req!r}")
            continue
        dist = re.sub(r"[-_.]+", "-", name.group(0)).lower()
        try:
            status, _, body = fetch(f"https://pypi.org/pypi/{dist}/json")
        except OSError as err:
            failures.append(f"{dist}: registry unreachable ({err}); gate cannot run")
            continue
        if status != 200:
            failures.append(f"{dist}: PyPI returned {status}")
            continue
        releases = json.loads(body).get("releases", {})
        if req in build:
            print(f"ok   {dist}: on PyPI (build requirement, {len(releases)} releases)")
            continue
        try:
            installed = md.version(dist)
        except md.PackageNotFoundError:
            failures.append(f"{dist}: declared but not installed")
            continue
        if installed not in releases:
            failures.append(f"{dist}: installed {installed} is not a PyPI release")
            continue
        modules = sorted(m for m in dist_to_modules.get(dist, []) if not m.startswith("_"))
        if not modules:
            failures.append(f"{dist}: no importable top-level module found")
            continue
        try:
            for module in modules:
                if module.isidentifier():
                    importlib.import_module(module)
        except Exception as err:  # noqa: BLE001 - any import failure fails the gate
            failures.append(f"{dist}: import failed: {err!r}")
            continue
        print(f"ok   {dist}=={installed}: on PyPI, imports {modules}")
    importlib.import_module(project["name"].replace("-", "_"))
    print(f"ok   {project['name']} imports")
    for f in failures:
        print(f"FAIL {f}")
    return 1 if failures else 0


# ----------------------------------------------------------------------------- G4
def g4(root: Path, junit: Path) -> int:
    if not junit.exists():
        print("FAIL no junit report: pytest did not run")
        return 1
    claims_text = " ".join(r.get("claim", "") for r in read_ledger(root))
    tree = ET.parse(junit)
    unexplained = []
    total = skipped = 0
    for case in tree.iter("testcase"):
        total += 1
        if case.find("skipped") is not None:
            skipped += 1
            nodeid = f"{case.get('classname', '')}::{case.get('name', '')}"
            if case.get("name", "") not in claims_text:
                unexplained.append(nodeid)
    print(f"tests={total} skipped={skipped}")
    for n in unexplained:
        print(f"FAIL skipped without a ledger entry: {n}")
    if total == 0:
        print("FAIL no tests collected")
        return 1
    return 1 if unexplained else 0


# ----------------------------------------------------------------------------- G5
def g5(root: Path, sut: Path) -> int:
    allow = load_allowlist(root)
    results: dict[str, Any] = {"ran": 0, "failed": {}, "skipped_quote_gone": [], "ran_at": now()}
    for row in read_ledger(root):
        ev = row.get("evidence") or {}
        if row.get("status") not in {"VERIFIED", "CONTRADICTED"} or ev.get("type") != "exec":
            continue
        cid = row.get("id", "?")
        if quote_gone(root, row):  # gate change G-0001: G7 sets REMOVED in this same run
            results["skipped_quote_gone"].append(cid)
            print(f"skip {cid}: quote no longer in {row.get('artifact')}; G7 sets REMOVED")
            continue
        try:
            argv = shlex.split(ev.get("ref", ""), posix=True)
        except ValueError as err:
            results["failed"][cid] = f"ref is not a single parseable command: {err}"
            continue
        if not argv:
            results["failed"][cid] = "empty exec ref"
            continue
        program = resolve_program(argv[0], sut)
        if program is None:
            results["failed"][cid] = f"program {argv[0]!r} not on the exec allowlist or not found"
            continue
        if Path(program).name.lower().startswith("curl"):
            urls = [a for a in argv[1:] if a.startswith("http")]
            if not urls or not all(url_allowed(u, allow) for u in urls):
                results["failed"][cid] = "curl to a host outside the allowlist"
                continue
        env = dict(os.environ)
        scripts = sut / ".venv" / ("Scripts" if os.name == "nt" else "bin")
        env["PATH"] = str(scripts) + os.pathsep + env.get("PATH", "")
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            proc = subprocess.run(
                [program, *argv[1:]],
                cwd=sut,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as err:
            results["failed"][cid] = f"could not run: {err!r}"
            continue
        results["ran"] += 1
        output = proc.stdout + "\n" + proc.stderr
        if norm(ev.get("excerpt", "")) not in norm(output):
            tail = " ".join(output.split())[-160:]
            results["failed"][cid] = f"excerpt not in output (rc={proc.returncode}): ...{tail}"
        else:
            print(f"ok   {cid}: reproduced")
    for cid, why in results["failed"].items():
        print(f"FAIL {cid}: {why}")
    write_json(root / ".gates" / "g5.json", results)
    print(
        f"exec evidence re-run: {results['ran']}, failed: {len(results['failed'])}, "
        f"skipped (quote gone): {len(results['skipped_quote_gone'])}"
    )
    return 1 if results["failed"] else 0


# ----------------------------------------------------------------------------- G6
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
TICK_RE = re.compile(r"`([^`\s]+)`")
# A path: slash-separated, ending in a file extension or a slash. The docs
# write dotted module paths too (`common/sectors.SECTOR_INDEX`); those are
# names, not paths, and are left to the Verifiers.
PATHLIKE = re.compile(r"^[\w.\-]+(/[\w.\-]+)*(\.(py|md|yaml|yml|sh|json|jsonl|csv|txt|toml|ini|xlsx)|/)$")
# This repository writes paths from the root, from Code/, from the package
# root and from Documents/ (G-0004).
PATH_BASES = ("", "Code", "Code/src/algotrader", "Documents")


def milestone_lines(root: Path, rel: str) -> set[int] | None:
    """G-0007: the lines of ``rel`` this milestone added or changed - the diff
    against BASE_REF (default origin/DEV). None (every line) for a file git does
    not track yet. A failing git call fails the gate (raises)."""
    tracked = subprocess.run(
        ["git", "ls-files", "--error-unmatch", rel],
        cwd=root, capture_output=True, text=True, check=False,
    )
    if tracked.returncode != 0:
        return None
    base = os.environ.get("BASE_REF", "origin/DEV")
    diff = subprocess.run(
        ["git", "diff", "--unified=0", base, "--", rel],
        cwd=root, capture_output=True, text=True, encoding="utf-8", check=True,
    ).stdout
    lines: set[int] = set()
    for m in re.finditer(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", diff, re.MULTILINE):
        start, count = int(m.group(1)), int(m.group(2) or 1)
        lines.update(range(start, start + count))
    return lines


def superseded_by_verified(row: dict[str, Any], rows: list[dict[str, Any]]) -> str | None:
    """G-0008: the id of a VERIFIED row that supersedes ``row`` (directly or
    through a chain of superseding rows), or None."""
    by_parent: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        if r.get("supersedes"):
            by_parent.setdefault(str(r["supersedes"]), []).append(r)
    todo, seen = [str(row.get("id"))], set()
    while todo:
        cid = todo.pop()
        if cid in seen:
            continue
        seen.add(cid)
        for child in by_parent.get(cid, []):
            if child.get("status") == "VERIFIED":
                return str(child["id"])
            todo.append(str(child["id"]))
    return None


def g6(root: Path) -> int:
    """The artifacts this ledger verifies (not every document in the
    repository, whose path conventions predate the pipeline - G-0004)."""
    failures = []
    checked = 0
    artifacts = sorted(
        {str(r.get("artifact")) for r in read_ledger(root) if is_claim(r) and r.get("artifact")}
    )
    for rel in artifacts:
        path = root / rel
        if not path.is_file():
            failures.append(f"{rel}: artifact missing")
            continue
        scope = milestone_lines(root, rel)  # G-0007
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if scope is not None and n not in scope:
                continue
            if rel.endswith(".md"):
                for target in LINK_RE.findall(line):
                    if re.match(r"^(https?:|mailto:|#)", target):
                        continue
                    checked += 1
                    if not (path.parent / target.split("#")[0]).exists():
                        failures.append(f"{rel}:{n}: link target missing: {target}")
            for token in TICK_RE.findall(line):
                if "://" in token or not PATHLIKE.match(token):
                    continue
                checked += 1
                if not any((root / base / token).exists() for base in PATH_BASES):
                    failures.append(f"{rel}:{n}: referenced path missing: {token}")
    for f in failures:
        print(f"FAIL {f}")
    print(f"paths/links checked: {checked}, missing: {len(failures)}")
    return 1 if failures else 0


# ----------------------------------------------------------------------------- G7
def schema_errors(row: dict[str, Any], ids: set[str], root: Path) -> list[str]:
    errs = []
    keys = set(row)
    if missing := REQUIRED_KEYS - keys:
        errs.append(f"missing keys {sorted(missing)}")
    if extra := keys - REQUIRED_KEYS - OPTIONAL_KEYS:
        errs.append(f"unknown keys {sorted(extra)}")
    if not re.fullmatch(r"C-\d{4}", str(row.get("id", ""))):
        errs.append("id must match C-####")
    if not isinstance(row.get("claim"), str) or not row.get("claim", "").strip():
        errs.append("claim must be a non-empty string")
    if row.get("category") not in CATEGORIES:
        errs.append(f"bad category {row.get('category')!r}")
    if not isinstance(row.get("artifact"), str) or not (root / row.get("artifact", "")).is_file():
        errs.append(f"artifact {row.get('artifact')!r} is not a file")
    if not isinstance(row.get("line"), int) or row.get("line", -1) < 0:
        errs.append("line must be a non-negative integer")
    if row.get("status") not in STATUSES:
        errs.append(f"bad status {row.get('status')!r}")
    ev = row.get("evidence")
    if not isinstance(ev, dict) or set(ev) != EVIDENCE_KEYS:
        errs.append(f"evidence must have exactly {sorted(EVIDENCE_KEYS)}")
    else:
        if ev["type"] not in EVIDENCE_TYPES:
            errs.append(f"bad evidence.type {ev['type']!r}")
        if not isinstance(ev["ref"], str) or not isinstance(ev["excerpt"], str):
            errs.append("evidence.ref and evidence.excerpt must be strings")
        elif len(ev["excerpt"].split()) > 25:
            errs.append("evidence.excerpt exceeds 25 words")
        if not isinstance(ev["tier"], int) or not 1 <= ev["tier"] <= 5:
            errs.append("evidence.tier must be an integer 1-5")
        if ev["retrieved_at"] is not None:
            try:
                dt.datetime.fromisoformat(str(ev["retrieved_at"]).replace("Z", "+00:00"))
            except ValueError:
                errs.append("evidence.retrieved_at is not ISO-8601")
        elif ev["type"] != "none":
            errs.append("evidence.retrieved_at is required when evidence exists")
    for key in ("verifier_run", "reviewer_model", "countermeasure", "supersedes"):
        if row.get(key) is not None and not isinstance(row.get(key), str):
            errs.append(f"{key} must be a string or null")
    if row.get("root_cause") is not None and row.get("root_cause") not in ROOT_CAUSES:
        errs.append(f"bad root_cause {row.get('root_cause')!r}")
    if row.get("supersedes") is not None and row["supersedes"] not in ids:
        errs.append(f"supersedes unknown id {row['supersedes']}")
    if "quote" in row and not isinstance(row["quote"], str):
        errs.append("quote must be a string")
    return errs


def gate_change_errors(row: dict[str, Any], root: Path) -> list[str]:
    """A gate_change row: who approved which change to which gate file, with before/after hashes."""
    errs = []
    keys = set(row)
    if missing := GATE_CHANGE_KEYS - keys:
        errs.append(f"missing keys {sorted(missing)}")
    if extra := keys - GATE_CHANGE_KEYS:
        errs.append(f"unknown keys {sorted(extra)}")
    if row.get("kind") != "gate_change":
        errs.append(f"bad kind {row.get('kind')!r}")
    if not re.fullmatch(r"G-\d{4}", str(row.get("id", ""))):
        errs.append("id must match G-####")
    if row.get("gate") not in GATE_IDS:
        errs.append(f"bad gate {row.get('gate')!r}")
    for key in ("approver", "reason"):
        if not isinstance(row.get(key), str) or not str(row.get(key)).strip():
            errs.append(f"{key} must be a non-empty string")
    try:
        dt.datetime.fromisoformat(str(row.get("at")).replace("Z", "+00:00"))
    except ValueError:
        errs.append("at is not ISO-8601")
    files = row.get("files")
    if not isinstance(files, dict) or not files:
        errs.append("files must map each changed path to {before, after}")
        return errs
    for path, h in files.items():
        if not (root / path).is_file():
            errs.append(f"file {path!r} not found")
        ok = isinstance(h, dict) and set(h) == {"before", "after"}
        if not ok or not all(re.fullmatch(r"[0-9a-f]{64}", str(v)) for v in h.values()):
            errs.append(f"files[{path!r}] must be {{before, after}} as sha256 hex")
    return errs


def rule_violation(row: dict[str, Any], allow: list[str]) -> str | None:
    """Return why a VERIFIED/CONTRADICTED entry breaks the status rules, or None."""
    status, cat, ev = row["status"], row["category"], row["evidence"]
    etype, tier, ref = ev["type"], ev["tier"], ev["ref"].strip()
    if status not in {"VERIFIED", "CONTRADICTED"}:
        return None
    if etype == "none" or not ref:
        return "evidence-free"
    if tier not in TIER_BY_TYPE[etype]:
        return f"tier {tier} inconsistent with evidence type {etype}"
    if etype in {"official_doc", "primary_web"}:
        urls = [u.strip() for u in ref.split("|")]
        if not all(url_allowed(u, allow) for u in urls):
            return "web evidence outside the allowlist"
    if status == "CONTRADICTED":
        return None if tier <= 3 else "a correction needs tool output or a tier 1-3 source"
    if tier == 5:
        return "tier 5 (memory) never yields VERIFIED"
    if cat in STRICT_CATEGORIES and tier > 2:
        return f"{cat} needs tier 1 or 2"
    if cat == "behavior" and etype != "exec":
        return "behavior needs exec evidence (G5 runs the code path)"
    if cat in WEB_OK_CATEGORIES and tier > 4:
        return f"{cat} needs tier 1-4"
    if cat == "number" and tier > 2:
        hosts = {urllib.parse.urlsplit(u.strip()).hostname for u in ref.split("|")}
        if len(hosts) < 2:
            return "a web-sourced number needs two independent primary sources"
    return None


def evidence_reproduces(row: dict[str, Any], sut: Path, g5_failed: dict[str, str]) -> str | None:
    """Return why recorded evidence does not reproduce, or None. Raises OSError if offline."""
    ev = row["evidence"]
    excerpt = norm(ev["excerpt"])
    if ev["type"] == "exec":
        return g5_failed.get(row["id"])
    if not excerpt:
        return "empty excerpt"
    if ev["type"] == "file":
        m = re.fullmatch(r"(.+?):(\d+)(?:-(\d+))?", ev["ref"].strip())
        if not m:
            return "file ref must be path:line or path:start-end"
        path = Path(m.group(1))
        path = path if path.is_absolute() else sut / path
        if not path.is_file():
            return f"file {m.group(1)} not found in the sandbox"
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        lo, hi = int(m.group(2)), int(m.group(3) or m.group(2))
        window = "\n".join(lines[max(0, lo - 4) : hi + 3])
        return None if excerpt in norm(window) else "excerpt not at the cited lines"
    # official_doc / primary_web: every cited page is fetched; the excerpt must be on one of them
    pages = []
    for url in [u.strip() for u in ev["ref"].split("|")]:
        status, final, body = fetch(url)
        pages.append((url, status, final, body))
    for _url, status, _final, body in pages:
        if status == 200 and excerpt in norm(html_text(body)):
            return None
    return "excerpt not found on the cited page(s): " + ", ".join(
        f"{u} -> {s}" for u, s, _, _ in pages
    )


def g7(root: Path, sut: Path) -> int:
    rows = read_ledger(root)
    allow = load_allowlist(root)
    ids = {r.get("id", "") for r in rows}
    problems: list[str] = []
    changed = False
    if len(ids) != len(rows):
        problems.append("duplicate ids")
    g5_file = root / ".gates" / "g5.json"
    if not g5_file.exists():
        print("FAIL G5 results missing; G7 cannot run")
        return 1
    g5_failed = json.loads(g5_file.read_text(encoding="utf-8"))["failed"]
    for row in rows:
        if not is_claim(row):
            if errs := gate_change_errors(row, root):
                problems.append(f"{row.get('id', '?')}: gate_change: {'; '.join(errs)}")
            continue
        errs = schema_errors(row, ids, root)
        if errs:
            problems.append(f"{row.get('id', '?')}: schema: {'; '.join(errs)}")
            continue
        cid = row["id"]
        artifact_text = (root / row["artifact"]).read_text(encoding="utf-8")
        if "quote" in row and norm(row["quote"]) not in norm(artifact_text):
            if row["status"] == "CONTRADICTED" or row.get("root_cause"):
                if not row.get("root_cause") or not row.get("countermeasure"):
                    problems.append(f"{cid}: corrected text removed but JIDOKA incomplete")
                    continue
                cm = row["countermeasure"]
                if cm not in GATE_IDS and not (root / cm).exists():
                    problems.append(f"{cid}: countermeasure {cm!r} is not a gate id or a path")
                    continue
            if row["status"] != "REMOVED":
                record(row, "REMOVED", "G7", "quoted text no longer in the artifact")
                changed = True
            continue
        # G-0008: a contradiction whose JIDOKA is complete and whose correction
        # chain ends in a VERIFIED row is resolved even when its (short) quote
        # still occurs elsewhere in the corrected text.
        if row["status"] == "CONTRADICTED" and row.get("root_cause") and row.get("countermeasure"):
            fixed = superseded_by_verified(row, rows)
            cm = row["countermeasure"]
            if fixed and (cm in GATE_IDS or (root / cm).exists()):
                record(row, "REMOVED", "G7", f"superseded by verified correction {fixed}")
                changed = True
                continue
        why = rule_violation(row, allow)
        if why is None and row["status"] in {"VERIFIED", "CONTRADICTED"}:
            try:
                why = evidence_reproduces(row, sut, g5_failed)
            except OSError as err:
                problems.append(f"{cid}: evidence fetch failed ({err}); gate cannot run")
                continue
            if why:
                why = f"evidence does not reproduce: {why}"
        if why:
            problems.append(f"{cid}: {row['status']} -> UNVERIFIED ({why})")
            record(row, "UNVERIFIED", "G7", why)
            changed = True
    if changed:
        write_ledger(root, rows)
    for p in problems:
        print(f"FAIL {p}")
    print(f"ledger entries: {len(rows)}, rule/schema problems: {len(problems)}")
    return 1 if problems else 0


# ----------------------------------------------------------------------------- verdict
def verdict(root: Path, gates: str) -> int:
    results = dict(item.split("=", 1) for item in gates.split(",") if "=" in item)
    all_rows = read_ledger(root)
    rows = [r for r in all_rows if is_claim(r)]
    totals: dict[str, int] = {s: 0 for s in sorted(STATUSES)}
    for r in rows:
        totals[r.get("status", "?")] = totals.get(r.get("status", "?"), 0) + 1
    blocking = [r["id"] for r in rows if r.get("status") in {"UNVERIFIED", "CONTRADICTED"}]
    unverifiable = [
        {
            "id": r["id"],
            "claim": r["claim"],
            "artifact": r["artifact"],
            "line": r["line"],
            "why": (r.get("history") or [{}])[-1].get("note", ""),
        }
        for r in rows
        if r.get("status") == "UNVERIFIABLE"
    ]
    gates_ok = all(results.get(g) == "PASS" for g in sorted(GATE_IDS))
    passed = gates_ok and not blocking and bool(rows)
    report = {
        "generated_at": now(),
        "gates": results,
        "ledger_totals": totals,
        "blocking_claims": blocking,
        "unverifiable_for_signoff": unverifiable,
        "gate_changes": [r.get("id") for r in all_rows if not is_claim(r)],
        "milestone_passes_gates": passed,
        "note": "Milestone also needs metrics in threshold and sign-off on UNVERIFIABLE.",
    }
    write_json(root / "verification" / "gates_report.json", report)
    print(
        json.dumps(
            {
                "gates": results,
                "totals": totals,
                "blocking": len(blocking),
                "unverifiable": len(unverifiable),
                "passes": passed,
            }
        )
    )
    return 0 if passed else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["g1", "g4", "g5", "g6", "g7", "verdict"])
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--sut", type=Path)
    ap.add_argument("--junit", type=Path)
    ap.add_argument("--gates", default="")
    a = ap.parse_args()
    root = a.root.resolve()
    sut = (a.sut or root).resolve()
    if a.cmd == "g1":
        return g1(root)
    if a.cmd == "g4":
        return g4(root, a.junit)
    if a.cmd == "g5":
        return g5(root, sut)
    if a.cmd == "g6":
        return g6(root)
    if a.cmd == "g7":
        return g7(root, sut)
    return verdict(root, a.gates)


if __name__ == "__main__":
    sys.exit(main())
