"""The pre-market pipeline: stages that checkpoint, resume, and keep the day's deadlines (E11-S01).

LOW_LEVEL_ARCHITECTURE.md 5.5: the day's plan is built by stages from 05:30 to
the plan lock at 09:12; "each stage checkpoints, so a failure resumes rather
than restarts", and "every stage has a deadline". This module is that frame:
:class:`PremarketPipeline` runs a list of :class:`StageSpec` for a trade date
through a checkpoint store (``common/db/premarket_runs.py``). The stages
themselves - data sync, universe, analysis, scoring, news, AI, gap, publish -
are E11-S02..S09's; the data sync (E11-S02) is ``premarket/data_sync.py``.

## The design record

**The decision.** Every stage's output is checkpointed the moment it
completes, as JSON, with a digest of what it was computed from: the
configuration's fingerprint and every earlier stage's output. A run - the
first, or one restarted after a crash - reuses a COMPLETED checkpoint only
while that digest still matches, and runs everything else in order. Deadlines
are ABSOLUTE times on the trade date (IST), none after the hard stop (09:12 -
construction refuses one): a resumed run inherits the clock, never a fresh
budget, so a job that died at 08:50 and restarts at 09:05 cannot start a stage
whose deadline has passed. A stage still running at its deadline is cancelled and recorded
OVERRAN. A REQUIRED stage that does not complete stops the run - nothing is
built on a missing input; an OPTIONAL one (the AI synthesis: "proceeds ... with
a score-only plan") is passed over, and the stages after it see it as absent.
The day ends COMPLETE (every stage completed) or DEGRADED (with every stage
that did not, named). One run holds a day at a time.

**The alternatives rejected.** Per-attempt time budgets - the restarted job
would get three fresh hours at 09:05 (the story's build concern). Reusing a
checkpoint because it exists - a stage re-run upstream, or a configuration
changed between attempts, would leave downstream outputs built from inputs
that are gone: a plan mixing two mornings. Handing the next stage the object
the stage returned - a resumed run would hand it the STORED form instead, so
the two paths could differ; every stage sees the stored form, always (a tuple
arrives as a list in both). Awaiting a cancelled stage until it stops - a
stage that swallows its cancellation would hold the day past the hard stop: it
gets ``CANCEL_GRACE_SECONDS``, and whatever it returns after its deadline is
never checkpointed.

**The failure it prevents.** Three hours recomputed with 25 minutes to the
open; a plan published late instead of a day flagged DEGRADED; a stage's
stale output feeding a plan; two runs of the same day writing over each
other; a late-returning stage's output reaching the plan after its deadline.

**What would make this wrong.** A stage with side effects that are not
idempotent: a run killed after the side effect and before its checkpoint runs
the stage again (at least once, never exactly once) - every stage must be
safe to repeat. An output larger than ``MAX_OUTPUT_BYTES`` belongs in its own
table, referenced from the checkpoint.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import itertools
import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final, Protocol

from algotrader.common.calendar import IST
from algotrader.common.db.premarket_runs import (
    Checkpoint,
    PipelineBusyError,
    RunRecord,
    RunStatus,
    StageStatus,
)
from algotrader.common.jsonb import as_jsonb_returns
from algotrader.common.logging import redact
from algotrader.common.text import one_safe_line

__all__ = [
    "CANCEL_GRACE_SECONDS",
    "HARD_STOP",
    "MAX_OUTPUT_BYTES",
    "AlertKind",
    "AlertSink",
    "CheckpointStore",
    "LoggingAlerts",
    "PipelineAlert",
    "PipelineBusyError",
    "PipelineError",
    "PipelineOutcome",
    "PremarketPipeline",
    "RunStatus",
    "Stage",
    "StageContext",
    "StageResult",
    "StageSpec",
    "StageStatus",
    "effective_status",
]

logger = logging.getLogger(__name__)

#: The plan lock (INDIA_FEATURES_AND_CONFIG.md's timeline): nothing runs after it.
HARD_STOP: Final = dt.time(9, 12)
#: A checkpoint's output, as canonical JSON, at most this many bytes.
MAX_OUTPUT_BYTES: Final = 16 * 1024 * 1024
#: How long a stage cancelled at its deadline has to stop before it is abandoned.
CANCEL_GRACE_SECONDS: Final = 5.0
_NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")


class PipelineError(ValueError):
    """A pipeline that cannot be built or run as given - refused, never guessed."""

    def __init__(self, message: str) -> None:
        super().__init__(one_safe_line(message))


@dataclass(frozen=True)
class StageContext:
    """What a stage is given: the day, its own deadline, and every earlier
    stage's output as stored - ``None`` for one that did not complete."""

    trade_date: dt.date
    deadline: dt.datetime
    upstream: Mapping[str, Mapping[str, Any] | None]

    def output(self, stage: str) -> Mapping[str, Any]:
        """An earlier stage's output; refused if it did not complete."""
        if stage not in self.upstream:
            raise PipelineError(f"{stage} is not an earlier stage")
        value = self.upstream[stage]
        if value is None:
            raise PipelineError(f"{stage} did not complete; its output is not available")
        return value


