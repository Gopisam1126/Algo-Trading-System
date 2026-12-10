"""SIT for E12-S02: a strategy's whole life, as the services' login, on a database
initialised as compose initialises one.

1. Registered, validated, shadowed, papered, approved by the approver role,
   live, degraded by a person, quarantined by the kill switch, retired by a
   person - every step through ``LifecycleMachine`` as ``algotrader_svc``, the
   registry's load agreeing at each live point, and the database's history
   holding all eight changes with their reasons and the login that made them.
   Shadow and paper evidence come from a stand-in: their producers (E12-S09,
   E12-S10) are unbuilt, and without them the promotions are refused.
2. Raw SQL past the machine - as the services' login and as the owner - cannot
   make a transition STRATEGY_ENGINE 4 does not have.
3. A race: a quarantine lands between a promotion's check and its move; the
   promotion is refused and writes nothing.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from algotrader.common.config import StrategyPromotionConfig
from algotrader.common.db import engine as db_engine
from algotrader.common.db.repositories import StrategyLifecycleRepository, StrategyRepository
from algotrader.common.enums import StrategyState
from algotrader.common.roles import APPROVER_ROLE
from algotrader.strategy.dsl import load_strategy_yaml
from algotrader.strategy.lifecycle import (
    Decision,
    GateRefusedError,
    LifecycleMachine,
    PaperEvidence,
    ShadowEvidence,
    StaleStateError,
    StoredEvidence,
)
from algotrader.strategy.registry import StrategyRegistry
from tests.approvals import walk

pytestmark = [pytest.mark.integration]

S = StrategyState
CODE = Path(__file__).resolve().parents[2]
DOC = load_strategy_yaml((CODE / "config" / "strategies" / "orb_classic.yaml").read_text("utf-8"))
SID = DOC.id
T0 = dt.datetime(2026, 12, 9, 10, 0, tzinfo=dt.UTC)
_RUNNER = asyncio.Runner()  # one loop for the module (SIT-007)


def _plain(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _run(coro: Any) -> Any:
    return _RUNNER.run(coro)


@pytest.fixture(scope="module", autouse=True)
def _close_runner() -> Iterator[None]:
    yield
    _RUNNER.close()


def _wipe(owner: str) -> None:
    with psycopg.connect(_plain(owner), autocommit=True) as conn:
        for table in (
            "strategy_approval",
            "strategy_state_change",
            "strategy_validation",
            "strategy",
        ):
            conn.execute(f"DELETE FROM {table}")


@pytest.fixture
def dbs(deployed_database: dict[str, str]) -> Iterator[dict[str, str]]:
    _wipe(deployed_database["owner"])
    yield deployed_database
    _wipe(deployed_database["owner"])


class Evidence(StoredEvidence):
    """The gauntlet's runs from the table, and stand-ins for E12-S09/E12-S10."""

    def __init__(self, store: Any, *, gate: asyncio.Event | None = None) -> None:
        super().__init__(store)
        self.gate = gate

    async def shadow(self, strategy_id: str) -> ShadowEvidence | None:
        if self.gate is not None:
            await self.gate.wait()  # checked in SHADOW; held here before the move
        return ShadowEvidence(sessions=22, agreement=Decimal("0.86"), infeasible_signals=0)

    async def paper(self, strategy_id: str) -> PaperEvidence | None:
        return PaperEvidence(
            trades=34, expectancy_r=Decimal("0.21"), max_drawdown_pct=Decimal("4.2")
        )


async def _move(engine: AsyncEngine, to: StrategyState, decision: Decision, **kw: Any) -> Any:
    factory = db_engine.create_session_factory(engine)
    async with db_engine.unit_of_work(factory) as session:
        store = StrategyLifecycleRepository(session)
        evidence = Evidence(store, **kw) if kw.get("standins", True) else None
        machine = LifecycleMachine(store, StrategyPromotionConfig(), evidence=evidence)
        return await machine.move(SID, to, decision=decision)


async def _load(engine: AsyncEngine) -> Any:
    factory: async_sessionmaker[AsyncSession] = db_engine.create_session_factory(engine)
    async with db_engine.read_only(factory) as session:
        return await StrategyRegistry(StrategyRepository(session)).load()


async def _register(engine: AsyncEngine) -> None:
    factory = db_engine.create_session_factory(engine)
    async with db_engine.unit_of_work(factory) as session:
        await StrategyRegistry(StrategyRepository(session)).register(DOC, now=T0)


async def _history(engine: AsyncEngine) -> list[dict[str, Any]]:
    factory = db_engine.create_session_factory(engine)
    async with db_engine.read_only(factory) as session:
        return await StrategyLifecycleRepository(session).state_history(SID)


