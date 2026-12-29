"""A wait on PostgreSQL that ends at its limit, whatever the connection does (E17-S01).

``asyncio.timeout`` around a query is not such a limit. psycopg answers a
cancellation by asking the server to cancel, and then waits on the same connection
again, without one: right for a slow query, and never over when the other end has
gone without closing - a host that slept, a route that was lost. Measured 28 Dec
2026: with a limit of 1 s a login was not answered in 15, and it kept the turn that
every other login waits for.

:func:`within` runs the work in a task of its own and stops waiting at the limit.
The work is then told to stop until it has. psycopg asks the server to cancel at
the first word and leaves at the second, and SQLAlchemy closes a connection that
was left in that way instead of putting it back in the pool.

**What it costs.** What the server had done by then is not known: a COMMIT may have
gone through. A caller that gives up here must be right in both cases.

**Who uses it.** A service whose answer someone is waiting for. It asks for
connections to suit with ``answer_within`` (``engine.py``): the kernel and the
server are then told to notice a dead peer in seconds too, not in hours.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Coroutine
from typing import Any, Final, TypeVar

__all__ = ["connect_args", "server_options", "within"]

T = TypeVar("T")

#: How soon work that has not stopped is told again.
STOP_AGAIN_SECONDS: Final = 0.05


async def within(seconds: float, work: Coroutine[Any, Any, T]) -> T:
    """What ``work`` returns, or ``TimeoutError`` once ``seconds`` have passed."""
    task = asyncio.create_task(work)
    try:
        finished, _ = await asyncio.wait({task}, timeout=seconds)
    finally:
        _stop(task)
    if not finished:
        raise TimeoutError(f"no answer within {seconds:.3g} s")
    return task.result()


def _stop(task: asyncio.Task[Any]) -> None:
    """End ``task``, however often it has to be told (as ``ai/client.py`` does)."""
    if task.done():
        if not task.cancelled():
            task.exception()  # looked at, or asyncio reports it as never retrieved
        return
    task.cancel()
    asyncio.get_running_loop().call_later(STOP_AGAIN_SECONDS, _stop, task)


def connect_args(seconds: float) -> dict[str, Any]:
    """For the driver: connections on which nobody waits longer than ``seconds``.

    ``tcp_user_timeout`` is for data that nobody acknowledges, and Linux alone has
    it. It is shorter than the limit, so that the pool's check of a dead connection
    ends in time to open another one for the same visit: 3.4 s with the network cut,
    against more than 40 without it (measured in a container, 28 Dec 2026). The
    ``keepalives`` find one that nobody is using, in 11 s.
    """
    return {
        "connect_timeout": max(2, math.ceil(seconds)),  # psycopg's least is 2
        "tcp_user_timeout": int(seconds * 600),  # in milliseconds: three fifths of it
        "keepalives": 1,
        "keepalives_idle": 5,
        "keepalives_interval": 2,
        "keepalives_count": 3,
    }


def server_options(seconds: float) -> str:
    """For the server: it ends a transaction whose client went away in the middle.

    That one keeps its row locks, and the server looks for a dead client only
    after two hours.
    """
    return f"-c idle_in_transaction_session_timeout={int(seconds * 1000)}"
