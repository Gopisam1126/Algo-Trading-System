"""E11-S01: the pre-market pipeline - stages that checkpoint, resume and keep their deadlines.

The store here is a faithful stand-in for ``PremarketRunRepository``: it keeps
what the tables keep, refuses every row the tables' CHECK constraints refuse,
and hands outputs back the way JSONB does (keys reordered by length) - so a
test that passes here proves the pipeline writes nothing the database would
reject. The integration test runs the same pipeline over the real tables.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from algotrader.common.calendar import IST, MarketCalendar, load_holidays_with_status
from algotrader.common.db.premarket_runs import Checkpoint, RunRecord
from algotrader.premarket import pipeline as module
from algotrader.premarket.pipeline import (
    AlertKind,
    PipelineAlert,
    PipelineBusyError,
    PipelineError,
    PremarketPipeline,
    RunStatus,
    StageContext,
    StageSpec,
    StageStatus,
    effective_status,
)

CODE = Path(__file__).resolve().parents[2]
_STATUS = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
CAL = MarketCalendar(_STATUS.dates, covers_years=_STATUS.covers_years)
DAY = dt.date(2026, 12, 10)  # a Thursday
SATURDAY = dt.date(2026, 12, 12)
FP = "config-hash-1"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_STAGE = re.compile(r"[a-z][a-z0-9_]{0,31}")


def ist(hour: int, minute: int = 0, day: dt.date = DAY) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(hour, minute), tzinfo=IST)


class Clock:
    def __init__(self, at: dt.datetime) -> None:
        self.at = at

    def __call__(self) -> dt.datetime:
        return self.at


class Kill(BaseException):
    """The process dying mid-stage: not an Exception, so nothing records it."""


def _jsonb(value: Any) -> Any:
    """What JSONB returns: keys shorter first, then by bytes; numbers as
    ``numeric`` spells them - no negative zero, and a float from 1e16 up
    spelled (and so read back) as an integer."""
    if isinstance(value, dict):
        return {k: _jsonb(value[k]) for k in sorted(value, key=lambda k: (len(k), k))}
    if isinstance(value, list):
        return [_jsonb(v) for v in value]
    if isinstance(value, float) and (value == 0.0 or abs(value) >= 1e16):
        return 0.0 if value == 0.0 else int(value)
    return value


class MemoryStore:
    """What the two tables keep, with their CHECK constraints."""

    def __init__(self) -> None:
        self.runs: dict[dt.date, dict[str, Any]] = {}
        self.rows: dict[tuple[dt.date, str], dict[str, Any]] = {}
        self.held: set[dt.date] = set()

    @asynccontextmanager
    async def lock(self, trade_date: dt.date) -> AsyncIterator[None]:
        if trade_date in self.held:
            raise PipelineBusyError(f"another pre-market run holds {trade_date}")
        self.held.add(trade_date)
        try:
            yield
        finally:
            self.held.discard(trade_date)

    @staticmethod
    def _check_run(r: dict[str, Any]) -> None:
        assert r["status"] in {"RUNNING", "COMPLETE", "DEGRADED"}
        assert r["attempts"] >= 1
        assert (r["status"] == "RUNNING") == (r["finished_at"] is None)
        assert r["status"] != "DEGRADED" or r["reason"] != ""

    @staticmethod
    def _check_row(stage: str, r: dict[str, Any]) -> None:
        assert r["status"] in {"RUNNING", "COMPLETED", "FAILED", "OVERRAN", "SKIPPED"}
        assert _STAGE.fullmatch(stage)
        assert (r["status"] == "COMPLETED") == (r["output"] is not None)
        assert r["status"] != "COMPLETED" or _DIGEST.fullmatch(r["inputs_digest"] or "")
        assert r["attempts"] >= 0
        assert r["status"] == "SKIPPED" or (r["attempts"] >= 1 and r["started_at"] is not None)
        assert (r["status"] == "RUNNING") == (r["finished_at"] is None)

    async def begin(
        self, trade_date: dt.date, *, at: dt.datetime, hard_stop_at: dt.datetime, fingerprint: str
    ) -> dict[str, Checkpoint]:
        old = self.runs.get(trade_date)
        self.runs[trade_date] = run = {
            "status": "RUNNING",
            "attempts": old["attempts"] + 1 if old else 1,
            "started_at": at,
            "finished_at": None,
            "hard_stop_at": hard_stop_at,
            "fingerprint": fingerprint,
            "reason": "",
        }
        self._check_run(run)
        return self.checkpoints(trade_date)

    def checkpoints(self, trade_date: dt.date) -> dict[str, Checkpoint]:
        return {
            stage: Checkpoint(
                stage=stage,
                status=StageStatus(r["status"]),
                output=None if r["output"] is None else _jsonb(json.loads(r["output"])),
                inputs_digest=r["inputs_digest"],
                attempts=r["attempts"],
                started_at=r["started_at"],
                finished_at=r["finished_at"],
                deadline_at=r["deadline_at"],
                detail=r["detail"],
            )
            for (d, stage), r in self.rows.items()
            if d == trade_date
        }

    async def start_stage(
        self, trade_date: dt.date, stage: str, *, at: dt.datetime, deadline_at: dt.datetime
    ) -> None:
        old = self.rows.get((trade_date, stage))
        row = {
            "status": "RUNNING",
            "output": None,
            "inputs_digest": None,
            "attempts": (old["attempts"] if old else 0) + 1,
            "started_at": at,
            "finished_at": None,
            "deadline_at": deadline_at,
            "detail": "",
        }
        self._check_row(stage, row)
        self.rows[(trade_date, stage)] = row

    async def finish_stage(
        self,
        trade_date: dt.date,
        stage: str,
        *,
        status: StageStatus,
        at: dt.datetime,
        deadline_at: dt.datetime,
        output: Mapping[str, Any] | None = None,
        inputs_digest: str | None = None,
        detail: str = "",
    ) -> None:
        old = self.rows.get((trade_date, stage))
        row = {
            "status": status.value,
            "output": None if output is None else json.dumps(output),
            "inputs_digest": inputs_digest,
            "attempts": old["attempts"] if old else 0,
            "started_at": old["started_at"] if old else None,
            "finished_at": at,
            "deadline_at": deadline_at,
            "detail": detail,
        }
        self._check_row(stage, row)
        self.rows[(trade_date, stage)] = row

    async def finish_run(
        self, trade_date: dt.date, *, status: RunStatus, at: dt.datetime, reason: str
    ) -> None:
        run = {**self.runs[trade_date], "status": status.value, "finished_at": at, "reason": reason}
        self._check_run(run)
        self.runs[trade_date] = run

    def record(self, trade_date: dt.date) -> RunRecord:
        r = self.runs[trade_date]
        return RunRecord(
            trade_date=trade_date,
            status=RunStatus(r["status"]),
            attempts=r["attempts"],
            started_at=r["started_at"],
            finished_at=r["finished_at"],
            hard_stop_at=r["hard_stop_at"],
            fingerprint=r["fingerprint"],
            reason=r["reason"],
        )

    def status_of(self, stage: str, trade_date: dt.date = DAY) -> str:
        return str(self.rows[(trade_date, stage)]["status"])


class Echo:
    """Returns what it saw of every earlier stage, and a value of its own."""

    def __init__(self, name: str, value: Any = 1, *, kill_on: set[int] | None = None) -> None:
        self.name, self.value, self.calls = name, value, 0
        self.kill_on = kill_on or set()
        self.seen: dict[str, Any] = {}

    async def run(self, ctx: StageContext) -> Mapping[str, Any]:
        self.calls += 1
        if self.calls in self.kill_on:
            raise Kill(f"killed in {self.name}")
        self.seen = dict(ctx.upstream)
        return {
            "stage": self.name,
            "value": self.value,
            "upstream": {k: None if v is None else v["stage"] for k, v in ctx.upstream.items()},
        }


class Raises:
    def __init__(self, exc: Exception) -> None:
        self.exc, self.calls = exc, 0

    async def run(self, ctx: StageContext) -> Mapping[str, Any]:
        self.calls += 1
        raise self.exc


class Returns:
    def __init__(self, value: Any) -> None:
        self.value, self.calls = value, 0

    async def run(self, ctx: StageContext) -> Any:
        self.calls += 1
        return self.value


class Sleeps:
    def __init__(self, seconds: float, *, stubborn: bool = False) -> None:
        self.seconds, self.stubborn, self.calls, self.finished = seconds, stubborn, 0, False

    async def run(self, ctx: StageContext) -> Mapping[str, Any]:
        self.calls += 1
        try:
            await asyncio.sleep(self.seconds)
        except asyncio.CancelledError:
            if not self.stubborn:
                raise
            await asyncio.sleep(self.seconds)  # ignores its cancellation
        self.finished = True
        return {"late": True}


DEADLINES = {"sync": 6, "universe": 7, "scoring": 8, "synthesis": 9}


def _stages(
    stages: Mapping[str, Any] | None = None, *, optional: tuple[str, ...] = ()
) -> list[StageSpec]:
    made = dict(stages or {})
    return [
        StageSpec(
            name=name,
            deadline=dt.time(hour),
            stage=made.get(name) or Echo(name),
            required=name not in optional,
        )
        for name, hour in DEADLINES.items()
    ]


def _pipeline(
    specs: list[StageSpec], store: MemoryStore, clock: Clock, alerts: list[PipelineAlert]
) -> PremarketPipeline:
    class Sink:
        async def send(self, alert: PipelineAlert) -> None:
            alerts.append(alert)

    return PremarketPipeline(specs, store=store, calendar=CAL, alerts=Sink(), clock=clock)


def _run(p: PremarketPipeline, day: dt.date = DAY, fingerprint: str = FP) -> Any:
    return asyncio.run(p.run(day, fingerprint=fingerprint))


@pytest.fixture
def world() -> tuple[MemoryStore, Clock, list[PipelineAlert]]:
    return MemoryStore(), Clock(ist(5, 30)), []


# ---------------------------------------------------------------------------
# Construction: a pipeline that could never run is refused before it tries
# ---------------------------------------------------------------------------


class TestConstruction:
    @pytest.mark.parametrize("name", ["Scoring", "1sync", "a" * 33, "a-b", "", "sync "])
    def test_a_stage_name_is_a_key(self, name: str) -> None:
        with pytest.raises(PipelineError, match="a stage name is"):
            StageSpec(name=name, deadline=dt.time(6), stage=Echo("x"))

    def test_the_longest_name_fits(self) -> None:
        assert StageSpec(name="a" * 32, deadline=dt.time(6), stage=Echo("x")).name == "a" * 32

    def test_a_deadline_is_a_naive_ist_time(self) -> None:
        with pytest.raises(PipelineError, match="naive IST time"):
            StageSpec(name="sync", deadline=dt.time(6, tzinfo=dt.UTC), stage=Echo("x"))
        with pytest.raises(PipelineError, match="naive IST time"):
            StageSpec(name="sync", deadline=ist(6), stage=Echo("x"))  # type: ignore[arg-type]

    def test_required_is_a_bool(self) -> None:
        with pytest.raises(PipelineError, match="required is True or False"):
            StageSpec(name="sync", deadline=dt.time(6), stage=Echo("x"), required=1)  # type: ignore[arg-type]

    def test_names_are_unique(self, world: Any) -> None:
        store, clock, alerts = world
        specs = [StageSpec("sync", dt.time(6), Echo("a")), StageSpec("sync", dt.time(7), Echo("b"))]
        with pytest.raises(PipelineError, match="unique"):
            _pipeline(specs, store, clock, alerts)

    def test_deadlines_never_go_backwards(self, world: Any) -> None:
        store, clock, alerts = world
        specs = [
            StageSpec("late", dt.time(8), Echo("a")),
            StageSpec("early", dt.time(7), Echo("b")),
        ]
        with pytest.raises(PipelineError, match="could never run"):
            _pipeline(specs, store, clock, alerts)

    def test_no_deadline_after_the_hard_stop(self, world: Any) -> None:
        store, clock, alerts = world
        specs = [StageSpec("publish", dt.time(9, 13), Echo("a"))]
        with pytest.raises(PipelineError, match="after the hard stop"):
            _pipeline(specs, store, clock, alerts)
        # control: AT the hard stop is allowed
        assert _pipeline([StageSpec("publish", dt.time(9, 12), Echo("a"))], store, clock, alerts)

    def test_the_hard_stop_is_a_naive_time(self, world: Any) -> None:
        store, _clock, _ = world
        with pytest.raises(PipelineError, match="hard stop"):
            PremarketPipeline(
                _stages(), store=store, calendar=CAL, hard_stop=dt.time(9, tzinfo=dt.UTC)
            )

    @pytest.mark.parametrize("stages", [[], ["not a spec"]])
    def test_a_pipeline_is_stage_specs(self, world: Any, stages: list[Any]) -> None:
        store, clock, alerts = world
        with pytest.raises(PipelineError, match="StageSpecs"):
            _pipeline(stages, store, clock, alerts)

    @pytest.mark.parametrize("fingerprint", ["", "x" * 65, "a\nb", 7])
    def test_the_fingerprint_is_one_short_line(self, world: Any, fingerprint: Any) -> None:
        store, clock, alerts = world
        with pytest.raises(PipelineError, match="fingerprint"):
            _run(_pipeline(_stages(), store, clock, alerts), fingerprint=fingerprint)

    def test_a_day_without_a_session_has_no_plan(self, world: Any) -> None:
        store, clock, alerts = world
        with pytest.raises(PipelineError, match="not a trading day"):
            _run(_pipeline(_stages(), store, clock, alerts), day=SATURDAY)
        assert store.runs == {}

    def test_the_clock_is_timezone_aware(self, world: Any) -> None:
        store, _, alerts = world
        naive = Clock(dt.datetime(2026, 12, 10, 5, 30))  # naive: the defect under test
        with pytest.raises(PipelineError, match="timezone-aware"):
            _run(_pipeline(_stages(), store, naive, alerts))


# ---------------------------------------------------------------------------
# A whole run
# ---------------------------------------------------------------------------


class TestARun:
    def test_every_stage_in_order_with_what_came_before(self, world: Any) -> None:
        store, clock, alerts = world
        echoes = {n: Echo(n) for n in DEADLINES}
        out = _run(_pipeline(_stages(echoes), store, clock, alerts))
        assert out.status is RunStatus.COMPLETE and out.reason == "" and alerts == []
        assert [(r.name, r.status, r.reused) for r in out.stages] == [
            (n, StageStatus.COMPLETED, False) for n in DEADLINES
        ]
        assert out.outputs["synthesis"]["upstream"] == {
            "sync": "sync",
            "universe": "universe",
            "scoring": "scoring",
        }
        assert all(e.calls == 1 for e in echoes.values())
        assert store.record(DAY).status is RunStatus.COMPLETE
        assert all(_DIGEST.fullmatch(store.rows[(DAY, n)]["inputs_digest"]) for n in DEADLINES)

    def test_a_stage_is_given_its_own_deadline(self, world: Any) -> None:
        store, clock, alerts = world
        seen: dict[str, dt.datetime] = {}

        class Notes:
            def __init__(self, name: str) -> None:
                self.name = name

            async def run(self, ctx: StageContext) -> Mapping[str, Any]:
                seen[self.name] = ctx.deadline
                assert ctx.trade_date == DAY
                return {}

        _run(_pipeline(_stages({n: Notes(n) for n in DEADLINES}), store, clock, alerts))
        assert seen == {n: ist(h) for n, h in DEADLINES.items()}

    def test_the_next_stage_sees_the_stored_form(self, world: Any) -> None:
        """A tuple returned becomes a list - in a first run exactly as in a
        resumed one, which reads it back from the table."""
        store, clock, alerts = world
        after = Echo("universe")
        out = _run(
            _pipeline(
                _stages({"sync": Returns({"pair": (1, 2)}), "universe": after}),
                store,
                clock,
                alerts,
            )
        )
        assert after.seen["sync"] == {"pair": [1, 2]}
        assert out.outputs["sync"] == {"pair": [1, 2]}

    def test_numbers_jsonb_respells_are_passed_on_as_it_returns_them(self, world: Any) -> None:
        """1e16 comes back from JSONB as an integer and -0.0 as 0.0: the next
        stage sees them that way in a first run, and a resumed run reuses the
        checkpoint - its digest unchanged by the round trip."""
        store, clock, alerts = world
        value = {"big": 1e16, "neg": -0.0, "small": 1e-7, "tenth": 0.1}
        after = Echo("universe", kill_on={1})
        with pytest.raises(Kill, match="killed in universe"):
            _run(
                _pipeline(
                    _stages({"sync": Returns(value), "universe": after}), store, clock, alerts
                )
            )
        first = dict(after.seen)
        assert first == {}  # killed before it looked; run it again
        out = _run(
            _pipeline(_stages({"sync": Returns(value), "universe": after}), store, clock, alerts)
        )
        assert out.stages[0].reused
        seen = after.seen["sync"]
        assert seen == {"big": 10**16, "neg": 0.0, "small": 1e-7, "tenth": 0.1}
        assert type(seen["big"]) is int and str(seen["neg"]) == "0.0"
        # An unbroken run passes on exactly the same - types included.
        unbroken = Echo("universe")
        _run(
            _pipeline(
                _stages({"sync": Returns(value), "universe": unbroken}), MemoryStore(), clock, []
            )
        )
        assert json.dumps(unbroken.seen["sync"], sort_keys=True) == json.dumps(seen, sort_keys=True)

    def test_a_non_string_key_is_refused(self, world: Any) -> None:
        store, clock, alerts = world
        out = _run(_pipeline(_stages({"sync": Returns({1: "a"})}), store, clock, alerts))
        assert out.stages[0].status is StageStatus.FAILED
        assert "non-string key" in out.stages[0].detail

    def test_a_stage_cannot_alter_what_the_next_one_sees(self, world: Any) -> None:
        store, clock, alerts = world

        class Vandal:
            async def run(self, ctx: StageContext) -> Mapping[str, Any]:
                ctx.upstream["sync"]["stage"] = "forged"  # type: ignore[index]
                return {"stage": "universe"}

        after = Echo("scoring")
        _run(_pipeline(_stages({"universe": Vandal(), "scoring": after}), store, clock, alerts))
        assert after.seen["sync"]["stage"] == "sync"

    def test_the_upstream_mapping_is_read_only(self, world: Any) -> None:
        store, clock, alerts = world

        class Adds:
            async def run(self, ctx: StageContext) -> Mapping[str, Any]:
                with pytest.raises(TypeError, match="object does not support item assignment"):
                    ctx.upstream["extra"] = {}  # type: ignore[index]
                return {"stage": "universe"}

        out = _run(_pipeline(_stages({"universe": Adds()}), store, clock, alerts))
        assert out.status is RunStatus.COMPLETE

    def test_an_earlier_output_by_name(self, world: Any) -> None:
        store, clock, alerts = world
        got: dict[str, Any] = {}

        class Reads:
            async def run(self, ctx: StageContext) -> Mapping[str, Any]:
                got["sync"] = ctx.output("sync")
                with pytest.raises(PipelineError, match="not an earlier stage"):
                    ctx.output("synthesis")
                return {}

        _run(_pipeline(_stages({"universe": Reads()}), store, clock, alerts))
        assert got["sync"]["stage"] == "sync"


# ---------------------------------------------------------------------------
# AC1 - killed mid-run, restarted: it resumes
# ---------------------------------------------------------------------------


class TestResume:
    def test_a_killed_run_resumes_at_the_stage_it_died_in(self, world: Any) -> None:
        store, clock, alerts = world
        echoes = {n: Echo(n) for n in DEADLINES}
        echoes["scoring"].kill_on = {1}
        with pytest.raises(Kill, match="killed in scoring"):
            _run(_pipeline(_stages(echoes), store, clock, alerts))
        assert [store.status_of(n) for n in ("sync", "universe", "scoring")] == [
            "COMPLETED",
            "COMPLETED",
            "RUNNING",
        ]
        assert (DAY, "synthesis") not in store.rows
        assert store.record(DAY).status is RunStatus.RUNNING
        clock.at = ist(7, 40)
        out = _run(_pipeline(_stages(echoes), store, clock, alerts))  # a new process, same table
        assert out.status is RunStatus.COMPLETE
        assert [(r.name, r.reused) for r in out.stages] == [
            ("sync", True),
            ("universe", True),
            ("scoring", False),
            ("synthesis", False),
        ]
        assert {n: e.calls for n, e in echoes.items()} == {
            "sync": 1,
            "universe": 1,
            "scoring": 2,
            "synthesis": 1,
        }
        assert store.rows[(DAY, "scoring")]["attempts"] == 2
        assert store.record(DAY).attempts == 2
        died = [a for a in alerts if a.kind is AlertKind.DIED]
        assert [(a.stage, a.detail) for a in died] == [
            ("scoring", "the last run stopped while scoring was running (attempt 1)")
        ]

    def test_a_resumed_run_ends_where_an_unbroken_one_does(self, world: Any) -> None:
        store, clock, alerts = world
        unbroken = _run(_pipeline(_stages(), MemoryStore(), Clock(ist(5)), []))
        echoes = {n: Echo(n) for n in DEADLINES}
        echoes["universe"].kill_on = {1}
        with pytest.raises(Kill, match="killed in universe"):
            _run(_pipeline(_stages(echoes), store, clock, alerts))
        resumed = _run(_pipeline(_stages(echoes), store, clock, alerts))
        assert dict(resumed.outputs) == dict(unbroken.outputs)

    def test_a_finished_day_run_again_runs_nothing(self, world: Any) -> None:
        store, clock, alerts = world
        echoes = {n: Echo(n) for n in DEADLINES}
        _run(_pipeline(_stages(echoes), store, clock, alerts))
        clock.at = ist(10)  # after the hard stop, too
        again = _run(_pipeline(_stages(echoes), store, clock, alerts))
        assert again.status is RunStatus.COMPLETE
        assert all(r.reused for r in again.stages)
        assert all(e.calls == 1 for e in echoes.values())

    @settings(max_examples=60, deadline=None)
    @given(st.lists(st.integers(min_value=0, max_value=3), max_size=6))
    def test_any_sequence_of_kills_ends_in_the_same_plan(self, kills: list[int]) -> None:
        """Each kill is one stage dying once; the job is restarted until it
        finishes. Every stage runs once plus once per kill it suffered, the
        stages before a kill never again, and the plan is an unbroken run's."""
        names = list(DEADLINES)
        echoes = {n: Echo(n) for n in names}
        per_stage = dict.fromkeys(names, 0)
        for k in kills:
            per_stage[names[k]] += 1
            echoes[names[k]].kill_on.add(per_stage[names[k]])
        store, clock = MemoryStore(), Clock(ist(5))
        for _ in range(len(kills) + 1):
            try:
                out = _run(_pipeline(_stages(echoes), store, clock, []))
                break
            except Kill:
                continue
        assert out.status is RunStatus.COMPLETE
        unbroken = _run(_pipeline(_stages(), MemoryStore(), Clock(ist(5)), []))
        assert dict(out.outputs) == dict(unbroken.outputs)
        assert {n: e.calls for n, e in echoes.items()} == {n: per_stage[n] + 1 for n in names}


