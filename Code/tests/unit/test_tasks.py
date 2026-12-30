"""A task is told to end until it has (E19-S01)."""

from __future__ import annotations

import asyncio
import gc
import time
from typing import Any

import pytest

from algotrader.common.tasks import STOP_AGAIN_SECONDS, end_task


async def test_one_that_loses_the_first_cancellation_is_told_again() -> None:
    """As ``asyncio.wait_for`` loses it in Python 3.11: the control is Python's own."""

    async def loses_it() -> None:
        ready = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_later(0.02, ready.set_result, None)
        await asyncio.wait_for(ready, 60)
        await asyncio.sleep(60)  # an answer that does not come

    once = asyncio.create_task(loses_it())
    again = asyncio.create_task(loses_it())
    await asyncio.sleep(0)
    for task in (once, again):
        waited_for = task.get_coro().cr_await.cr_frame.f_locals["fut"]
        # It ends, and the cancellation arrives before the task has run again.
        waited_for.add_done_callback(
            lambda _, task=task: task.cancel() if task is once else end_task(task)
        )
    began = time.monotonic()
    with pytest.raises(asyncio.CancelledError):
        await again
    assert STOP_AGAIN_SECONDS <= time.monotonic() - began < 2
    assert not once.done(), "control: one cancellation was not enough"
    end_task(once)
    await asyncio.wait({once}, timeout=2)
    assert once.cancelled()


async def test_what_it_ends_with_is_nobodys_unread_error() -> None:
    """asyncio reports an exception that no one looked at, on stderr, unredacted."""
    said: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, facts: said.append(facts))

    async def breaks_when_told() -> None:
        try:
            await asyncio.sleep(60)
        finally:
            raise ConnectionError("the socket was closed")

    task = asyncio.create_task(breaks_when_told())
    await asyncio.sleep(0)
    end_task(task)
    await asyncio.sleep(STOP_AGAIN_SECONDS * 3)
    assert task.done()
    del task
    gc.collect()
    assert said == []


async def test_one_that_has_ended_is_left_alone() -> None:
    async def ended() -> str:
        return "its answer"

    task = asyncio.create_task(ended())
    await task
    end_task(task)
    assert await task == "its answer"