def test_a_strategys_whole_life_as_the_services_login(dbs: dict[str, str]) -> None:
    owner = dbs["owner"]

    async def life() -> tuple[list[Any], list[dict[str, Any]]]:
        engine = db_engine.create_engine_from_url(dbs["svc"])
        seen: list[Any] = []
        try:
            await _register(engine)
            await _move(engine, S.VALIDATING, Decision("system", "submitted"))
            with psycopg.connect(_plain(owner), autocommit=True) as conn:  # the gauntlet's run
                conn.execute(
                    "INSERT INTO strategy_validation (strategy_id, run_at, passed, checks, "
                    "trial_count_at_run) VALUES (%s, now(), true, '{}', 1)",
                    (SID,),
                )
            await _move(engine, S.SHADOW, Decision("gauntlet", "validated"))
            seen.append((await _load(engine)).runnable[0].state)  # SHADOW runs, places nothing
            with pytest.raises(GateRefusedError, match="E12-S09"):  # today, with no stand-in
                await _move(engine, S.PAPER, Decision("system", "promote"), standins=False)
            await _move(engine, S.PAPER, Decision("system", "shadow record met"))
            await _move(engine, S.AWAITING_APPROVAL, Decision("system", "paper record met"))
            with pytest.raises(GateRefusedError, match="awaits algotrader_approver"):
                await _move(engine, S.ACTIVE, Decision("Gopi", "go live"))
            with psycopg.connect(_plain(owner), autocommit=True) as conn:
                conn.execute(f"SET ROLE {APPROVER_ROLE}")
                conn.execute(
                    "INSERT INTO strategy_approval (strategy_id, dsl_hash, approved_by) "
                    "SELECT id, dsl_hash, 'Gopi' FROM strategy WHERE id = %s",
                    (SID,),
                )
            await _move(engine, S.ACTIVE, Decision("Gopi", "go live"))
            seen.append((await _load(engine)).runnable[0].state)
            await _move(engine, S.DEGRADED, Decision("Gopi", "halve it while I look"))
            seen.append((await _load(engine)).runnable[0].state)
            await _move(engine, S.QUARANTINED, Decision("system:kill-switch", "kill switch armed"))
            loaded = await _load(engine)
            seen.append((loaded.runnable, loaded.records[SID].state))
            await _move(engine, S.RETIRED, Decision("Gopi", "not coming back"))
            return seen, await _history(engine)
        finally:
            await engine.dispose()

    seen, history = _run(life())
    assert seen == [S.SHADOW, S.ACTIVE, S.DEGRADED, ((), S.QUARANTINED)]
    assert [(h["from_state"], h["to_state"]) for h in history] == [
        ("DRAFT", "VALIDATING"),
        ("VALIDATING", "SHADOW"),
        ("SHADOW", "PAPER"),
        ("PAPER", "AWAITING_APPROVAL"),
        ("AWAITING_APPROVAL", "ACTIVE"),
        ("ACTIVE", "DEGRADED"),
        ("DEGRADED", "QUARANTINED"),
        ("QUARANTINED", "RETIRED"),
    ]
    assert {h["changed_login"] for h in history} == {"algotrader_svc"}
    assert "shadow: 22 sessions, agreement 0.86" in history[2]["reason"]
    assert "max drawdown 4.2% (no limit configured: the approver judges)" in history[3]["reason"]
    assert history[4]["reason"] == "Gopi: go live [approved by Gopi]"
    assert history[6]["reason"] == "system:kill-switch: kill switch armed [quarantined]"
    times = [h["changed_at"] for h in history]
    assert times == sorted(times)


@pytest.mark.parametrize("who", ["svc", "owner"])
def test_raw_sql_cannot_make_a_transition_that_does_not_exist(
    dbs: dict[str, str], who: str
) -> None:
    async def setup() -> None:
        engine = db_engine.create_engine_from_url(dbs["svc"])
        try:
            await _register(engine)
        finally:
            await engine.dispose()

    _run(setup())
    probes = [("DRAFT", "PAPER"), ("SHADOW", "AWAITING_APPROVAL"), ("RETIRED", "SHADOW")]
    attempts = {}
    with psycopg.connect(_plain(dbs[who]), autocommit=True) as conn:
        for frm, to in probes:
            with psycopg.connect(_plain(dbs["owner"]), autocommit=True) as owner:
                walk(owner, SID, frm)  # legally, to the state the attempt starts from
            try:
                conn.execute(
                    "UPDATE strategy SET state = %s, state_reason = 'by hand' WHERE id = %s",
                    (to, SID),
                )
                attempts[(frm, to)] = "TAKEN"
            except psycopg.errors.CheckViolation as exc:
                attempts[(frm, to)] = "cannot go from" in str(exc)
    assert attempts == dict.fromkeys(probes, True)


def test_a_quarantine_between_the_check_and_the_move_wins(dbs: dict[str, str]) -> None:
    async def race() -> tuple[BaseException | None, list[dict[str, Any]], str]:
        promoter = db_engine.create_engine_from_url(dbs["svc"])
        brake = db_engine.create_engine_from_url(dbs["svc"])
        try:
            await _register(promoter)
            with psycopg.connect(_plain(dbs["owner"]), autocommit=True) as owner:
                walk(owner, SID, "SHADOW")
            gate = asyncio.Event()
            promotion = asyncio.create_task(
                _move(promoter, S.PAPER, Decision("system", "promote"), gate=gate)
            )
            await asyncio.sleep(0.3)  # the promotion has read SHADOW and waits in its gate
            await _move(brake, S.QUARANTINED, Decision("system:kill-switch", "armed"))
            gate.set()
            try:
                await promotion
                refused: BaseException | None = None
            except StaleStateError as exc:
                refused = exc
            history = await _history(brake)
            with psycopg.connect(_plain(dbs["owner"]), autocommit=True) as owner:
                state = owner.execute("SELECT state FROM strategy WHERE id = %s", (SID,)).fetchone()
            return refused, history, state[0]
        finally:
            await promoter.dispose()
            await brake.dispose()

    refused, history, state = _run(race())
    assert isinstance(refused, StaleStateError) and "no longer SHADOW" in str(refused)
    assert state == "QUARANTINED"
    assert [h["to_state"] for h in history][-1] == "QUARANTINED"
    assert "PAPER" not in [h["to_state"] for h in history]
