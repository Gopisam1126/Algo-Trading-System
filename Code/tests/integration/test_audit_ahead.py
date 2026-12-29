"""The entry of an act, over the real chain (E17-S01, finding 4 and second review N1).

``tests/unit/test_audit_ahead.py`` has what the disk can do. Here another service holds
the chain's lock, and the chain has to verify afterwards.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import shutil
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from algotrader.common.audit import GENESIS_HASH, AuditEntry, compute_row_hash, verify_chain
from algotrader.common.audit_ahead import AheadWriter
from algotrader.common.db.engine import (
    create_engine_from_url,
    create_session_factory,
    dispose,
    read_only,
    unit_of_work,
)
from tests.dashboard import Cable

pytestmark = [pytest.mark.integration]

Factory = async_sessionmaker[AsyncSession]

_LOCK = text("SELECT pg_advisory_xact_lock(hashtext('audit_chain'))")


@pytest.fixture
async def factory(migrated_database: str) -> AsyncIterator[Factory]:
    engine = create_engine_from_url(migrated_database)
    made = create_session_factory(engine)
    async with unit_of_work(made) as db:
        await db.execute(text("DELETE FROM decision_log"))
    yield made
    await dispose(engine)


@pytest.fixture
def writer(factory: Factory, tmp_path: Path) -> AheadWriter:
    return AheadWriter(factory, directory=tmp_path / "kept", insert_seconds=0.5)


async def _act(writer: AheadWriter, n: int) -> bool:
    entry = AuditEntry(uuid.uuid4(), "TEST", "ALLOW", "test", {"n": n})
    writer.settle(writer.intend([entry]), done=True)
    return await writer.land()


async def _chain(factory: Factory) -> list[int]:
    async with read_only(factory) as db:
        rows = await db.execute(text("SELECT payload->>'n' FROM decision_log ORDER BY seq"))
        assert (await verify_chain(db)).verified
        return [int(n) for n in rows.scalars()]


async def test_many_at_once_land_once_each_in_the_order_they_came(
    writer: AheadWriter, factory: Factory, tmp_path: Path
) -> None:
    assert all(await asyncio.gather(*(_act(writer, n) for n in range(25))))
    assert await _chain(factory) == list(range(25))
    assert list((tmp_path / "kept").iterdir()) == []


async def test_while_another_service_holds_the_chain_it_waits_on_disk(
    writer: AheadWriter, factory: Factory
) -> None:
    async with unit_of_work(factory) as other:
        await other.execute(_LOCK)
        landing = asyncio.create_task(_act(writer, 1))
        await asyncio.sleep(0.1)
        assert not landing.done(), "control: it is waiting for the lock"
        # One that comes meanwhile is kept too, and does not wait for the first.
        second = asyncio.create_task(_act(writer, 2))
        await asyncio.sleep(0.1)
        assert writer.waiting() == 2
        assert await asyncio.wait_for(asyncio.gather(landing, second), 10) == [False, False]
    assert await _chain(factory) == []
    assert await writer.land()
    assert await _chain(factory) == [1, 2]


async def test_one_whose_file_outlived_its_commit_is_there_once(
    writer: AheadWriter, factory: Factory, tmp_path: Path
) -> None:
    """The process ended between the two."""
    kept, copy = tmp_path / "kept", tmp_path / "copy"
    async with unit_of_work(factory) as other:
        await other.execute(_LOCK)
        assert not await _act(writer, 7)
        shutil.copytree(kept, copy)
    assert await writer.land()
    assert await AheadWriter(factory, directory=copy, insert_seconds=0.5).land()
    assert await _chain(factory) == [7]
    assert not list(copy.glob("*.done")), "control: it was dealt with"


async def test_a_commit_of_the_chains_own_that_nobody_answers_adds_one_row(
    migrated_database: str, factory: Factory, tmp_path: Path
) -> None:
    """Third look, M2: each try added the same row again, one for every heartbeat."""
    cable = Cable(migrated_database)
    await cable.plug()
    engine = create_engine_from_url(cable.url)
    writer = AheadWriter(
        create_session_factory(engine), directory=tmp_path / "kept", insert_seconds=1
    )
    try:
        assert await _act(writer, 1), "control: the cable carries"
        cable.lose_a_commit = True
        assert not await _act(writer, 2)
        assert not cable.lose_a_commit, "control: there was a COMMIT"
        assert await _chain(factory) == [1, 2], "control: and it was carried out"
        assert writer.waiting() == 1
        assert await writer.land()
        assert await _chain(factory) == [1, 2]
        assert writer.waiting() == 0
    finally:
        await dispose(engine)
        await cable.pull()


async def test_it_waits_for_an_earlier_try_that_is_not_over(
    writer: AheadWriter, factory: Factory, tmp_path: Path
) -> None:
    """That one holds the chain's lock, and only then can anybody see what became of it."""
    entry = AuditEntry(uuid.uuid4(), "TEST", "ALLOW", "test", {"n": 1})
    intent = writer.intend([entry])
    ((kept, _),) = intent.kept
    writer.settle(intent, done=True)
    async with unit_of_work(factory) as earlier:
        await earlier.execute(_LOCK)
        assert await writer.land() is False, "control: tried once"
        again = asyncio.create_task(writer.land())
        await asyncio.sleep(0.2)
        assert not again.done(), "control: it is waiting"
        row = compute_row_hash(
            prev_hash=GENESIS_HASH,
            seq=1,
            ts=kept.ts,  # type: ignore[arg-type]
            correlation_id=kept.correlation_id,
            stage=kept.stage,
            outcome=kept.outcome,
            payload=kept.payload,
        )
        await earlier.execute(
            text(
                "INSERT INTO decision_log (ts, seq, correlation_id, stage, outcome, payload,"
                " service, prev_hash, row_hash) VALUES (:ts, 1, :id, 'TEST', 'ALLOW',"
                " '{\"n\": 1}', 'test', :before, :row)"
            ),
            {"ts": kept.ts, "id": str(kept.correlation_id), "before": GENESIS_HASH, "row": row},
        )
    assert await again
    assert await _chain(factory) == [1]


