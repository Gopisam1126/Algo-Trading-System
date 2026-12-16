"""The pre-market pipeline's record of each day and each stage (E11-S01).

``premarket_run`` holds one row per trade date and ``premarket_checkpoint`` one
row per stage of it (migration ``c7f2a9e41b58``). Every write is its own
committed transaction: a checkpoint must be durable the moment its stage
completes, not when the run ends, or a crash loses exactly the work the table
exists to keep.

**One run per day at a time.** :meth:`PremarketRunRepository.lock` takes a
SESSION-level advisory lock on a connection of its own, in autocommit, held
for the whole run: a second run for the same day is refused
(:class:`PipelineBusyError`) while the first lives, and a run that dies takes
its connection - and so the lock - with it. Not a transaction-level lock: the
run lasts hours, and an idle-in-transaction connection held that long holds
back vacuum for the whole database. Not a Redis lock with a TTL: a TTL either
expires under a long stage or outlives a dead run.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from algotrader.common.db.engine import create_session_factory, read_only, unit_of_work
from algotrader.common.db.models import PremarketCheckpoint, PremarketRun
from algotrader.common.text import one_safe_line

__all__ = [
    "Checkpoint",
    "PipelineBusyError",
    "PremarketRunRepository",
    "RunRecord",
    "RunStatus",
    "StageStatus",
]

#: The advisory lock's key: a namespace for this lock, and the trade date.
_TRY_LOCK: Final = "SELECT pg_try_advisory_lock(hashtext('premarket_pipeline'), :day)"
_UNLOCK: Final = "SELECT pg_advisory_unlock(hashtext('premarket_pipeline'), :day)"


class StageStatus(StrEnum):
    RUNNING = "RUNNING"  # started and not finished - a crash leaves this
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"  # raised
    OVERRAN = "OVERRAN"  # passed its deadline and was cancelled
    SKIPPED = (
        "SKIPPED"  # never started: its deadline had passed, or a required stage before it failed
    )


class RunStatus(StrEnum):
    RUNNING = "RUNNING"
    COMPLETE = "COMPLETE"
    DEGRADED = "DEGRADED"


class PipelineBusyError(RuntimeError):
    """Another run holds this trade date."""

    def __init__(self, message: str) -> None:
        super().__init__(one_safe_line(message))


@dataclass(frozen=True)
class Checkpoint:
    stage: str
    status: StageStatus
    #: The stage's output as stored; ``None`` unless COMPLETED.
    output: Mapping[str, Any] | None
    #: The digest of the inputs the output was computed from.
    inputs_digest: str | None
    attempts: int
    started_at: dt.datetime | None
    finished_at: dt.datetime | None
    deadline_at: dt.datetime
    detail: str


@dataclass(frozen=True)
class RunRecord:
    trade_date: dt.date
    status: RunStatus
    attempts: int
    started_at: dt.datetime
    finished_at: dt.datetime | None
    hard_stop_at: dt.datetime
    fingerprint: str
    reason: str


class PremarketRunRepository:
    """The Postgres checkpoint store. It opens its own sessions (one committed
    transaction per write) and, for :meth:`lock`, its own connection."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine
        self._factory = create_session_factory(engine)

    @asynccontextmanager
    async def lock(self, trade_date: dt.date) -> AsyncIterator[None]:
        """Hold the day for one run, or raise :class:`PipelineBusyError`."""
        params = {"day": trade_date.toordinal()}
        conn = await self._engine.connect()
        try:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            if not await conn.scalar(text(_TRY_LOCK), params):
                raise PipelineBusyError(
                    f"another pre-market run holds {trade_date.isoformat()}; refusing a second"
                )
            try:
                yield
            finally:
                try:
                    released = bool(await conn.scalar(text(_UNLOCK), params))
                except Exception:
                    released = False
                if not released:
                    # Never hand the pool a connection that may hold the lock.
                    await conn.invalidate()
        finally:
            await conn.close()

    async def begin(
        self,
        trade_date: dt.date,
        *,
        at: dt.datetime,
        hard_stop_at: dt.datetime,
        fingerprint: str,
    ) -> dict[str, Checkpoint]:
        """Mark the day RUNNING (another attempt) and return its checkpoints."""
        stmt = pg_insert(PremarketRun).values(
            trade_date=trade_date,
            status=RunStatus.RUNNING.value,
            attempts=1,
            started_at=at,
            finished_at=None,
            hard_stop_at=hard_stop_at,
            fingerprint=fingerprint,
            reason="",
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[PremarketRun.trade_date],
            set_={
                "status": RunStatus.RUNNING.value,
                "attempts": PremarketRun.attempts + 1,
                "started_at": stmt.excluded.started_at,
                "finished_at": None,
                "hard_stop_at": stmt.excluded.hard_stop_at,
                "fingerprint": stmt.excluded.fingerprint,
                "reason": "",
            },
        )
        async with unit_of_work(self._factory) as session:
            await session.execute(stmt)
        return await self.checkpoints(trade_date)

    async def checkpoints(self, trade_date: dt.date) -> dict[str, Checkpoint]:
        async with read_only(self._factory) as session:
            rows = (
                await session.scalars(
                    select(PremarketCheckpoint).where(PremarketCheckpoint.trade_date == trade_date)
                )
            ).all()
            # Read inside the session: its rollback expires every attribute.
            return {
                r.stage: Checkpoint(
                    stage=r.stage,
                    status=StageStatus(r.status),
                    output=r.output,
                    inputs_digest=r.inputs_digest,
                    attempts=r.attempts,
                    started_at=r.started_at,
                    finished_at=r.finished_at,
                    deadline_at=r.deadline_at,
                    detail=r.detail,
                )
                for r in rows
            }

    async def latest_output(self, stage: str, *, before: dt.date) -> tuple[dt.date, Any] | None:
        """The most recent COMPLETED output of ``stage`` for a trade date before
        ``before``, with that date - the universe stage's "yesterday's list",
        which is the last one built, not the calendar's previous session: a
        morning the pipeline did not run must not switch the comparison off.
        The output is as stored; the stage that reads it judges its shape."""
        async with read_only(self._factory) as session:
            row = (
                await session.execute(
                    select(PremarketCheckpoint.trade_date, PremarketCheckpoint.output)
                    .where(
                        PremarketCheckpoint.stage == stage,
                        PremarketCheckpoint.trade_date < before,
                        PremarketCheckpoint.status == StageStatus.COMPLETED.value,
                    )
                    .order_by(PremarketCheckpoint.trade_date.desc())
                    .limit(1)
                )
            ).first()
        return None if row is None else (row[0], row[1])

    async def start_stage(
        self, trade_date: dt.date, stage: str, *, at: dt.datetime, deadline_at: dt.datetime
    ) -> None:
        """The stage is about to run: RUNNING, one more attempt, any old output gone."""
        stmt = pg_insert(PremarketCheckpoint).values(
            trade_date=trade_date,
            stage=stage,
            status=StageStatus.RUNNING.value,
            output=None,
            inputs_digest=None,
            attempts=1,
            started_at=at,
            finished_at=None,
            deadline_at=deadline_at,
            detail="",
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[PremarketCheckpoint.trade_date, PremarketCheckpoint.stage],
            set_={
                "status": StageStatus.RUNNING.value,
                "output": None,
                "inputs_digest": None,
                "attempts": PremarketCheckpoint.attempts + 1,
                "started_at": stmt.excluded.started_at,
                "finished_at": None,
                "deadline_at": stmt.excluded.deadline_at,
                "detail": "",
            },
        )
        async with unit_of_work(self._factory) as session:
            await session.execute(stmt)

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
        """The stage's end: COMPLETED with its output, or why not.

        A stage that RAN is finished by an UPDATE of the row :meth:`start_stage`
        wrote - never an upsert: PostgreSQL checks an ``INSERT ... ON
        CONFLICT``'s PROPOSED row against the CHECK constraints before it
        looks for the conflict, and a proposed row with no start fails
        ``ran_was_started`` even where the real row has one (found by the
        integration test). Only a stage SKIPPED without ever starting is
        inserted, and it may be: a skipped row needs no start."""
        values: dict[str, Any] = {
            "status": status.value,
            "output": output,
            "inputs_digest": inputs_digest,
            "finished_at": at,
            "deadline_at": deadline_at,
            "detail": detail,
        }
        async with unit_of_work(self._factory) as session:
            if status is StageStatus.SKIPPED:
                stmt = pg_insert(PremarketCheckpoint).values(
                    trade_date=trade_date, stage=stage, attempts=0, started_at=None, **values
                )
                await session.execute(
                    stmt.on_conflict_do_update(
                        index_elements=[PremarketCheckpoint.trade_date, PremarketCheckpoint.stage],
                        set_={key: stmt.excluded[key] for key in values},
                    )
                )
                return
            finished = (
                await session.execute(
                    update(PremarketCheckpoint)
                    .where(
                        PremarketCheckpoint.trade_date == trade_date,
                        PremarketCheckpoint.stage == stage,
                    )
                    .values(**values)
                    .returning(PremarketCheckpoint.stage)
                )
            ).all()
            # Counted from RETURNING: rowcount is not to be trusted here.
            if len(finished) != 1:
                raise RuntimeError(
                    one_safe_line(
                        f"{stage} on {trade_date.isoformat()} cannot finish {status.value}: "
                        f"it never started"
                    )
                )

    async def finish_run(
        self, trade_date: dt.date, *, status: RunStatus, at: dt.datetime, reason: str
    ) -> None:
        async with unit_of_work(self._factory) as session:
            await session.execute(
                update(PremarketRun)
                .where(PremarketRun.trade_date == trade_date)
                .values(status=status.value, finished_at=at, reason=reason)
            )

    async def run_record(self, trade_date: dt.date) -> RunRecord | None:
        async with read_only(self._factory) as session:
            row = await session.get(PremarketRun, trade_date)
            if row is None:
                return None
            return RunRecord(
                trade_date=row.trade_date,
                status=RunStatus(row.status),
                attempts=row.attempts,
                started_at=row.started_at,
                finished_at=row.finished_at,
                hard_stop_at=row.hard_stop_at,
                fingerprint=row.fingerprint,
                reason=row.reason,
            )
