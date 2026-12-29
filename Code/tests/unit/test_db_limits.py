"""A wait on the database ends at its limit, whatever the work does with being told (E17-S01)."""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

from algotrader.common.config import DatabaseConfig
from algotrader.common.db.engine import create_engine, dispose
from algotrader.common.db.limits import within


async def _answers(after: float, answer: str = "done") -> str:
    await asyncio.sleep(after)
    return answer


class _Stubborn:
    """As psycopg is: told to stop, it goes on waiting. ``times`` times."""

    def __init__(self, times: int) -> None:
        self.told = 0
        self.ended = False
        self._times = times

    async def work(self) -> str:
        while True:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                self.told += 1
                if self.told > self._times:
                    self.ended = True
                    raise


async def _until(true: Any, seconds: float = 5) -> None:
    async with asyncio.timeout(seconds):
        while not true():
            await asyncio.sleep(0.01)


async def test_work_that_is_in_time_is_what_it_returns() -> None:
    assert await within(5, _answers(0.01)) == "done"


async def test_its_own_error_is_the_callers() -> None:
    async def fails() -> None:
        raise LookupError("no such table")

    with pytest.raises(LookupError, match="no such table"):
        await within(5, fails())


async def test_work_that_will_not_stop_is_left_at_the_limit_and_told_until_it_does() -> None:
    stubborn = _Stubborn(times=3)
    began = time.monotonic()
    with pytest.raises(TimeoutError, match=r"no answer within 0\.2 s"):
        await within(0.2, stubborn.work())
    assert time.monotonic() - began < 2
    assert not stubborn.ended, "control: it had not stopped when the caller was answered"
    await _until(lambda: stubborn.ended)
    assert stubborn.told == 4


async def test_a_caller_that_leaves_takes_the_work_with_it() -> None:
    stubborn = _Stubborn(times=1)
    asking = asyncio.create_task(within(60, stubborn.work()))
    await asyncio.sleep(0.05)
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asking, 2)
    await _until(lambda: stubborn.ended)


async def test_what_becomes_of_the_work_later_is_nobodys_error() -> None:
    """asyncio reports an exception that no one looked at, on stderr, unredacted."""
    said: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, facts: said.append(facts))

    async def breaks_when_told() -> None:
        try:
            await asyncio.sleep(60)
        finally:
            raise ConnectionError("the socket was closed")

    with pytest.raises(TimeoutError):
        await within(0.05, breaks_when_told())
    await asyncio.sleep(0.2)
    import gc

    gc.collect()
    await asyncio.sleep(0)
    assert said == []


@pytest.fixture
async def silent() -> AsyncIterator[int]:
    """The port of a server that accepts and says nothing."""

    async def says_nothing(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while await reader.read(4096):
            pass
        writer.close()

    server = await asyncio.start_server(says_nothing, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    server.close()


async def test_a_server_that_says_nothing(silent: int, monkeypatch: pytest.MonkeyPatch) -> None:
    dsn = f"postgresql+psycopg://nobody:nothing@127.0.0.1:{silent}/none"
    monkeypatch.setenv("DATABASE_URL", dsn)
    engine = create_engine(DatabaseConfig(), answer_within=1)

    async def ask() -> None:
        async with engine.connect():
            raise AssertionError("it never answers")

    began = time.monotonic()
    with pytest.raises(TimeoutError):
        await within(0.3, ask())
    assert time.monotonic() - began < 2
    await dispose(engine)
    with socket.create_connection(("127.0.0.1", silent), timeout=5):
        pass  # control: something was listening there
