"""How many connections the dashboard holds, and for how long (E17-S01).

A connection that says nothing costs memory all the same: Python's TLS keeps a
buffer of 256 KiB for each. Without a limit, about 1,550 of them, opened by
anyone who can reach the port and used for nothing, ended the process: the
container has 512 MB. While it is down its heartbeat is stale, and that refuses
new entries. uvicorn has a limit on requests and none on this.

**Counted where they arrive.** :class:`Door` is the listening socket. The event
loop asks it for each new connection, and one too many is closed there, before
any TLS. Counting in the protocol, as uvicorn does, begins after the handshake,
and a stranger need not begin one.

**A share for each address,** so that one stranger cannot keep the owner out by
holding all there are: from one address no more than :data:`SHARE` are open. The
numbers are chosen from this measurement (28 Dec 2026, Linux, the compose limits;
``serve`` with the real gate):

==============================================  =========  =========
memory of the process, with this many held      256        512
==============================================  =========  =========
connected, and no TLS begun                     182 MiB
after the handshake, silent                     176 MiB    247 MiB
answers asked for and not taken, and 60 KB      264 MiB    410 MiB
sent after that
the same with asyncio's own write buffer        445 MiB    killed
==============================================  =========  =========

With none it is 107. So :data:`OPEN` leaves half of the container free whatever is
done with them, and :data:`_UNTAKEN_BYTES` is what makes that so.

A browser opens about six to a site. **Behind one address the share protects nobody:**
there, 32 silent connections shut everybody else out for as long as they are renewed.
With Docker on Linux a phone on the VPN arrives with its own address, and every
browser on the host itself with the bridge's. With Docker Desktop every one of them,
the phone too, has the bridge's.

**For how long.** A handshake has :data:`HANDSHAKE_SECONDS`. After it, and again
after each answer, the connection has :data:`EXCHANGE_SECONDS` to begin a request.
From the request's first byte it has them again, once, for the whole exchange: the
request read, judged and answered. From the answer it has them for taking the answer,
or for the next request. That is more than the slowest honest exchange - ten seconds
for a body, then a database that answers at the last moment - and it ends what a phone
left open when it changed networks, which would otherwise use up the phone's own
share. Only a stop is shorter: :data:`_GOODBYE_SECONDS`.

**uvicorn's own answer,** a 400 to what is not HTTP, never reaches the gate, so the
gate's headers are put on it here.

**The alternatives rejected.** A firewall rule (``connlimit``): one more thing the
host must be given by hand, and nothing here could tell that it is missing.
uvicorn's ``limit_concurrency``: it answers 503 to a request and goes on holding
the connection. And one limit for all: whoever takes the last place keeps it.

**What would make this wrong.** An answer that is meant to last, such as the live
stream of E17-S02: it would be cut after :data:`EXCHANGE_SECONDS`. An event loop that
does not ask the socket object for connections: asyncio's proactor loop, or uvloop.
``serve`` runs on the selector loop, on Windows too, because psycopg needs it
(``common/db/eventloop.py``). And an address that stands for many people, or many
that stand for one: the LAN neighbour of ``listeners.py`` can take several.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import weakref
from collections.abc import Iterator
from typing import Any, Final

import h11
import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol

from algotrader.api.gate import HEADERS
from algotrader.common.logbudget import LogBudget

__all__ = [
    "EXCHANGE_SECONDS",
    "HANDSHAKE_SECONDS",
    "OPEN",
    "SHARE",
    "Connection",
    "Door",
    "Guests",
    "Server",
]

log = logging.getLogger(__name__)

#: Connections open at once: in all, and from one address.
OPEN: Final = 256
SHARE: Final = 32
HANDSHAKE_SECONDS: Final = 10.0
EXCHANGE_SECONDS: Final = 30.0
#: Of answers a client does not take. The default over TLS is eight times this.
_UNTAKEN_BYTES: Final = 64 * 1024
#: At a stop, for what is left of an answer and the other side's goodbye. Less than the
#: five seconds a stop waits.
_GOODBYE_SECONDS: Final = 2.0


class Guests:
    """The connections that are open, over every door."""

    def __init__(self, *, most: int = OPEN, share: int = SHARE) -> None:
        self._most = most
        self._share = share
        # Asked, not counted: a closed socket has no number any more, so there
        # is no path on which a place is not given back.
        self._from: weakref.WeakKeyDictionary[socket.socket, str] = weakref.WeakKeyDictionary()
        self._budget = LogBudget()

    def admit(self, connection: socket.socket, address: str) -> bool:
        here = [theirs for one, theirs in self._from.items() if one.fileno() != -1]
        if len(here) < self._most and here.count(address) < self._share:
            self._from[connection] = address
            return True
        if (unsaid := self._budget.spend()) is not None:
            log.warning(
                "a connection from %s was closed: %d are open, %d of them from there%s",
                address,
                len(here),
                here.count(address),
                f" ({unsaid} more not logged)" if unsaid else "",
            )
        return False


class Door(socket.socket):
    """A listening socket that takes no more connections than there is room for."""

    def __init__(self, listening: socket.socket, guests: Guests) -> None:
        super().__init__(
            listening.family, listening.type, listening.proto, fileno=listening.detach()
        )
        self.setblocking(False)
        self._guests = guests

    def accept(self) -> tuple[socket.socket, Any]:
        connection, address = super().accept()
        if not self._guests.admit(connection, address[0]):
            connection.close()
            # The event loop then turns to its other work and asks again. Taking
            # the next one here would let a crowd at the door hold up everything.
            raise ConnectionAbortedError
        return connection, address


class Connection(H11Protocol):
    """uvicorn's connection, with an end to its patience and our headers on its 400."""

    _patience: asyncio.TimerHandle | None = None
    #: Nothing has come since the last answer.
    _unasked = True
    _stopping = False

    def _wait_no_longer(self) -> None:
        if self._patience is not None:
            self._patience.cancel()
            self._patience = None

    def _wait(self, seconds: float) -> None:
        self._wait_no_longer()
        # abort, not close: close waits for a client that takes nothing.
        self._patience = self.loop.call_later(seconds, self.transport.abort)

    def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
        super().connection_made(transport)
        transport.set_write_buffer_limits(high=_UNTAKEN_BYTES)
        self._wait(EXCHANGE_SECONDS)

    def data_received(self, data: bytes) -> None:
        if self._unasked:
            # A browser opens connections ahead of time. One used at its last moment
            # was cut off in the middle, when the login had gone through.
            self._unasked = False
            self._wait(EXCHANGE_SECONDS)
        super().data_received(data)

    def on_response_complete(self) -> None:
        # uvicorn closes one that is not used again, five seconds from here. What the
        # client has not taken by then is still sent, until this is over.
        self._unasked = True
        self._wait(_GOODBYE_SECONDS if self._stopping else EXCHANGE_SECONDS)
        super().on_response_complete()

    def shutdown(self) -> None:
        self._stopping = True
        super().shutdown()
        if self.transport.is_closing():  # it is not in the middle of a request
            self._wait(_GOODBYE_SECONDS)

    def connection_lost(self, exc: Exception | None) -> None:
        self._wait_no_longer()
        super().connection_lost(exc)

    def send_400_response(self, msg: str) -> None:
        headers = [
            (b"content-type", b"text/plain; charset=utf-8"),
            (b"connection", b"close"),
            *HEADERS,
        ]
        for event in (
            h11.Response(status_code=400, headers=headers, reason=b"Bad Request"),
            h11.Data(data=msg.encode("ascii")),
            h11.EndOfMessage(),
        ):
            self.transport.write(self.conn.send(event) or b"")
        self.transport.close()


class Server(uvicorn.Server):
    """uvicorn, on doors: with the time limits it has no setting for, and no signal handlers."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        def connection() -> Connection:
            return Connection(config=self.config, server_state=self.server_state, app_state={})

        loop = asyncio.get_running_loop()
        self.servers = [
            await loop.create_server(
                connection,
                sock=door,
                ssl=self.config.ssl,
                backlog=self.config.backlog,
                ssl_handshake_timeout=HANDSHAKE_SECONDS,
                # asyncio's name for what is left once a connection is closed: the
                # rest of the answer, and the goodbye. The connection has its own end.
                ssl_shutdown_timeout=EXCHANGE_SECONDS,
            )
            for door in sockets or ()
        ]
        self.started = True