class Stage(Protocol):
    """One step of the morning. ``run`` returns a JSON-serialisable mapping
    (numbers you mean exactly, as strings), and must be SAFE TO REPEAT: a run
    killed after its side effects and before its checkpoint runs it again."""

    async def run(self, ctx: StageContext) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class StageSpec:
    #: ``[a-z][a-z0-9_]{0,31}`` - the checkpoint table's key.
    name: str
    #: IST, on the trade date: the stage must have FINISHED by then.
    deadline: dt.time
    stage: Stage
    #: A required stage that does not complete stops the run.
    required: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise PipelineError(f"a stage name is [a-z][a-z0-9_]{{0,31}}, not {self.name!r}")
        if not isinstance(self.deadline, dt.time) or self.deadline.tzinfo is not None:
            raise PipelineError(
                f"{self.name}: a deadline is a naive IST time, not {self.deadline!r}"
            )
        if not isinstance(self.required, bool):
            raise PipelineError(f"{self.name}: required is True or False")


class AlertKind(StrEnum):
    DIED = "DIED"  # the previous run stopped while this stage was running
    FAILED = "FAILED"
    OVERRAN = "OVERRAN"
    SKIPPED = "SKIPPED"  # its deadline had passed before it could start
    DEGRADED = "DEGRADED"  # the day ended without every stage completing
    #: Sent by a stage that COMPLETED with something the owner must look at
    #: (the universe's too-few survivors, refused sectors, a carried shift).
    ATTENTION = "ATTENTION"


@dataclass(frozen=True)
class PipelineAlert:
    trade_date: dt.date
    kind: AlertKind
    stage: str | None
    detail: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "detail", one_safe_line(self.detail))


class AlertSink(Protocol):
    async def send(self, alert: PipelineAlert) -> None: ...


class LoggingAlerts:
    """The default sink: an ERROR line each. The notifier (E19) delivers them
    to the owner; until it exists, the log is where an overrun is seen."""

    async def send(self, alert: PipelineAlert) -> None:
        logger.error(
            "pre-market %s %s%s: %s",
            alert.trade_date.isoformat(),
            alert.kind.value,
            f" in {alert.stage}" if alert.stage else "",
            alert.detail,
        )


class CheckpointStore(Protocol):
    """``common.db.premarket_runs.PremarketRunRepository`` is the real one."""

    def lock(self, trade_date: dt.date) -> Any: ...  # an async context manager

    async def begin(
        self, trade_date: dt.date, *, at: dt.datetime, hard_stop_at: dt.datetime, fingerprint: str
    ) -> dict[str, Checkpoint]: ...

    async def start_stage(
        self, trade_date: dt.date, stage: str, *, at: dt.datetime, deadline_at: dt.datetime
    ) -> None: ...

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
    ) -> None: ...

    async def finish_run(
        self, trade_date: dt.date, *, status: RunStatus, at: dt.datetime, reason: str
    ) -> None: ...


