"""E12-S02 against the real schema: the database holds the lifecycle for every writer.

The unit tests prove the machine's gates. This proves what the database does
whoever writes: it refuses every transition STRATEGY_ENGINE 4 does not have -
tried for all 100 (from, to) pairs, as the application role, and held equal
to :data:`algotrader.strategy.lifecycle.TRANSITIONS`; it records every change
with its reason in the statement that makes it; and the history is the
application's to add to, never to alter. Then the machine itself, over the
real tables, as the application role.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from algotrader.common.config import StrategyPromotionConfig
from algotrader.common.db import engine as db_engine
from algotrader.common.db.repositories import StrategyLifecycleRepository, StrategyRepository
from algotrader.common.enums import StrategyState
from algotrader.strategy.dsl import load_strategy_yaml
from algotrader.strategy.lifecycle import (
    TRANSITIONS,
    Decision,
    GateRefusedError,
    LifecycleMachine,
)
from algotrader.strategy.registry import StrategyRegistry, row_for
from tests.approvals import walk

pytestmark = [pytest.mark.integration]

S = StrategyState
CODE = Path(__file__).resolve().parents[2]
DOC = load_strategy_yaml((CODE / "config" / "strategies" / "orb_classic.yaml").read_text("utf-8"))
T0 = dt.datetime(2026, 12, 9, 10, 0, tzinfo=dt.UTC)


def _owner_dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _wipe(url: str) -> None:
    with psycopg.connect(_owner_dsn(url), autocommit=True) as conn:
        conn.execute("DELETE FROM strategy_approval")
        conn.execute("DELETE FROM strategy_state_change")
        conn.execute("DELETE FROM strategy_validation")
        conn.execute("DELETE FROM strategy")


@pytest.fixture(autouse=True)
def _clean(migrated_database: str) -> Iterator[None]:
    _wipe(migrated_database)
    yield
    _wipe(migrated_database)


@pytest.fixture
def owner(migrated_database: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(_owner_dsn(migrated_database), autocommit=True) as conn:
        yield conn


def _new(conn: psycopg.Connection) -> str:
    """A fresh DRAFT row (its document need not load: these probe the table)."""
    row = row_for(DOC, now=T0)
    row["id"] = f"lc_{uuid.uuid4().hex[:10]}"
    row["dsl_hash"] = uuid.uuid4().hex * 2
    values = {k: Jsonb(v) if isinstance(v, dict) else v for k, v in row.items()}
    cols, marks = ", ".join(values), ", ".join(["%s"] * len(values))
    conn.execute(f"INSERT INTO strategy ({cols}) VALUES ({marks})", tuple(values.values()))
    return str(row["id"])


def _try(conn: psycopg.Connection, sid: str, to: str, reason: str | None = "probe") -> str | None:
    """Attempt one change as the application role, undone afterwards: None if
    the database took it, else its message."""
    try:
        with conn.transaction(force_rollback=True):
            conn.execute("SET LOCAL ROLE algotrader_app")
            conn.execute(
                "UPDATE strategy SET state = %s, state_reason = %s WHERE id = %s",
                (to, reason, sid),
            )
        return None
    except psycopg.errors.CheckViolation as exc:
        return str(exc)


def _probe(conn: psycopg.Connection, sid: str, to: str) -> str | None:
    """The transition check ALONE, undone afterwards: the approval trigger
    (which fires first, by name) is disabled inside the rolled-back
    transaction and the approval columns are supplied, so the only thing that
    can refuse is ``strategy_state_transition``."""
    try:
        with conn.transaction(force_rollback=True):
            conn.execute("ALTER TABLE strategy DISABLE TRIGGER strategy_live_needs_approval")
            conn.execute(
                "UPDATE strategy SET state = %s, state_reason = 'probe', "
                "approved_by = coalesce(approved_by, 'probe'), "
                "approved_at = coalesce(approved_at, now()) WHERE id = %s",
                (to, sid),
            )
        return None
    except psycopg.errors.CheckViolation as exc:
        return str(exc)


class TestTheDatabaseHoldsTheLifecycle:
    def test_every_pair_is_what_the_machine_says(self, owner: psycopg.Connection) -> None:
        """All 100 (from, to) pairs. A legal one is taken; any other is refused
        by the TRANSITION check itself (``_probe`` isolates it), so the
        comparison is of the two tables of transitions alone. The approval
        trigger stands in front of it in production, for the live states."""
        differ = []
        for frm in StrategyState:
            sid = _new(owner)
            walk(owner, sid, frm.value)
            for to in StrategyState:
                if to is frm:
                    continue
                said = _probe(owner, sid, to.value)
                legal = to in TRANSITIONS[frm]
                if legal and said is not None:
                    differ.append(f"{frm.value}->{to.value} refused: {said}")
                if not legal and (said is None or "cannot go from" not in said):
                    differ.append(f"{frm.value}->{to.value} not refused as a transition: {said}")
        assert not differ, differ

    def test_the_same_state_again_is_not_a_change(self, owner: psycopg.Connection) -> None:
        sid = _new(owner)
        owner.execute("UPDATE strategy SET state = 'DRAFT' WHERE id = %s", (sid,))
        assert owner.execute("SELECT count(*) FROM strategy_state_change").fetchone() == (0,)

    def test_a_strategy_is_born_draft(self, owner: psycopg.Connection) -> None:
        row = row_for(DOC, now=T0)
        row.update(id="lc_born_paper", dsl_hash="f" * 64, state="PAPER")
        values = {k: Jsonb(v) if isinstance(v, dict) else v for k, v in row.items()}
        cols, marks = ", ".join(values), ", ".join(["%s"] * len(values))
        with pytest.raises(psycopg.errors.CheckViolation, match="born DRAFT, not PAPER"):
            owner.execute(f"INSERT INTO strategy ({cols}) VALUES ({marks})", tuple(values.values()))

    @pytest.mark.parametrize("reason", [None, "", "   "])
    def test_a_change_says_why(self, owner: psycopg.Connection, reason: str | None) -> None:
        sid = _new(owner)
        said = _try(owner, sid, "VALIDATING", reason)
        assert said is not None and "says why" in said
        assert _try(owner, sid, "VALIDATING", "submitted") is None  # the control

    def test_each_change_is_recorded_by_the_database(self, owner: psycopg.Connection) -> None:
        sid = _new(owner)
        login = owner.execute("SELECT session_user").fetchone()
        owner.execute("SET ROLE algotrader_app")
        try:
            owner.execute(
                "UPDATE strategy SET state = 'VALIDATING', state_reason = 'submitted', "
                "state_changed_at = '2020-01-01T00:00Z' WHERE id = %s",
                (sid,),
            )
        finally:
            owner.execute("RESET ROLE")
        change = owner.execute(
            "SELECT from_state, to_state, reason, changed_as, changed_login, dsl_hash, "
            "changed_at > now() - interval '1 minute' FROM strategy_state_change "
            "WHERE strategy_id = %s",
            (sid,),
        ).fetchall()
        assert login is not None
        hash_ = owner.execute("SELECT dsl_hash FROM strategy WHERE id = %s", (sid,)).fetchone()
        assert change == [
            ("DRAFT", "VALIDATING", "submitted", "algotrader_app", login[0], hash_[0], True)
        ]
        row = owner.execute(
            "SELECT state_reason, state_changed_at > now() - interval '1 minute' "
            "FROM strategy WHERE id = %s",
            (sid,),
        ).fetchone()
        # The reason is consumed, and the time is the database's, not the writer's.
        assert row == (None, True)

    def test_a_refused_change_records_nothing(self, owner: psycopg.Connection) -> None:
        sid = _new(owner)
        assert _try(owner, sid, "ACTIVE") is not None
        assert owner.execute(
            "SELECT count(*) FROM strategy_state_change WHERE strategy_id = %s", (sid,)
        ).fetchone() == (0,)

    def test_a_reason_set_without_a_change_is_dropped(self, owner: psycopg.Connection) -> None:
        sid = _new(owner)
        owner.execute("UPDATE strategy SET state_reason = 'stale' WHERE id = %s", (sid,))
        assert owner.execute(
            "SELECT state_reason FROM strategy WHERE id = %s", (sid,)
        ).fetchone() == (None,)
        said = _try(owner, sid, "VALIDATING", None)
        assert said is not None and "says why" in said  # a stale reason cannot be reused

    @pytest.mark.parametrize(
        "statement",
        [
            "UPDATE strategy_state_change SET reason = 'rewritten'",
            "DELETE FROM strategy_state_change",
        ],
    )
    def test_the_history_is_the_applications_to_add_to_only(
        self, owner: psycopg.Connection, statement: str
    ) -> None:
        sid = _new(owner)
        walk(owner, sid, "SHADOW")
        owner.execute("SET ROLE algotrader_app")
        try:
            with pytest.raises(
                psycopg.errors.InsufficientPrivilege,
                match="permission denied for table strategy_state_change",
            ):
                owner.execute(statement)
        finally:
            owner.execute("RESET ROLE")


# ---------------------------------------------------------------------------
# The machine over the real tables, as the application role
# ---------------------------------------------------------------------------


@pytest.fixture
async def factory(migrated_database: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine: AsyncEngine = db_engine.create_engine_from_url(migrated_database)
    yield db_engine.create_session_factory(engine)
    await engine.dispose()


async def _as_app(session: AsyncSession) -> StrategyLifecycleRepository:
    await session.execute(text("SET LOCAL ROLE algotrader_app"))
    return StrategyLifecycleRepository(session)


async def _move(factory: Any, to: StrategyState, decision: Decision) -> Any:
    async with db_engine.unit_of_work(factory) as session:
        machine = LifecycleMachine(await _as_app(session), StrategyPromotionConfig())
        return await machine.move(DOC.id, to, decision=decision)


class TestTheMachineOverTheTables:
    async def test_a_strategys_life_as_far_as_the_evidence_goes(
        self, factory: async_sessionmaker[AsyncSession], owner: psycopg.Connection
    ) -> None:
        async with db_engine.unit_of_work(factory) as session:
            await session.execute(text("SET LOCAL ROLE algotrader_app"))
            await StrategyRegistry(StrategyRepository(session)).register(DOC, now=T0)
        await _move(factory, S.VALIDATING, Decision("system", "submitted"))
        with pytest.raises(GateRefusedError, match="no validation run"):
            await _move(factory, S.SHADOW, Decision("gauntlet", "done"))
        owner.execute(
            "INSERT INTO strategy_validation (strategy_id, run_at, passed, checks, "
            "trial_count_at_run) VALUES (%s, now(), true, '{}', 1)",
            (DOC.id,),
        )
        await _move(factory, S.SHADOW, Decision("gauntlet", "validated"))
        with pytest.raises(GateRefusedError, match="E12-S09"):
            await _move(factory, S.PAPER, Decision("system", "promote"))
        await _move(factory, S.QUARANTINED, Decision("system:kill-switch", "kill switch armed"))
        await _move(factory, S.RETIRED, Decision("Gopi", "not worth keeping"))
        async with db_engine.read_only(factory) as session:
            repo = await _as_app(session)
            history = await repo.state_history(DOC.id)
            row = await repo.strategy_by_id(DOC.id)
        assert [(h["from_state"], h["to_state"]) for h in history] == [
            ("DRAFT", "VALIDATING"),
            ("VALIDATING", "SHADOW"),
            ("SHADOW", "QUARANTINED"),
            ("QUARANTINED", "RETIRED"),
        ]
        assert "[validation run #" in history[1]["reason"]
        assert history[1]["reason"].endswith("passed]")
        assert history[3]["reason"] == "Gopi: not worth keeping [retired by a person]"
        assert all(h["changed_as"] == "algotrader_app" for h in history)
        assert row is not None and row["state"] == "RETIRED"
        assert row["retirement_reason"] == history[3]["reason"]

    async def test_the_move_lands_only_on_the_state_it_checked(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with db_engine.unit_of_work(factory) as session:
            await session.execute(text("SET LOCAL ROLE algotrader_app"))
            await StrategyRegistry(StrategyRepository(session)).register(DOC, now=T0)
        async with db_engine.unit_of_work(factory) as session:
            repo = await _as_app(session)
            assert not await repo.change_state(
                DOC.id, from_state="SHADOW", to_state="PAPER", reason="stale"
            )
            assert await repo.state_history(DOC.id) == []
            assert await repo.change_state(
                DOC.id, from_state="DRAFT", to_state="VALIDATING", reason="submitted"
            )