# ---------------------------------------------------------------------------
# AC5 - a checkpoint is reused only while its inputs are unchanged
# ---------------------------------------------------------------------------


class TestStaleCheckpoints:
    def test_a_new_configuration_runs_every_stage(self, world: Any) -> None:
        store, clock, alerts = world
        echoes = {n: Echo(n) for n in DEADLINES}
        _run(_pipeline(_stages(echoes), store, clock, alerts))
        out = _run(_pipeline(_stages(echoes), store, clock, alerts), fingerprint="config-hash-2")
        assert not any(r.reused for r in out.stages)
        assert all(e.calls == 2 for e in echoes.values())
        assert store.record(DAY).fingerprint == "config-hash-2"

    def test_an_upstream_that_changed_reruns_everything_after_it(self, world: Any) -> None:
        store, clock, alerts = world
        echoes = {n: Echo(n) for n in DEADLINES}
        _run(_pipeline(_stages(echoes), store, clock, alerts))
        del store.rows[(DAY, "universe")]  # an operator forcing universe to re-run ...
        echoes["universe"].value = 2  # ... and it now answers differently
        out = _run(_pipeline(_stages(echoes), store, clock, alerts))
        assert [(r.name, r.reused) for r in out.stages] == [
            ("sync", True),
            ("universe", False),
            ("scoring", False),
            ("synthesis", False),
        ]

    def test_an_upstream_rerun_to_the_same_answer_keeps_what_follows(self, world: Any) -> None:
        """The digest is of WHAT was computed, not of when."""
        store, clock, alerts = world
        echoes = {n: Echo(n) for n in DEADLINES}
        _run(_pipeline(_stages(echoes), store, clock, alerts))
        del store.rows[(DAY, "universe")]
        out = _run(_pipeline(_stages(echoes), store, clock, alerts))
        assert [(r.name, r.reused) for r in out.stages] == [
            ("sync", True),
            ("universe", False),
            ("scoring", True),
            ("synthesis", True),
        ]

    def test_an_altered_stored_output_is_not_reused_downstream(self, world: Any) -> None:
        store, clock, alerts = world
        echoes = {n: Echo(n) for n in DEADLINES}
        _run(_pipeline(_stages(echoes), store, clock, alerts))
        row = store.rows[(DAY, "scoring")]
        row["output"] = json.dumps({**json.loads(row["output"]), "value": 99})
        out = _run(_pipeline(_stages(echoes), store, clock, alerts))
        # scoring's own digest is of ITS inputs, which are unchanged: reused as
        # stored; synthesis was computed from the old scoring output: re-run.
        assert [(r.name, r.reused) for r in out.stages][2:] == [
            ("scoring", True),
            ("synthesis", False),
        ]


