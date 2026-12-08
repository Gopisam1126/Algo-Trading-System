"""Mechanical plumbing between the roles. Never decides a status.

sut       mirror the code into the Verifier sandbox, withholding every *.md artifact's text
append    append an Extractor's claims to the ledger as UNVERIFIED (validates the JSON)
apply     copy Verifier verdict files into the ledger exactly as written
add-claim Builder appends one claim (e.g. a JIDOKA correction) as UNVERIFIED
jidoka    record root_cause + countermeasure on a CONTRADICTED claim (status untouched)
sample    seeded random sample for the Auditor (10% of VERIFIED, 10 paragraphs)
metrics   write verification/metrics.json from the ledger and the Auditor's results
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import random
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))
from gatekeeper import (  # noqa: E402
    CATEGORIES,
    CODE,
    EVIDENCE_KEYS,
    EVIDENCE_TYPES,
    ROOT_CAUSES,
    is_claim,
    norm,
    read_ledger,
    write_json,
    write_ledger,
)

VERDICT_STATUSES = {"VERIFIED", "CONTRADICTED", "UNVERIFIABLE"}
NO_EVIDENCE = {"type": "none", "ref": "", "excerpt": "", "retrieved_at": None, "tier": 5}
SUT_EXCLUDE = {
    ".venv",
    ".gates",
    "verification",
    "scripts",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "data",
    "htmlcov",
    "algotrader.egg-info",
}
SUT_EXCLUDE_FILES = {"coverage.json", ".coverage", ".env"}
WITHHELD = "[artifact under verification: content withheld from Verifiers]\n"


def now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def next_id(rows: list[dict[str, Any]]) -> int:
    return max((int(r["id"][2:]) for r in rows if is_claim(r)), default=0) + 1


def new_row(
    n: int,
    claim: str,
    category: str,
    artifact: str,
    line: int,
    quote: str,
    by: str,
    supersedes: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": f"C-{n:04d}",
        "claim": claim,
        "category": category,
        "artifact": artifact,
        "line": line,
        "status": "UNVERIFIED",
        "evidence": dict(NO_EVIDENCE),
        "verifier_run": None,
        "reviewer_model": None,
        "root_cause": None,
        "countermeasure": None,
        "quote": quote,
        "history": [{"at": now(), "by": by, "status": "UNVERIFIED", "note": "appended"}],
    }
    if supersedes:
        row["supersedes"] = supersedes
    return row


def withhold_python(text: str) -> str:
    """A Python artifact with every docstring and comment withheld, line
    numbers kept: the code stays runnable and citable at path:line, the
    prose under verification does not reach the Verifier."""
    import ast
    import io
    import tokenize

    lines = text.splitlines(keepends=True)
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.COMMENT:
            row, col = tok.start
            lines[row - 1] = lines[row - 1][:col] + "# [withheld]\n"
    for node in ast.walk(ast.parse(text)):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        body = node.body
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            doc = body[0]
            first, last = doc.lineno, doc.end_lineno or doc.lineno
            indent = lines[first - 1][: len(lines[first - 1]) - len(lines[first - 1].lstrip())]
            lines[first - 1] = f'{indent}"""[withheld]"""\n'
            for i in range(first, last):
                lines[i] = "\n"
    return "".join(lines)


def cmd_sut(root: Path, sut: Path, make_venv: bool) -> int:
    """The Verifier sandbox: the Python project (Code/) without its venv and
    data, every *.md withheld, every Python artifact's prose withheld."""
    code = root / CODE
    artifacts = {
        (root / str(r["artifact"])).resolve()
        for r in read_ledger(root)
        if is_claim(r) and r.get("artifact")
    }
    sut.mkdir(parents=True, exist_ok=True)
    for item in list(sut.iterdir()):
        if item.name != ".venv":
            shutil.rmtree(item) if item.is_dir() else item.unlink()
    for src in code.rglob("*"):
        rel = src.relative_to(code)
        if set(rel.parts) & SUT_EXCLUDE or src.is_dir() or rel.name in SUT_EXCLUDE_FILES:
            continue
        dst = sut / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.suffix.lower() == ".md":
            dst.write_text(WITHHELD, encoding="utf-8")
        elif src.suffix == ".py" and src.resolve() in artifacts:
            text = src.read_bytes().decode("utf-8")
            dst.write_bytes(withhold_python(text).encode("utf-8"))
        else:
            shutil.copy2(src, dst)
    venv = sut / ".venv"
    if make_venv and not venv.exists():
        # The constrained venv's packages, with the sandbox's src FIRST: the
        # editable algotrader (a path .pth to Code/src) lands after it.
        subprocess.run(["py", "-3.11", "-m", "venv", str(venv)], check=True)
        site = code / ".venv" / "Lib" / "site-packages"
        (venv / "Lib" / "site-packages" / "_sut.pth").write_text(
            f"{sut / 'src'}\nimport site; site.addsitedir(r'{site}')\n", encoding="utf-8"
        )
    print(f"sandbox ready: {sut}")
    return 0