@pytest.mark.parametrize("sure", [True, False], ids=["it is known", "nobody knows"])
async def test_one_in_doubt_gives_way_to_the_one_that_is_sure(
    writer: AheadWriter, factory: Factory, tmp_path: Path, sure: bool
) -> None:
    """A disk that would not have the rename, and a process that ended once the chain had
    the entry: the intent is still there."""
    entry = AuditEntry(uuid.uuid4(), "TEST", "ALLOW", "test", {"n": 3}, reason_code="WHY")
    kept, copy = tmp_path / "kept", tmp_path / "copy"
    intent = writer.intend([entry])
    shutil.copytree(kept, copy)
    if sure:
        writer.settle(intent, done=True)
        assert await writer.land()
    assert await AheadWriter(factory, directory=copy, insert_seconds=0.5).land()
    async with read_only(factory) as db:
        rows = (await db.execute(text("SELECT outcome, payload FROM decision_log"))).all()
    assert [tuple(row) for row in rows] == [
        ("ALLOW", {"n": 3}) if sure else ("NOT_KNOWN", {"n": 3, "meant": "ALLOW"})
    ]


async def test_only_the_same_entry_counts_as_there(factory: Factory, tmp_path: Path) -> None:
    """One act can have two entries, with one id and one time. Each of these differs from
    the first in one thing, and is looked for, because another process left it."""

    async def land(name: str, entry: AuditEntry) -> int:
        left = AheadWriter(factory, directory=tmp_path / name, insert_seconds=0.5)
        left.settle(left.intend([entry]), done=True)
        assert await AheadWriter(factory, directory=tmp_path / name, insert_seconds=0.5).land()
        return len(await _chain(factory))

    now = dt.datetime.now(dt.UTC)
    one = AuditEntry(uuid.uuid4(), "TEST", "ALLOW", "test", {"n": 1}, reason_code="WHY", ts=now)
    others = {
        "payload": replace(one, payload={"n": 2}),
        "reason": replace(one, reason_code="ANOTHER"),
        "no reason": replace(one, reason_code=None),
        "stage": replace(one, stage="OTHER"),
        "outcome": replace(one, outcome="DENY"),
        "time": replace(one, ts=now + dt.timedelta(microseconds=1)),
        "id": replace(one, correlation_id=uuid.uuid4()),
        "symbol": replace(one, symbol_id=7),
        "latency": replace(one, latency_ms=7),
        "service": replace(one, service="other"),
    }
    assert await land("one", one) == 1
    for rows, (what, other) in enumerate(others.items(), start=2):
        assert await land(what, other) == rows, what
    for what, entry in {"one": one, **others}.items():
        assert await land(what, entry) == 1 + len(others), f"control: {what} is there"
