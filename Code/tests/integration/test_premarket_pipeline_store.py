"""E11-S01 against the real tables, as the services' login.

The unit tests prove the pipeline over a stand-in store that refuses what the
tables refuse. This proves the seams: the migration's constraints, the grants
the services' login actually has, JSONB handing outputs back in its own key
order (and a resumed run still recognising them), a NUL refused before the
table sees it, and the day lock - a session advisory lock - held across
connections and released by a connection that dies.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import psycopg
import pytest

from algotrader.common.calendar import IST, MarketCalendar, load_holidays_with_status
from algotrader.common.db import engine as db_engine
from algotrader.common.db.premarket_runs import (
    PipelineBusyError,
    PremarketRunRepository,
    RunStatus,
    StageStatus,
)
from algotrader.premarket.pipeline import (
    PremarketPipeline,
    StageContext,
    StageSpec,
    effective_status,
)

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]
_STATUS = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
CAL = MarketCalendar(_STATUS.dates, covers_years=_STATUS.covers_years)
DAY, OTHER = dt.date(2026, 12, 10), dt.date(2026, 12, 11)
FP = "config-hash-1"


def _plain(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _wipe(owner: str) -> None:
    with psycopg.connect(_plain(owner), autocommit=True) as conn:
        conn.execute("DELETE FROM premarket_run WHERE trade_date = ANY(%s)", ([DAY, OTHER],))


class Kill(BaseException):
    """The process dying mid-stage."""


class Echo:
    def __init__(self, name: str, *, kill_on: set[int] | None = None) -> None:
        self.name, self.calls, self.kill_on = name, 0, kill_on or set()

    async def run(self, ctx: StageContext) -> Mapping[str, Any]:
        self.calls += 1
        if self.calls in self.kill_on:
            raise Kill(self.name)
        return {
            "stage": self.name,
            "nested": {"zeta": [1, 2.5, "x"], "a": {"long_key_name": True, "b": None}},
            "upstream": sorted(k for k, v in ctx.upstream.items() if v is not None),
        }


def _specs(echoes: dict[str, Echo]) -> list[StageSpec]:
    hours = {"sync": 6, "universe": 7, "scoring": 8, "synthesis": 9}
    return [StageSpec(n, dt.time(h), echoes[n]) for n, h in hours.items()]


def _clock() -> dt.datetime:
    return dt.datetime.combine(DAY, dt.time(5, 30), tzinfo=IST)


@pytest.fixture
async def svc(deployed_database: dict[str, str]) -> AsyncIterator[tuple[str, str]]:
    owner, svc_url = deployed_database["owner"], deployed_database["svc"]
    _wipe(owner)
    yield owner, svc_url
    _wipe(owner)


@pytest.fixture
async def repo(svc: tuple[str, str]) -> AsyncIterator[PremarketRunRepository]:
    engine = db_engine.create_engine_from_url(svc[1])
    yield PremarketRunRepository(engine)
    await engine.dispose()


class TestTheTables:
    """The constraints, as the owner writes raw rows - what the code must never
    be able to store, refused by the database itself."""

    def _run_row(self, conn: psycopg.Connection, day: dt.date = DAY) -> None:
        conn.execute(
            "INSERT INTO premarket_run (trade_date, status, attempts, started_at, hard_stop_at,"
            " fingerprint) VALUES (%s, 'RUNNING', 1, now(), now(), 'fp')",
            (day,),
        )

    @pytest.mark.parametrize(
        ("columns", "values"),
        [
            ("status, deadline_at", "'COMPLETED', now()"),  # no output
            ("status, deadline_at, output, attempts, started_at, finished_at",
             "'FAILED', now(), '{}', 1, now(), now()"),  # output on a failure
            ("status, deadline_at, output, attempts, started_at, finished_at, inputs_digest",
             "'COMPLETED', now(), '{}', 1, now(), now(), 'not-a-digest'"),
            ("status, deadline_at, finished_at", "'RUNNING', now(), now()"),
            ("status, deadline_at, finished_at", "'OVERRAN', now(), now()"),  # never started
            ("status, deadline_at, finished_at", "'DONE', now(), now()"),
        ],
    )  # fmt: skip
    def test_a_checkpoint_that_cannot_be_is_refused(
        self, svc: tuple[str, str], columns: str, values: str
    ) -> None:
        with psycopg.connect(_plain(svc[0]), autocommit=True) as conn:
            self._run_row(conn)
            with pytest.raises(psycopg.errors.CheckViolation, match="violates check constraint"):
                conn.execute(
                    f"INSERT INTO premarket_checkpoint (trade_date, stage, {columns}) "
                    f"VALUES (%s, 'sync', {values})",
                    (DAY,),
                )

    def test_a_good_checkpoint_is_stored(self, svc: tuple[str, str]) -> None:
        """The control for the refusals above."""
        with psycopg.connect(_plain(svc[0]), autocommit=True) as conn:
            self._run_row(conn)
            conn.execute(
                "INSERT INTO premarket_checkpoint (trade_date, stage, status, deadline_at, output,"
                " attempts, started_at, finished_at, inputs_digest) VALUES (%s, 'sync',"
                " 'COMPLETED', now(), '{}', 1, now(), now(), %s)",
                (DAY, "a" * 64),
            )
            stored = conn.execute(
                "SELECT status, inputs_digest FROM premarket_checkpoint"
                " WHERE trade_date = %s AND stage = 'sync'",
                (DAY,),
            ).fetchall()
            assert stored == [("COMPLETED", "a" * 64)]

    @pytest.mark.parametrize("stage", ["Sync", "1sync", "a-b", "a" * 33])
    def test_a_stage_name_is_a_key(self, svc: tuple[str, str], stage: str) -> None:
        with psycopg.connect(_plain(svc[0]), autocommit=True) as conn:
            self._run_row(conn)
            with pytest.raises(
                (psycopg.errors.CheckViolation, psycopg.errors.StringDataRightTruncation),
                match=r"ck_premarket_checkpoint_stage_name|value too long",
            ):
                conn.execute(
                    "INSERT INTO premarket_checkpoint (trade_date, stage, status, deadline_at,"
                    " finished_at) VALUES (%s, %s, 'SKIPPED', now(), now())",
                    (DAY, stage),
                )

    def test_a_degraded_day_says_why_and_a_finished_one_when(self, svc: tuple[str, str]) -> None:
        with psycopg.connect(_plain(svc[0]), autocommit=True) as conn:
            self._run_row(conn)
            with pytest.raises(
                psycopg.errors.CheckViolation, match="ck_premarket_run_degraded_says_why"
            ):
                conn.execute(
                    "UPDATE premarket_run SET status = 'DEGRADED', finished_at = now() "
                    "WHERE trade_date = %s",
                    (DAY,),
                )
            with pytest.raises(
                psycopg.errors.CheckViolation, match="ck_premarket_run_finished_when_ended"
            ):
                conn.execute(
                    "UPDATE premarket_run SET status = 'COMPLETE' WHERE trade_date = %s", (DAY,)
                )
            conn.execute(  # control
                "UPDATE premarket_run SET status = 'DEGRADED', finished_at = now(), "
                "reason = 'sync FAILED' WHERE trade_date = %s",
                (DAY,),
            )


class TestThePipelineOverTheTables:
    async def test_a_killed_run_resumes_from_the_table(
        self, svc: tuple[str, str], repo: PremarketRunRepository
    ) -> None:
        echoes = {n: Echo(n) for n in ("sync", "universe", "scoring", "synthesis")}
        echoes["scoring"].kill_on = {1}
        first = PremarketPipeline(_specs(echoes), store=repo, calendar=CAL, clock=_clock)
        with pytest.raises(Kill):
            await first.run(DAY, fingerprint=FP)
        rows = await repo.checkpoints(DAY)
        assert {n: c.status for n, c in rows.items()} == {
            "sync": StageStatus.COMPLETED,
            "universe": StageStatus.COMPLETED,
            "scoring": StageStatus.RUNNING,
        }
        record = await repo.run_record(DAY)
        assert record is not None and record.status is RunStatus.RUNNING
        assert effective_status(record, dt.datetime.combine(DAY, dt.time(9, 12), tzinfo=IST)) is (
            RunStatus.DEGRADED
        )
        # A new process: a new engine, a new repository, the same tables.
        engine = db_engine.create_engine_from_url(svc[1])
        try:
            again = PremarketPipeline(
                _specs(echoes), store=PremarketRunRepository(engine), calendar=CAL, clock=_clock
            )
            out = await again.run(DAY, fingerprint=FP)
        finally:
            await engine.dispose()
        assert out.status is RunStatus.COMPLETE
        assert [r.reused for r in out.stages] == [True, True, False, False]
        attempts = {n: c.attempts for n, c in (await repo.checkpoints(DAY)).items()}
        assert attempts == {"sync": 1, "universe": 1, "scoring": 2, "synthesis": 1}
        assert {n: e.calls for n, e in echoes.items()} == {
            "sync": 1,
            "universe": 1,
            "scoring": 2,
            "synthesis": 1,
        }
        unbroken = PremarketPipeline(
            _specs({n: Echo(n) for n in echoes}), store=repo, calendar=CAL, clock=_clock
        )
        assert dict(out.outputs) == dict((await unbroken.run(OTHER, fingerprint=FP)).outputs)
        record = await repo.run_record(DAY)
        assert record is not None and (record.status, record.attempts) == (RunStatus.COMPLETE, 2)

    async def test_jsonb_reorders_the_keys_and_a_resume_still_recognises_them(
        self, repo: PremarketRunRepository
    ) -> None:
        echoes = {n: Echo(n) for n in ("sync", "universe", "scoring", "synthesis")}
        out = await PremarketPipeline(_specs(echoes), store=repo, calendar=CAL, clock=_clock).run(
            DAY, fingerprint=FP
        )
        stored = (await repo.checkpoints(DAY))["sync"].output
        assert stored == out.outputs["sync"]  # the same values ...
        assert list(stored) != list(out.outputs["sync"])  # ... in JSONB's order, not ours
        again = await PremarketPipeline(_specs(echoes), store=repo, calendar=CAL, clock=_clock).run(
            DAY, fingerprint=FP
        )
        assert all(r.reused for r in again.stages)  # the digests still match
        assert all(e.calls == 1 for e in echoes.values())

    async def test_numbers_jsonb_respells_survive_a_resume(
        self, repo: PremarketRunRepository
    ) -> None:
        """numeric spells 1e16 as an integer and has no -0.0: the stage after
        sees the same values in an unbroken run and in a resumed one, and the
        resumed run reuses the checkpoint."""
        value = {"big": 1e16, "neg": -0.0, "small": 1e-7, "tenth": 0.1, "huge": 1.5e300}

        class Numbers:
            async def run(self, ctx: StageContext) -> Mapping[str, Any]:
                return value

        class Looks:
            def __init__(self, kill: bool) -> None:
                self.kill, self.seen = kill, None

            async def run(self, ctx: StageContext) -> Mapping[str, Any]:
                if self.kill:
                    self.kill = False
                    raise Kill("looks")
                self.seen = ctx.output("sync")
                return {"stage": "universe"}

        def specs(looks: Looks) -> list[StageSpec]:
            return [
                StageSpec("sync", dt.time(6), Numbers()),
                StageSpec("universe", dt.time(7), looks),
            ]

        resumed = Looks(kill=True)
        with pytest.raises(Kill):
            await PremarketPipeline(specs(resumed), store=repo, calendar=CAL, clock=_clock).run(
                DAY, fingerprint=FP
            )
        out = await PremarketPipeline(specs(resumed), store=repo, calendar=CAL, clock=_clock).run(
            DAY, fingerprint=FP
        )
        assert out.stages[0].reused
        unbroken = Looks(kill=False)
        await PremarketPipeline(specs(unbroken), store=repo, calendar=CAL, clock=_clock).run(
            OTHER, fingerprint=FP
        )
        assert resumed.seen == unbroken.seen
        assert {k: type(v) for k, v in resumed.seen.items()} == {
            k: type(v) for k, v in unbroken.seen.items()
        }
        assert type(resumed.seen["big"]) is int

    async def test_a_nul_is_refused_before_the_table_sees_it(
        self, repo: PremarketRunRepository
    ) -> None:
        class Nul:
            async def run(self, ctx: StageContext) -> Mapping[str, Any]:
                return {"name": "a\x00b"}

        specs = [StageSpec("sync", dt.time(6), Nul())]
        out = await PremarketPipeline(specs, store=repo, calendar=CAL, clock=_clock).run(
            DAY, fingerprint=FP
        )
        assert out.stages[0].status is StageStatus.FAILED and "NUL" in out.stages[0].detail
        # The hazard is real: the table itself refuses it.
        deadline = dt.datetime.combine(DAY, dt.time(6), tzinfo=IST)
        await repo.start_stage(DAY, "universe", at=_clock(), deadline_at=deadline)
        with pytest.raises(Exception, match=r"\\u0000"):
            await repo.finish_stage(
                DAY,
                "universe",
                status=StageStatus.COMPLETED,
                at=_clock(),
                deadline_at=deadline,
                output={"name": "a\x00b"},
                inputs_digest="b" * 64,
            )


class TestFinishingAStage:
    async def test_a_stage_that_never_started_cannot_finish(
        self, repo: PremarketRunRepository
    ) -> None:
        deadline = dt.datetime.combine(DAY, dt.time(6), tzinfo=IST)
        await repo.begin(DAY, at=_clock(), hard_stop_at=deadline, fingerprint=FP)
        with pytest.raises(RuntimeError, match="it never started"):
            await repo.finish_stage(
                DAY,
                "sync",
                status=StageStatus.FAILED,
                at=_clock(),
                deadline_at=deadline,
                detail="x",
            )
        assert await repo.checkpoints(DAY) == {}
        # the control: a skipped stage never starts, and is recorded
        await repo.finish_stage(
            DAY,
            "sync",
            status=StageStatus.SKIPPED,
            at=_clock(),
            deadline_at=deadline,
            detail="late",
        )
        assert (await repo.checkpoints(DAY))["sync"].status is StageStatus.SKIPPED


class TestOneRunPerDay:
    async def test_a_second_holder_is_refused_until_the_first_lets_go(
        self, svc: tuple[str, str], repo: PremarketRunRepository
    ) -> None:
        engine = db_engine.create_engine_from_url(svc[1])
        other = PremarketRunRepository(engine)
        try:
            async with repo.lock(DAY):
                with pytest.raises(PipelineBusyError, match="2026-12-10"):
                    async with other.lock(DAY):
                        pass
                async with other.lock(OTHER):  # another day is another lock
                    pass
            async with other.lock(DAY):  # released: the second may hold it now
                pass
        finally:
            await engine.dispose()

    async def test_a_holder_that_dies_lets_go(
        self, svc: tuple[str, str], repo: PremarketRunRepository
    ) -> None:
        engine = db_engine.create_engine_from_url(svc[1])
        other = PremarketRunRepository(engine)
        acquired = False
        try:
            async with repo.lock(DAY):
                with psycopg.connect(_plain(svc[0]), autocommit=True) as owner:
                    pids = owner.execute(
                        "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted"
                    ).fetchall()
                    assert len(pids) == 1
                    owner.execute("SELECT pg_terminate_backend(%s)", (pids[0][0],))
                async with other.lock(DAY):  # the dead holder's lock went with it
                    acquired = True
        except Exception:
            # Only the first holder's own unlock may fail - its connection is gone.
            # Anything before the second lock was taken - PipelineBusyError, or this
            # test's own assert on the lock count - is the failure it looks like.
            if not acquired:
                raise
        finally:
            await engine.dispose()
        assert acquired

    async def test_the_pipeline_refuses_a_second_run(
        self, svc: tuple[str, str], repo: PremarketRunRepository
    ) -> None:
        engine = db_engine.create_engine_from_url(svc[1])
        try:
            async with PremarketRunRepository(engine).lock(DAY):
                pipeline = PremarketPipeline(
                    _specs({n: Echo(n) for n in ("sync", "universe", "scoring", "synthesis")}),
                    store=repo,
                    calendar=CAL,
                    clock=_clock,
                )
                with pytest.raises(PipelineBusyError, match="another pre-market run holds"):
                    await pipeline.run(DAY, fingerprint=FP)
            assert await repo.run_record(DAY) is None  # refused before it wrote anything
        finally:
            await engine.dispose()