def cmd_append(root: Path, artifact: str, extract: Path, run: str) -> int:
    try:
        data = json.loads(extract.read_text(encoding="utf-8"))
        claims = data["claims"]
        assert isinstance(claims, list)
    except (OSError, ValueError, KeyError, AssertionError) as err:
        print(f"MALFORMED extractor output: {err!r}")
        return 2
    text = (root / artifact).read_text(encoding="utf-8")
    rows = read_ledger(root)
    n = next_id(rows)
    bad = []
    for i, c in enumerate(claims):
        ok = (
            isinstance(c, dict)
            and isinstance(c.get("claim"), str)
            and c["claim"].strip()
            and c.get("category") in CATEGORIES
            and isinstance(c.get("line"), int)
            and isinstance(c.get("quote"), str)
            and norm(c["quote"]) in norm(text)
        )
        if not ok:
            bad.append(f"claim[{i}]: {c!r:.160}")
    if bad:
        print("MALFORMED extractor output (nothing appended):")
        print("\n".join(bad))
        return 2
    for c in claims:
        rows.append(
            new_row(
                n,
                c["claim"].strip(),
                c["category"],
                artifact,
                c["line"],
                c["quote"],
                f"extractor:{run}",
            )
        )
        n += 1
    write_ledger(root, rows)
    print(f"appended {len(claims)} claims from {artifact}")
    return 0


def valid_verdict(v: Any, cid: str) -> str | None:
    if not isinstance(v, dict) or v.get("id") != cid:
        return "not an object for this claim id"
    if v.get("status") not in VERDICT_STATUSES:
        return f"status {v.get('status')!r} not one of {sorted(VERDICT_STATUSES)}"
    ev = v.get("evidence")
    if not isinstance(ev, dict) or set(ev) != EVIDENCE_KEYS or ev.get("type") not in EVIDENCE_TYPES:
        return "evidence must have exactly type/ref/excerpt/retrieved_at/tier"
    return None


def cmd_apply(root: Path, run: str, outbox: Path, ids: list[str]) -> int:
    rows = read_ledger(root)
    by_id = {r["id"]: r for r in rows}
    missing, malformed, applied = [], [], 0
    for cid in ids:
        f = outbox / run / f"{cid}.json"
        if not f.exists():
            missing.append(cid)
            continue
        try:
            v = json.loads(f.read_text(encoding="utf-8"))
        except ValueError as err:
            malformed.append(f"{cid}: {err}")
            continue
        if why := valid_verdict(v, cid):
            malformed.append(f"{cid}: {why}")
            continue
        row = by_id[cid]
        row["status"] = v["status"]
        row["evidence"] = v["evidence"]
        row["verifier_run"] = f"{run}:{cid}"
        row.setdefault("history", []).append(
            {
                "at": now(),
                "by": f"verifier:{run}",
                "status": v["status"],
                "note": str(v.get("correction") or v.get("notes") or "")[:400],
            }
        )
        applied += 1
    write_ledger(root, rows)
    print(f"applied {applied}; missing {missing}; malformed {malformed}")
    return 0 if not missing and not malformed else 3


def cmd_add_claim(root: Path, a: argparse.Namespace) -> int:
    rows = read_ledger(root)
    text = (root / a.artifact).read_text(encoding="utf-8")
    if norm(a.quote) not in norm(text):
        print("quote not found in the artifact")
        return 2
    rows.append(
        new_row(
            next_id(rows), a.claim, a.category, a.artifact, a.line, a.quote, "builder", a.supersedes
        )
    )
    write_ledger(root, rows)
    print(f"appended {rows[-1]['id']}")
    return 0