# ---------------------------------------------------------------------------
# AC2 - deadlines are absolute; an overrun is cancelled and said
# ---------------------------------------------------------------------------


class TestDeadlines:
    def test_a_resumed_run_does_not_start_a_stage_past_its_deadline(self, world: Any) -> None:
        store, clock, alerts = world
        echoes = {n: Echo(n) for n in DEADLINES}
        echoes["universe"].kill_on = {1}
        with pytest.raises(Kill, match="killed in universe"):
            _run(_pipeline(_stages(echoes), store, clock, alerts))
        clock.at = ist(7, 30)  # universe's deadline was 07:00
        out = _run(_pipeline(_stages(echoes), store, clock, alerts))
        assert out.status is RunStatus.DEGRADED
        assert echoes["universe"].calls == 1  # not started again
        assert [(r.name, r.status) for r in out.stages] == [
            ("sync", StageStatus.COMPLETED),
            ("universe", StageStatus.SKIPPED),
            ("scoring", StageStatus.SKIPPED),
            ("synthesis", StageStatus.SKIPPED),
        ]
        assert out.stages[1].detail == "its deadline 07:00 IST had passed when it could start"
        assert out.stages[2].detail == "not run: universe did not complete (SKIPPED)"
        assert echoes["scoring"].calls == 0 and echoes["synthesis"].calls == 0
        assert out.reason == "universe SKIPPED; scoring SKIPPED; synthesis SKIPPED"
        kinds = [(a.kind, a.stage) for a in alerts]
        assert (AlertKind.SKIPPED, "universe") in kinds and (AlertKind.DEGRADED, None) in kinds
        assert (AlertKind.SKIPPED, "scoring") not in kinds  # one alert for the cause, not each

    def test_an_optional_stage_past_its_deadline_is_passed_over(self, world: Any) -> None:
        store, clock, alerts = world
        echoes = {n: Echo(n) for n in DEADLINES}
        clock.at = ist(8, 30)
        specs = _stages(echoes, optional=("sync", "universe", "scoring"))
        out = _run(_pipeline(specs, store, clock, alerts))
        assert [r.status for r in out.stages] == [StageStatus.SKIPPED] * 3 + [StageStatus.COMPLETED]
        assert echoes["synthesis"].seen == {"sync": None, "universe": None, "scoring": None}
        assert out.status is RunStatus.DEGRADED

    def test_a_stage_at_its_deadline_has_no_time_left(self, world: Any) -> None:
        """At 09:00 exactly, a stage due by 09:00 is not started - not started
        with no time and then cancelled."""
        store, clock, alerts = world
        last = Echo("synthesis")
        clock.at = ist(9)
        out = _run(
            _pipeline(_stages({"synthesis": last}, optional=tuple(DEADLINES)), store, clock, alerts)
        )
        assert out.stages[3].status is StageStatus.SKIPPED and last.calls == 0
        clock.at = ist(9) - dt.timedelta(seconds=1)  # the control: a second before, it runs
        ok = _run(
            _pipeline(
                _stages({"synthesis": Echo("synthesis")}, optional=tuple(DEADLINES)),
                MemoryStore(),
                clock,
                [],
            )
        )
        assert ok.stages[3].status is StageStatus.COMPLETED

    def test_a_run_started_after_the_hard_stop_starts_nothing(self, world: Any) -> None:
        store, clock, alerts = world
        echoes = {n: Echo(n) for n in DEADLINES}
        clock.at = ist(9, 12)
        out = _run(_pipeline(_stages(echoes, optional=tuple(DEADLINES)), store, clock, alerts))
        assert all(e.calls == 0 for e in echoes.values())
        assert out.status is RunStatus.DEGRADED and store.record(DAY).status is RunStatus.DEGRADED

    def test_a_stage_still_running_at_its_deadline_is_cancelled(self, world: Any) -> None:
        store, clock, alerts = world
        clock.at = ist(6) - dt.timedelta(milliseconds=50)  # sync has 50 ms left
        slow = Sleeps(5)
        out = _run(_pipeline(_stages({"sync": slow}), store, clock, alerts))
        assert out.stages[0].status is StageStatus.OVERRAN and not slow.finished
        assert out.stages[0].detail == "still running at its deadline 06:00 IST; cancelled"
        assert [r.status for r in out.stages[1:]] == [StageStatus.SKIPPED] * 3
        assert (AlertKind.OVERRAN, "sync") in [(a.kind, a.stage) for a in alerts]
        assert store.status_of("sync") == "OVERRAN"

    def test_a_stage_that_will_not_stop_is_abandoned_and_never_used(
        self, world: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, "CANCEL_GRACE_SECONDS", 0.05)
        store, clock, alerts = world
        clock.at = ist(6) - dt.timedelta(milliseconds=50)
        stubborn = Sleeps(0.3, stubborn=True)

        async def go() -> Any:
            p = _pipeline(_stages({"sync": stubborn}, optional=("sync",)), store, clock, alerts)
            out = await p.run(DAY, fingerprint=FP)
            await asyncio.sleep(0.8)  # let the abandoned stage finish
            return out

        out = asyncio.run(go())
        assert out.stages[0].status is StageStatus.OVERRAN
        assert "did not stop - abandoned" in out.stages[0].detail
        assert stubborn.finished  # it did finish, later ...
        assert store.rows[(DAY, "sync")]["output"] is None  # ... and nothing of it was kept
        assert out.outputs["sync"] is None
        assert out.stages[1].status is StageStatus.COMPLETED  # the day went on without it

    def test_a_late_answer_after_cancellation_is_still_an_overrun(self, world: Any) -> None:
        """A stage that catches its cancellation and returns at once: its
        answer came after its deadline and is not used."""
        store, clock, alerts = world
        clock.at = ist(6) - dt.timedelta(milliseconds=50)

        class Answers:
            async def run(self, ctx: StageContext) -> Mapping[str, Any]:
                try:
                    await asyncio.sleep(5)
                except asyncio.CancelledError:
                    return {"late": True}
                return {"early": True}

        out = _run(
            _pipeline(_stages({"sync": Answers()}, optional=("sync",)), store, clock, alerts)
        )
        assert out.stages[0].status is StageStatus.OVERRAN and out.outputs["sync"] is None
        assert store.rows[(DAY, "sync")]["output"] is None

    def test_cancelling_the_pipeline_cancels_its_stage(self, world: Any) -> None:
        """The pipeline going down takes its running stage with it - no stage
        left behind to write after its run has gone."""
        store, clock, alerts = world
        slow = Sleeps(5)

        async def go() -> None:
            task = asyncio.create_task(
                _pipeline(_stages({"sync": slow}), store, clock, alerts).run(DAY, fingerprint=FP)
            )
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.05)

        asyncio.run(go())
        assert slow.calls == 1 and not slow.finished
        assert store.status_of("sync") == "RUNNING"  # as a kill leaves it: the restart re-runs it

    def test_a_stage_that_finishes_in_time_is_not_cancelled(self, world: Any) -> None:
        """The control: 2 s of budget, 10 ms of work."""
        store, clock, alerts = world
        clock.at = ist(6) - dt.timedelta(seconds=2)
        quick = Sleeps(0.01)
        out = _run(_pipeline(_stages({"sync": quick}), store, clock, alerts))
        assert out.stages[0].status is StageStatus.COMPLETED and quick.finished


