"""Ending a task that may not hear the first time (E10-S01, E17-S01, E19-S01).

``Task.cancel()`` is a request, and it can be lost. In Python 3.11 ``asyncio.wait_for``
drops one that arrives in the same pass in which what it waits for ends, and redis-py
sends every command through it: 1 stop in 40 then waited for a Redis that did not
answer (measured 30 Dec 2026). A timer inside the HTTP library that runs out in the same
moment takes a cancellation for its own, and psycopg goes on waiting. So whoever ends a
task tells it until it has ended.
"""

from __future__ import annotations

import asyncio
from typing import Any, Final

__all__ = ["STOP_AGAIN_SECONDS", "end_task"]

#: How soon a task that has not stopped is told again: before the Claude SDK's shortest
#: wait for a retry (0.375 s) is over, and after an HTTP library has had time to close
#: its connection.
STOP_AGAIN_SECONDS: Final = 0.05


def end_task(task: asyncio.Task[Any]) -> None:
    """Cancel ``task``, however often it has to be told. Await it to see it end.

    Not for one whose clean-up takes long: that is cancelled again too.
    """
    if task.done():
        if not task.cancelled():
            task.exception()  # looked at, or asyncio reports it as never retrieved
        return
    task.cancel()
    asyncio.get_running_loop().call_later(STOP_AGAIN_SECONDS, end_task, task)