def cmd_jidoka(root: Path, cid: str, cause: str, countermeasure: str) -> int:
    if cause not in ROOT_CAUSES:
        print(f"root cause must be one of {sorted(ROOT_CAUSES)}")
        return 2
    rows = read_ledger(root)
    row = next(r for r in rows if r["id"] == cid)
    if row["status"] != "CONTRADICTED":
        print(f"{cid} is {row['status']}, not CONTRADICTED")
        return 2
    row["root_cause"], row["countermeasure"] = cause, countermeasure
    write_ledger(root, rows)
    print(f"{cid}: root_cause={cause} countermeasure={countermeasure}")
    return 0


def paragraphs(root: Path, artifacts: list[str]) -> list[dict[str, Any]]:
    out = []
    for art in artifacts:
        lines = (root / art).read_text(encoding="utf-8").splitlines()
        start = None
        for i, line in enumerate([*lines, ""], 1):
            if line.strip() and not line.startswith("#"):
                start = start or i
            elif start:
                out.append(
                    {
                        "artifact": art,
                        "lines": [start, i - 1],
                        "text": "\n".join(lines[start - 1 : i - 1]),
                    }
                )
                start = None
    return out


def cmd_sample(
    root: Path, seed: int, frac: float, minimum: int, n_par: int, artifacts: list[str], out: Path
) -> int:
    rng = random.Random(seed)
    verified = [r["id"] for r in read_ledger(root) if r.get("status") == "VERIFIED"]
    k = min(len(verified), max(minimum, math.ceil(frac * len(verified))))
    pars = paragraphs(root, artifacts)
    sample = {
        "seed": seed,
        "fraction": frac,
        "minimum": minimum,
        "verified_population": len(verified),
        "reverify": sorted(rng.sample(verified, k)),
        "paragraphs": rng.sample(pars, min(n_par, len(pars))),
    }
    write_json(out, sample)
    print(
        f"re-verify {k}/{len(verified)} VERIFIED; {len(sample['paragraphs'])} paragraphs -> {out}"
    )
    return 0


def first_verdict(row: dict[str, Any]) -> str | None:
    for h in row.get("history", []):
        if h["by"].startswith("verifier:"):
            return str(h["status"])
    return None


def first_contradiction_survived(row: dict[str, Any]) -> bool:
    """First Verifier verdict was CONTRADICTED and the Gatekeeper did not throw it away."""
    hist = row.get("history", [])
    for i, h in enumerate(hist):
        if h["by"].startswith("verifier:"):
            nxt = hist[i + 1] if i + 1 < len(hist) else None
            thrown_away = bool(nxt and nxt["by"] == "G7" and nxt["status"] == "UNVERIFIED")
            return h["status"] == "CONTRADICTED" and not thrown_away
    return False