@dataclass(frozen=True)
class StageResult:
    name: str
    status: StageStatus
    #: True: its checkpoint was reused, the stage did not run this time.
    reused: bool
    detail: str = ""


@dataclass(frozen=True)
class PipelineOutcome:
    trade_date: dt.date
    status: RunStatus
    stages: tuple[StageResult, ...]
    #: Each stage that did not complete, named; empty when COMPLETE.
    reason: str
    #: Every stage's output as stored (``None``: it did not complete).
    outputs: Mapping[str, Mapping[str, Any] | None] = field(default_factory=dict)


def effective_status(record: RunRecord, now: dt.datetime) -> RunStatus:
    """A day still RUNNING at or after its hard stop is a run that died: it is
    DEGRADED, whatever the row says (a dead run cannot write its own end)."""
    if record.status is RunStatus.RUNNING and now >= record.hard_stop_at:
        return RunStatus.DEGRADED
    return record.status


def _canonical(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _stored_form(raw: object) -> tuple[str | None, str]:
    """(canonical JSON text, "") or (None, why it cannot be stored). The text
    is the output as JSONB will hand it back (``common.jsonb``): a resumed run
    reads exactly what an unbroken one passed on, and its digest matches."""
    if not isinstance(raw, Mapping):
        return None, f"returned {type(raw).__name__}, not a mapping"
    try:
        text = _canonical(as_jsonb_returns(dict(raw), "output"))
    except (TypeError, ValueError) as exc:  # a Decimal, a NaN, a non-string key ...
        return None, f"its output is not JSON: {exc}"
    if "\\u0000" in text:
        return None, "its output contains a NUL character, which JSONB cannot store"
    if len(text.encode("utf-8")) > MAX_OUTPUT_BYTES:
        return None, f"its output is larger than {MAX_OUTPUT_BYTES} bytes"
    return text, ""


def _digest(fingerprint: str, upstream: Sequence[tuple[str, str | None]]) -> str:
    """What a stage's output was computed from: the configuration and every
    earlier stage's stored output (``None``: it did not complete)."""
    parts = [[name, None if text is None else json.loads(text)] for name, text in upstream]
    return hashlib.sha256(
        _canonical({"fingerprint": fingerprint, "upstream": parts}).encode("utf-8")
    ).hexdigest()


def _clock() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class PremarketPipeline:
    """The morning's stages, in order, for one trade date at a time."""

    def __init__(
        self,
        stages: Sequence[StageSpec],
        *,
        store: CheckpointStore,
        calendar: Any,
        hard_stop: dt.time = HARD_STOP,
        alerts: AlertSink | None = None,
        clock: Callable[[], dt.datetime] = _clock,
    ) -> None:
        stages = tuple(stages)
        if not stages or not all(isinstance(s, StageSpec) for s in stages):
            raise PipelineError("a pipeline is one or more StageSpecs")
        names = [s.name for s in stages]
        if len(set(names)) != len(names):
            raise PipelineError(f"stage names must be unique: {names}")
        if not isinstance(hard_stop, dt.time) or hard_stop.tzinfo is not None:
            raise PipelineError(f"the hard stop is a naive IST time, not {hard_stop!r}")
        for earlier, later in itertools.pairwise(stages):
            if later.deadline < earlier.deadline:
                raise PipelineError(
                    f"{later.name}'s deadline {later.deadline} is before {earlier.name}'s "
                    f"{earlier.deadline}: it could never run"
                )
        if stages[-1].deadline > hard_stop:
            raise PipelineError(
                f"{stages[-1].name}'s deadline {stages[-1].deadline} is after the hard stop "
                f"{hard_stop}"
            )
        self._stages = stages
        self._store = store
        self._calendar = calendar
        self._hard_stop = hard_stop
        self._alerts: AlertSink = alerts if alerts is not None else LoggingAlerts()
        self._clock = clock
        #: Stages abandoned at their deadline that would not stop: kept alive
        #: here so they are not garbage-collected mid-flight, never awaited.
        self._abandoned: set[asyncio.Task[Any]] = set()

    def _now(self) -> dt.datetime:
        now = self._clock()
        if now.tzinfo is None:
            raise PipelineError("the clock must be timezone-aware")
        return now

    async def _alert(
        self, trade_date: dt.date, kind: AlertKind, stage: str | None, detail: str
    ) -> None:
        # An alert that cannot be sent must not stop the plan.
        try:
            await self._alerts.send(PipelineAlert(trade_date, kind, stage, detail))
        except Exception:
            logger.exception("a pre-market alert could not be sent (%s %s)", kind.value, stage)

    async def run(self, trade_date: dt.date, *, fingerprint: str) -> PipelineOutcome:
        """Run - or resume - the day. ``fingerprint`` identifies the
        configuration the plan is built from (its hash); a different one
        re-runs every stage."""
        if not isinstance(fingerprint, str) or not 1 <= len(fingerprint) <= 64:
            raise PipelineError("the fingerprint is 1 to 64 characters")
        if fingerprint != one_safe_line(fingerprint):
            raise PipelineError("the fingerprint is one line of printable text")
        if not self._calendar.is_trading_day(trade_date):
            raise PipelineError(f"{trade_date.isoformat()} is not a trading day: no plan to build")
        hard_stop_at = dt.datetime.combine(trade_date, self._hard_stop, tzinfo=IST)
        async with self._store.lock(trade_date):
            previous = await self._store.begin(
                trade_date, at=self._now(), hard_stop_at=hard_stop_at, fingerprint=fingerprint
            )
            for name, cp in previous.items():
                if cp.status is StageStatus.RUNNING:
                    await self._alert(
                        trade_date,
                        AlertKind.DIED,
                        name,
                        f"the last run stopped while {name} was running (attempt {cp.attempts})",
                    )
            return await self._run_stages(trade_date, fingerprint, previous)

    async def _run_stages(
        self,
        trade_date: dt.date,
        fingerprint: str,
        previous: Mapping[str, Checkpoint],
    ) -> PipelineOutcome:
        texts: list[tuple[str, str | None]] = []  # each earlier stage's stored output
        results: list[StageResult] = []
        stopped: str | None = None
        for spec in self._stages:
            # Never after the hard stop: construction refuses a deadline past it.
            deadline_at = dt.datetime.combine(trade_date, spec.deadline, tzinfo=IST)
            digest = _digest(fingerprint, texts)
            result, text = await self._one(
                trade_date, spec, deadline_at, digest, texts, previous.get(spec.name), stopped
            )
            results.append(result)
            texts.append((spec.name, text))
            if result.status is not StageStatus.COMPLETED and spec.required and stopped is None:
                stopped = f"{spec.name} did not complete ({result.status.value})"
        unfinished = [r for r in results if r.status is not StageStatus.COMPLETED]
        status = RunStatus.DEGRADED if unfinished else RunStatus.COMPLETE
        reason = "; ".join(f"{r.name} {r.status.value}" for r in unfinished)
        await self._store.finish_run(trade_date, status=status, at=self._now(), reason=reason)
        if unfinished:
            await self._alert(trade_date, AlertKind.DEGRADED, None, reason)
        return PipelineOutcome(
            trade_date=trade_date,
            status=status,
            stages=tuple(results),
            reason=reason,
            outputs=MappingProxyType(
                {name: None if t is None else json.loads(t) for name, t in texts}
            ),
        )

    async def _one(
        self,
        trade_date: dt.date,
        spec: StageSpec,
        deadline_at: dt.datetime,
        digest: str,
        upstream: Sequence[tuple[str, str | None]],
        checkpoint: Checkpoint | None,
        stopped: str | None,
    ) -> tuple[StageResult, str | None]:
        store, name = self._store, spec.name
        if (
            checkpoint is not None
            and checkpoint.status is StageStatus.COMPLETED
            and checkpoint.output is not None
            and checkpoint.inputs_digest == digest
        ):
            return StageResult(name, StageStatus.COMPLETED, reused=True), _canonical(
                dict(checkpoint.output)
            )
        if stopped is not None:
            detail = f"not run: {stopped}"
            await store.finish_stage(
                trade_date,
                name,
                status=StageStatus.SKIPPED,
                at=self._now(),
                deadline_at=deadline_at,
                detail=detail,
            )
            return StageResult(name, StageStatus.SKIPPED, reused=False, detail=detail), None
        now = self._now()
        if now >= deadline_at:
            when = f"{deadline_at.astimezone(IST):%H:%M} IST"
            detail = f"its deadline {when} had passed when it could start"
            await store.finish_stage(
                trade_date,
                name,
                status=StageStatus.SKIPPED,
                at=now,
                deadline_at=deadline_at,
                detail=detail,
            )
            await self._alert(trade_date, AlertKind.SKIPPED, name, detail)
            return StageResult(name, StageStatus.SKIPPED, reused=False, detail=detail), None
        await store.start_stage(trade_date, name, at=now, deadline_at=deadline_at)
        ctx = StageContext(
            trade_date=trade_date,
            deadline=deadline_at,
            # Each stage gets its own copy, parsed from the stored text: what a
            # resumed run would read from the table, and nothing it can alter
            # for the stages after it.
            upstream=MappingProxyType(
                {n: None if t is None else json.loads(t) for n, t in upstream}
            ),
        )
        status, text, detail = await self._execute(spec, ctx, (deadline_at - now).total_seconds())
        stored = None if text is None else json.loads(text)
        await store.finish_stage(
            trade_date,
            name,
            status=status,
            at=self._now(),
            deadline_at=deadline_at,
            output=stored,
            inputs_digest=digest if status is StageStatus.COMPLETED else None,
            detail=detail,
        )
        if status is not StageStatus.COMPLETED:
            kind = AlertKind.OVERRAN if status is StageStatus.OVERRAN else AlertKind.FAILED
            await self._alert(trade_date, kind, name, detail)
        return StageResult(name, status, reused=False, detail=detail), text

    async def _execute(
        self, spec: StageSpec, ctx: StageContext, seconds: float
    ) -> tuple[StageStatus, str | None, str]:
        task: asyncio.Task[Any] = asyncio.ensure_future(_call(spec.stage, ctx))
        try:
            done, _ = await asyncio.wait({task}, timeout=max(seconds, 0.0))
        except BaseException:
            task.cancel()  # the pipeline itself is going down: take the stage with it
            raise
        when = f"{ctx.deadline.astimezone(IST):%H:%M} IST"
        if task not in done:
            task.cancel()
            stopped, _ = await asyncio.wait({task}, timeout=CANCEL_GRACE_SECONDS)
            if task not in stopped:
                self._abandoned.add(task)
                task.add_done_callback(lambda t: _settle(self._abandoned, t))
                return (
                    StageStatus.OVERRAN,
                    None,
                    (
                        f"still running at its deadline {when}; cancelled, it did not stop - "
                        f"abandoned, and nothing it returns is used"
                    ),
                )
            if not task.cancelled():
                task.exception()  # retrieved: a late result is discarded, never logged as lost
            return StageStatus.OVERRAN, None, f"still running at its deadline {when}; cancelled"
        if task.cancelled():
            return StageStatus.FAILED, None, "it cancelled itself"
        exc = task.exception()
        if exc is not None:
            if not isinstance(exc, Exception):
                raise exc  # a kill, not a failure: leave the stage RUNNING for the restart
            # The message is the stage's own text and lands in the table and the
            # alert: redacted before it is cut (REC-003), one line.
            return StageStatus.FAILED, None, one_safe_line(redact(f"{type(exc).__name__}: {exc}"))
        text, why = _stored_form(task.result())
        if text is None:
            return StageStatus.FAILED, None, why
        return StageStatus.COMPLETED, text, ""


async def _call(stage: Stage, ctx: StageContext) -> Any:
    return await stage.run(ctx)


def _settle(abandoned: set[asyncio.Task[Any]], task: asyncio.Task[Any]) -> None:
    """An abandoned stage has finished: forget it, and retrieve its exception
    so asyncio does not report it as lost - its result is never used."""
    abandoned.discard(task)
    if not task.cancelled():
        task.exception()
