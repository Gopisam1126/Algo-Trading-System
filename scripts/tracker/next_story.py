"""Which story next: the backlog's dependency graph checked, and the ready stories ranked.

Read-only over ``Documents/BACKLOG_Tracker.xlsx`` (the Backlog sheet). /sdlc Phase 0
runs it; nothing here writes the workbook.

    python scripts/tracker/next_story.py                  # check + the ready list
    python scripts/tracker/next_story.py --milestone M1   # ... inside one milestone
    python scripts/tracker/next_story.py --closure E23-S10,E16-S03   # what those need
    python scripts/tracker/next_story.py --self-test

## The design record

**The decision.** The next story is the READY one (every dependency QA-Success or
Closed) that starts the longest chain of open work after it - critical-path first.
The graph is checked before anything is ranked: a dependency loop, a dependency on a
story that does not exist, and a milestone that needs a story outside itself each
exit 1, because a ranking over a broken graph is a confident wrong answer.

**The alternative rejected.** Picking by ID order or by estimate. On 17 Dec 2026
the open backlog held 166 estimated days whose longest chain was 16.5: 54 stories
were ready at once, so the order chosen decides how soon the long chains finish.
ID order had no way to see that the backtest/gauntlet chain gates every paper trade.

**The failure it prevents.** The same audit found a loop (E11-S08 and E19-S02 each
waiting on the other) and dependencies on whole epics ("E08, E09") that dragged a
news UI page into the must-have set. Both were invisible in the sheet.

**What would make this wrong.** Estimates that are badly off (the rank is in
estimated days), or dependencies recorded only in prose. A dependency written as a
bare epic is honoured - every story in that epic - and WARNED, so it gets narrowed.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKBOOK = ROOT / "Documents" / "BACKLOG_Tracker.xlsx"
DONE = frozenset({"QA-Success", "Closed"})
GONE = frozenset({"Removed"})
_ID = re.compile(r"\bE\d\d-S\d\d\b")
_RANGE = re.compile(r"\b(E\d\d)-S(\d\d)\.\.S?(\d\d)\b")
_EPIC = re.compile(r"\b(E\d\d)\b(?!-S)")
_PAREN = re.compile(r"\([^)]*\)")


@dataclass
class Story:
    sid: str
    status: str
    priority: str
    est: float
    deps_text: str
    sprint: str
    title: str
    deps: set[str] = field(default_factory=set)
    epic_wide: list[str] = field(default_factory=list)


def parse_deps(text: str, sid: str, by_epic: dict[str, list[str]]) -> tuple[set[str], list[str]]:
    """Story IDs a dependency cell names, and the bare epics among them.

    Parentheses are dropped first: they carry reasons ("corrected from 'E07-S02'",
    "E15 (order gateway)"), and a story named in a correction is not a dependency.
    """
    body = _PAREN.sub("", text or "")
    out: set[str] = set()
    for m in _RANGE.finditer(body):
        out.update(f"{m.group(1)}-S{n:02d}" for n in range(int(m.group(2)), int(m.group(3)) + 1))
    body = _RANGE.sub("", body)
    out.update(_ID.findall(body))
    epics = _EPIC.findall(body)
    for e in epics:
        out.update(s for s in by_epic.get(e, []) if s != sid)
    out.discard(sid)
    return out, epics


def load(path: Path = WORKBOOK) -> dict[str, Story]:
    import openpyxl  # the venv has it; imported here so --self-test needs nothing

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    rows = list(wb["Backlog"].iter_rows(values_only=True))
    hi = next(i for i, r in enumerate(rows) if any(str(c).strip() == "Status" for c in r if c))
    head = {str(c).strip(): j for j, c in enumerate(rows[hi]) if c}
    raw = []
    for r in rows[hi + 1 :]:
        if not (r[0] and re.fullmatch(r"E\d\d-S\d\d", str(r[0]).strip())):
            continue
        raw.append(
            Story(
                sid=str(r[0]).strip(),
                status=str(r[head["Status"]] or "").strip(),
                priority=str(r[head["Priority"]] or "").strip(),
                est=float(r[head["Est. Days"]] or 0),
                deps_text=str(r[head["Dependencies"]] or ""),
                sprint=str(r[head["Sprint"]] or "").strip(),
                title=str(r[head["Story Title"]] or "").strip(),
            )
        )
    return link(raw)


def link(raw: Iterable[Story]) -> dict[str, Story]:
    stories = {s.sid: s for s in raw if s.status not in GONE}
    by_epic: dict[str, list[str]] = {}
    for s in stories:
        by_epic.setdefault(s[:3], []).append(s)
    for s in stories.values():
        s.deps, s.epic_wide = parse_deps(s.deps_text, s.sid, by_epic)
    return stories


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def check(stories: dict[str, Story], milestone: str | None = None) -> Report:
    rep = Report()
    open_ = {k for k, s in stories.items() if s.status not in DONE}
    for k in sorted(open_):
        s = stories[k]
        unknown = sorted(d for d in s.deps if d not in stories)
        if unknown:
            rep.errors.append(f"{k} depends on stories that do not exist: {', '.join(unknown)}")
        if s.epic_wide:
            rep.warnings.append(
                f"{k} depends on whole epic(s) {', '.join(s.epic_wide)} - name the stories it needs"
            )
    for cycle in cycles(stories, open_):
        rep.errors.append("dependency loop: " + " -> ".join(cycle))
    if milestone:
        members = {k for k in open_ if stories[k].sprint == milestone}
        if not members:
            rep.errors.append(f"no open story carries Sprint = {milestone}")
        for k in sorted(members):
            missing = sorted(
                d for d in stories[k].deps if d in open_ and stories[d].sprint != milestone
            )
            if missing:
                rep.errors.append(
                    f"{k} is in {milestone} but needs {', '.join(missing)}, which is not"
                )
    return rep


def cycles(stories: dict[str, Story], scope: set[str]) -> list[list[str]]:
    found: list[list[str]] = []
    state: dict[str, int] = {}

    def visit(k: str, path: list[str]) -> None:
        state[k] = 1
        for d in sorted(stories[k].deps):
            if d not in scope:
                continue
            if state.get(d) == 1:
                found.append(path[path.index(d) :] + [d])
            elif d not in state:
                visit(d, path + [d])
        state[k] = 2

    for k in sorted(scope):
        if k not in state:
            visit(k, [k])
    return found


def closure(stories: dict[str, Story], targets: Iterable[str]) -> set[str]:
    """Every open story the targets need, the targets included."""
    seen: set[str] = set()
    todo = [t for t in targets if t in stories and stories[t].status not in DONE]
    while todo:
        k = todo.pop()
        if k in seen:
            continue
        seen.add(k)
        todo.extend(d for d in stories[k].deps if d in stories and stories[d].status not in DONE)
    return seen


def rank(stories: dict[str, Story], scope: set[str]) -> list[tuple[float, str]]:
    """Ready stories in scope, longest chain of open work after them first.

    Callers must have run :func:`check` - a loop would recurse forever.
    """
    dependents: dict[str, set[str]] = {k: set() for k in scope}
    for k in scope:
        for d in stories[k].deps:
            if d in scope:
                dependents[d].add(k)

    @lru_cache(maxsize=None)
    def tail(k: str) -> float:
        return stories[k].est + max((tail(d) for d in dependents[k]), default=0.0)

    ready = [k for k in scope if all(stories[d].status in DONE for d in stories[k].deps if d in stories)]
    return sorted(((tail(k), k) for k in ready), key=lambda t: (-t[0], t[1]))


def critical_path(stories: dict[str, Story], scope: set[str]) -> tuple[float, list[str]]:
    @lru_cache(maxsize=None)
    def longest(k: str) -> tuple[float, tuple[str, ...]]:
        best = max(
            (longest(d) for d in stories[k].deps if d in scope),
            key=lambda v: v[0],
            default=(0.0, ()),
        )
        return best[0] + stories[k].est, best[1] + (k,)

    if not scope:
        return 0.0, []
    days, path = max((longest(k) for k in scope), key=lambda v: v[0])
    return days, list(path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--milestone", help="rank only stories whose Sprint is this (e.g. M1)")
    ap.add_argument("--closure", help="comma-separated targets: list every open story they need")
    ap.add_argument("--top", type=int, default=15, help="how many ready stories to show")
    ap.add_argument("--workbook", type=Path, default=WORKBOOK)
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args(argv)
    if a.self_test:
        return self_test()
    stories = load(a.workbook)
    rep = check(stories, a.milestone)
    for w in rep.warnings:
        print("WARN ", w)
    for e in rep.errors:
        print("ERROR", e)
    if rep.errors:
        print(f"\n{len(rep.errors)} error(s): fix the tracker before choosing a story.")
        return 1
    open_ = {k for k, s in stories.items() if s.status not in DONE}
    if a.closure:
        need = closure(stories, [t.strip() for t in a.closure.split(",") if t.strip()])
        days = sum(stories[k].est for k in need)
        print(f"{len(need)} open stories, {days:g} estimated days:")
        for k in sorted(need):
            print(f"  {k}  {stories[k].priority}  {stories[k].est:g}d  {stories[k].title[:70]}")
        return 0
    scope = {k for k in open_ if stories[k].sprint == a.milestone} if a.milestone else open_
    days, path = critical_path(stories, scope)
    label = a.milestone or "all open work"
    print(f"{label}: {len(scope)} open stories, {sum(stories[k].est for k in scope):g} estimated days")
    print(f"longest chain: {days:g} days - {' > '.join(path)}")
    ready = rank(stories, scope)
    print(f"\nready now: {len(ready)} (longest chain after each first)")
    for t, k in ready[: a.top]:
        s = stories[k]
        print(f"  {k}  chain {t:4.1f}d  {s.priority}  {s.est:g}d  {s.title[:64]}")
    return 0


def self_test() -> int:
    def mk(sid, deps="", status="New", sprint="", est=1.0):
        return Story(sid, status, "P0", est, deps, sprint, sid)

    st = link([mk("E01-S01", status="QA-Success"), mk("E01-S02", "E01-S01"), mk("E02-S01", "E01")])
    assert st["E02-S01"].deps == {"E01-S01", "E01-S02"} and st["E02-S01"].epic_wide == ["E01"]
    assert any("whole epic" in w for w in check(st).warnings), "epic-wide dependency not warned"
    st = link([mk("E01-S01", "E01-S02"), mk("E01-S02", "E01-S01")])
    assert any("loop" in e for e in check(st).errors), "loop not found"
    st = link([mk("E01-S01", "E09-S09")])
    assert any("do not exist" in e for e in check(st).errors), "unknown dependency not found"
    st = link([mk("E01-S01", "E01-S02 (corrected from 'E01-S03')"), mk("E01-S02"), mk("E01-S03")])
    assert st["E01-S01"].deps == {"E01-S02"}, "a story named in parentheses became a dependency"
    st = link([mk("E09-S07", "E09-S01..S03"), mk("E09-S01"), mk("E09-S02"), mk("E09-S03")])
    assert st["E09-S07"].deps == {"E09-S01", "E09-S02", "E09-S03"}, "range not expanded"
    st = link([mk("E01-S01", sprint="M1"), mk("E01-S02", "E01-S01", sprint="M1"), mk("E01-S03", "E01-S04", sprint="M1"), mk("E01-S04")])
    assert any("E01-S03 is in M1 but needs E01-S04" in e for e in check(st, "M1").errors), "open closure"
    # CONTROL: a closed milestone and a clean graph produce no error at all.
    st = link([mk("E01-S01", sprint="M1"), mk("E01-S02", "E01-S01", sprint="M1"), mk("E01-S03", status="Closed")])
    assert check(st, "M1").errors == [] and check(st).errors == [], "a clean graph was refused"
    # Ranking: the ready story that starts the longer chain comes first.
    st = link([mk("E01-S01", est=1), mk("E01-S02", est=1), mk("E01-S03", "E01-S01", est=5)])
    assert [k for _, k in rank(st, set(st))] == ["E01-S01", "E01-S02"], "critical path not first"
    assert closure(st, ["E01-S03"]) == {"E01-S01", "E01-S03"}
    assert critical_path(st, set(st)) == (6.0, ["E01-S01", "E01-S03"])
    print("self-test: 11 checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