def cmd_metrics(root: Path, audit: Path, thresholds: Path, milestone: str) -> int:
    rows = [r for r in read_ledger(root) if is_claim(r)]  # gate_change rows are not claims
    by_id = {r["id"]: r for r in rows}
    a = json.loads(audit.read_text(encoding="utf-8"))
    th = json.loads(thresholds.read_text(encoding="utf-8"))
    original = [r for r in rows if not r.get("supersedes")]
    total = len(original)
    contradicted = sum(1 for r in original if first_verdict(r) == "CONTRADICTED")
    unverifiable = sum(1 for r in rows if r["status"] == "UNVERIFIABLE")
    seeds = a["seeded_errors"]
    raw = sum(1 for s in seeds if s["verifier_status"] == "CONTRADICTED")
    caught = sum(
        1
        for s in seeds
        if any(first_contradiction_survived(by_id[i]) for i in s["ledger_ids"] if i in by_id)
    )
    caught_any = sum(1 for s in seeds if s["caught_by_pipeline"])
    found = a["independent_extraction"]["claims_found"]
    missed = a["independent_extraction"]["missed_by_extractor"]
    audited = a["reverification"]["audited"]
    wrong = a["reverification"]["found_wrong"]
    m = {
        "milestone": milestone,
        "computed_at": now(),
        "total_claims": total,
        "hallucination_rate": round(contradicted / total, 4) if total else None,
        "detection_recall": round(caught / len(seeds), 4) if seeds else None,
        "detection_recall_raw_verdicts": round(raw / len(seeds), 4) if seeds else None,
        "detection_recall_pipeline": round(caught_any / len(seeds), 4) if seeds else None,
        "extraction_recall": round(1 - missed / found, 4) if found else None,
        "escape_rate": round(wrong / audited, 4) if audited else None,
        "unverifiable_rate": round(unverifiable / len(rows), 4) if rows else None,
        "counts": {
            "contradicted_first_pass": contradicted,
            "seeds": len(seeds),
            "seeds_contradicted_surviving_g7": caught,
            "seeds_contradicted_raw": raw,
            "seeds_caught_any_layer": caught_any,
            "auditor_claims_found": found,
            "missed_by_extractor": missed,
            "audited_verified": audited,
            "audited_found_wrong": wrong,
            "unverifiable": unverifiable,
            "ledger_rows": len(rows),
        },
        "thresholds_used": th,
    }
    m["breaches"] = [
        name
        for name, ok in [
            (
                "detection_recall",
                m["detection_recall"] is not None
                and m["detection_recall"] >= th["detection_recall_min"],
            ),
            (
                "extraction_recall",
                m["extraction_recall"] is not None
                and m["extraction_recall"] >= th["extraction_recall_min"],
            ),
            (
                "escape_rate",
                m["escape_rate"] is not None and m["escape_rate"] <= th["escape_rate_max"],
            ),
        ]
        if not ok
    ]
    path = root / "verification" / "metrics.json"
    history = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"milestones": []}
    history["milestones"] = [x for x in history["milestones"] if x["milestone"] != milestone] + [m]
    write_json(path, history)
    print(json.dumps({k: m[k] for k in m if k not in {"counts", "thresholds_used"}}, indent=1))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    ap.add_argument("--root", type=Path, default=Path.cwd())
    s = sub.add_parser("sut")
    s.add_argument("--sut", type=Path, required=True)
    s.add_argument("--venv", action="store_true")
    s = sub.add_parser("append")
    s.add_argument("--artifact", required=True)
    s.add_argument("--extract", type=Path, required=True)
    s.add_argument("--run", required=True)
    s = sub.add_parser("apply")
    s.add_argument("--run", required=True)
    s.add_argument("--outbox", type=Path, required=True)
    s.add_argument("--ids", required=True, help="comma-separated, or a range C-0001..C-0034")
    s = sub.add_parser("add-claim")
    for k in ("artifact", "claim", "category", "quote"):
        s.add_argument(f"--{k}", required=True)
    s.add_argument("--line", type=int, required=True)
    s.add_argument("--supersedes")
    s = sub.add_parser("jidoka")
    s.add_argument("--id", required=True)
    s.add_argument("--root-cause", required=True)
    s.add_argument("--countermeasure", required=True)
    s = sub.add_parser("sample")
    s.add_argument("--seed", type=int, required=True)
    s.add_argument("--frac", type=float, default=0.10)
    s.add_argument("--min", type=int, default=1)
    s.add_argument("--paragraphs", type=int, default=10)
    s.add_argument("--artifacts", required=True)
    s.add_argument("--out", type=Path, required=True)
    s = sub.add_parser("metrics")
    s.add_argument("--audit", type=Path, required=True)
    s.add_argument("--thresholds", type=Path, required=True)
    s.add_argument("--milestone", required=True)
    a = ap.parse_args()
    root = a.root.resolve()
    if a.cmd == "sut":
        return cmd_sut(root, a.sut.resolve(), a.venv)
    if a.cmd == "append":
        return cmd_append(root, a.artifact, a.extract, a.run)
    if a.cmd == "apply":
        if ".." in a.ids:
            lo, hi = (int(x[2:]) for x in a.ids.split(".."))
            ids = [f"C-{i:04d}" for i in range(lo, hi + 1)]
        else:
            ids = [x.strip() for x in a.ids.split(",") if x.strip()]
        return cmd_apply(root, a.run, a.outbox, ids)
    if a.cmd == "add-claim":
        return cmd_add_claim(root, a)
    if a.cmd == "jidoka":
        return cmd_jidoka(root, a.id, a.root_cause, a.countermeasure)
    if a.cmd == "sample":
        return cmd_sample(root, a.seed, a.frac, a.min, a.paragraphs, a.artifacts.split(","), a.out)
    return cmd_metrics(root, a.audit, a.thresholds, a.milestone)


if __name__ == "__main__":
    sys.exit(main())