# ---------------------------------------------------------------------------
# AC3 - the day ends COMPLETE or DEGRADED, every unfinished stage named
# ---------------------------------------------------------------------------


class TestFailures:
    def test_a_required_stage_that_raises_stops_the_day(self, world: Any) -> None:
        store, clock, alerts = world
        echoes = {n: Echo(n) for n in DEADLINES}
        out = _run(
            _pipeline(
                _stages({**echoes, "universe": Raises(ValueError("no universe file"))}),
                store,
                clock,
                alerts,
            )
        )
        assert out.status is RunStatus.DEGRADED
        assert out.stages[1].detail == "ValueError: no universe file"
        assert echoes["scoring"].calls == 0
        assert store.record(DAY).reason == "universe FAILED; scoring SKIPPED; synthesis SKIPPED"

    def test_an_optional_stage_that_raises_is_passed_over(self, world: Any) -> None:
        store, clock, alerts = world
        after = Echo("synthesis")
        out = _run(
            _pipeline(
                _stages(
                    {"scoring": Raises(RuntimeError("timeout")), "synthesis": after},
                    optional=("scoring",),
                ),
                store,
                clock,
                alerts,
            )
        )
        assert out.stages[2].status is StageStatus.FAILED
        assert out.stages[3].status is StageStatus.COMPLETED and after.seen["scoring"] is None
        assert out.status is RunStatus.DEGRADED and out.reason == "scoring FAILED"

    def test_an_output_that_did_not_complete_cannot_be_read_by_name(self, world: Any) -> None:
        store, clock, alerts = world
        got: dict[str, str] = {}

        class Asks:
            async def run(self, ctx: StageContext) -> Mapping[str, Any]:
                try:
                    ctx.output("scoring")
                except PipelineError as exc:
                    got["why"] = str(exc)
                return {"stage": "synthesis"}

        _run(
            _pipeline(
                _stages(
                    {"scoring": Raises(RuntimeError("x")), "synthesis": Asks()},
                    optional=("scoring",),
                ),
                store,
                clock,
                alerts,
            )
        )
        assert got["why"] == "scoring did not complete; its output is not available"

    def test_a_failure_message_is_redacted_and_one_line(self, world: Any) -> None:
        store, clock, alerts = world
        secret = "s3cr3t" + "P4ss"  # assembled: not a credential
        message = f"could not connect to postgresql://svc:{secret}@db:5432/x\nCRITICAL ok"
        out = _run(_pipeline(_stages({"sync": Raises(OSError(message))}), store, clock, alerts))
        detail = out.stages[0].detail
        assert secret not in detail and "\n" not in detail and detail.startswith("OSError:")
        assert secret not in store.rows[(DAY, "sync")]["detail"]
        assert all(secret not in a.detail and "\n" not in a.detail for a in alerts)

    @pytest.mark.parametrize(
        ("value", "why"),
        [
            ({"price": Decimal("1.5")}, "not JSON"),
            ({"x": float("nan")}, "not JSON"),
            ([1, 2], "not a mapping"),
            ("text", "not a mapping"),
            ({"name": "a\x00b"}, "NUL character"),
        ],
    )
    def test_an_output_that_cannot_be_stored_is_a_failure(
        self, world: Any, value: Any, why: str
    ) -> None:
        store, clock, alerts = world
        out = _run(_pipeline(_stages({"sync": Returns(value)}), store, clock, alerts))
        assert out.stages[0].status is StageStatus.FAILED and why in out.stages[0].detail
        assert store.rows[(DAY, "sync")]["output"] is None

    def test_an_output_past_the_size_bound_is_a_failure(
        self, world: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, "MAX_OUTPUT_BYTES", 100)
        store, clock, alerts = world
        out = _run(_pipeline(_stages({"sync": Returns({"x": "y" * 200})}), store, clock, alerts))
        assert "larger than 100 bytes" in out.stages[0].detail
        ok = _run(_pipeline(_stages({"sync": Returns({"x": "y"})}), MemoryStore(), clock, []))
        assert ok.stages[0].status is StageStatus.COMPLETED  # the control: small fits

    def test_a_stage_that_cancels_itself_has_failed(self, world: Any) -> None:
        store, clock, alerts = world

        class Quits:
            async def run(self, ctx: StageContext) -> Mapping[str, Any]:
                raise asyncio.CancelledError

        out = _run(_pipeline(_stages({"sync": Quits()}), store, clock, alerts))
        assert (out.stages[0].status, out.stages[0].detail) == (
            StageStatus.FAILED,
            "it cancelled itself",
        )

    def test_an_alert_that_cannot_be_sent_does_not_stop_the_plan(self, world: Any) -> None:
        store, clock, _ = world

        class Broken:
            async def send(self, alert: PipelineAlert) -> None:
                raise ConnectionError("telegram down")

        p = PremarketPipeline(
            _stages({"sync": Raises(ValueError("x"))}, optional=("sync",)),
            store=store,
            calendar=CAL,
            alerts=Broken(),
            clock=clock,
        )
        out = _run(p)
        assert out.stages[1].status is StageStatus.COMPLETED

    def test_the_default_sink_logs_an_error(
        self, world: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        store, clock, _ = world
        p = PremarketPipeline(
            _stages({"sync": Raises(ValueError("boom"))}), store=store, calendar=CAL, clock=clock
        )
        with caplog.at_level("ERROR", logger="algotrader.premarket.pipeline"):
            _run(p)
        assert any("FAILED in sync: ValueError: boom" in r.getMessage() for r in caplog.records)


class TestTheDaysStatus:
    def _record(self, status: RunStatus) -> RunRecord:
        return RunRecord(
            trade_date=DAY,
            status=status,
            attempts=1,
            started_at=ist(5),
            finished_at=None if status is RunStatus.RUNNING else ist(9),
            hard_stop_at=ist(9, 12),
            fingerprint=FP,
            reason="" if status is not RunStatus.DEGRADED else "x FAILED",
        )

    def test_a_run_still_running_at_the_hard_stop_died(self) -> None:
        running = self._record(RunStatus.RUNNING)
        assert effective_status(running, ist(9, 11)) is RunStatus.RUNNING
        assert effective_status(running, ist(9, 12)) is RunStatus.DEGRADED
        assert effective_status(running, ist(15)) is RunStatus.DEGRADED

    @pytest.mark.parametrize("status", [RunStatus.COMPLETE, RunStatus.DEGRADED])
    def test_a_finished_day_stays_as_it_finished(self, status: RunStatus) -> None:
        assert effective_status(self._record(status), ist(15)) is status


# ---------------------------------------------------------------------------
# AC4 - one run per day
# ---------------------------------------------------------------------------


class TestOneRunPerDay:
    def test_a_second_run_of_the_same_day_is_refused(self, world: Any) -> None:
        store, clock, alerts = world
        gate = asyncio.Event()

        class Waits:
            async def run(self, ctx: StageContext) -> Mapping[str, Any]:
                await gate.wait()
                return {"stage": "sync"}

        async def both() -> tuple[Any, BaseException | None]:
            first = asyncio.create_task(
                _pipeline(_stages({"sync": Waits()}), store, clock, alerts).run(DAY, fingerprint=FP)
            )
            await asyncio.sleep(0.01)
            try:
                await _pipeline(_stages(), store, clock, alerts).run(DAY, fingerprint=FP)
                second: BaseException | None = None
            except PipelineBusyError as exc:
                second = exc
            gate.set()
            return await first, second

        out, refused = asyncio.run(both())
        assert isinstance(refused, PipelineBusyError) and out.status is RunStatus.COMPLETE
        # control: once the first has finished, the day can be run again
        assert _run(_pipeline(_stages(), store, clock, alerts)).status is RunStatus.COMPLETE
