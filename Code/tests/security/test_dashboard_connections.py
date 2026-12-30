"""How many connections the dashboard holds, and for how long (E17-S01).

Everything runs through ``serve``, over real sockets and TLS on loopback. The
strangers come from 127.0.0.2 and up, the owner from 127.0.0.1: every address of
127.0.0.0/8 is this host, and the server sees which one was used.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import ssl
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from algotrader.api import connections
from algotrader.api import service as service_module
from algotrader.api.connections import OPEN, SHARE, Door, Guests
from algotrader.api.gate import HEADERS
from algotrader.api.service import serve
from algotrader.api.tls import Certificate, server_tls
from algotrader.common.logbudget import BURST
from tests.dashboard import HOSTNAME, make_ca, write_tls

OWNER, STRANGER, ANOTHER = "127.0.0.1", "127.0.0.2", "127.0.0.3"
GET = f"GET / HTTP/1.1\r\nHost: {HOSTNAME}\r\n\r\n".encode()
End = tuple[asyncio.StreamReader, asyncio.StreamWriter]


async def _page(_scope: Any, receive: Any, send: Any) -> None:
    while (await receive()).get("more_body"):
        pass
    await send(
        {"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"4")]}
    )
    await send({"type": "http.response.body", "body": b"page"})


LARGE = 40_000_000


async def _large(_scope: Any, _receive: Any, send: Any) -> None:
    headers = [(b"content-length", str(LARGE).encode())]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    for left in reversed(range(40)):
        part = {"body": b"x" * (LARGE // 40), "more_body": left > 0}
        await send({"type": "http.response.body", **part})


class Edge:
    """``serve`` with two doors, and clients that behave as badly as they like."""

    def __init__(self, certificate: Certificate, trusting: ssl.SSLContext) -> None:
        self._certificate = certificate
        self._trusting = trusting
        self._writers: list[asyncio.StreamWriter] = []
        self.ports: list[int] = []
        self.stop = asyncio.Event()

    @contextlib.asynccontextmanager
    async def open(self, app: Any = _page, beat: Any = None) -> AsyncIterator[Edge]:
        async def beats() -> None:
            await asyncio.sleep(0)

        listening = [socket.create_server((OWNER, 0)) for _ in range(2)]
        self.ports = [one.getsockname()[1] for one in listening]
        serving = asyncio.create_task(
            serve(app, self._certificate, listening, beat=beat or beats, stop=self.stop)
        )
        try:
            yield self
        finally:
            self.stop.set()
            await asyncio.wait_for(serving, 15)
            for writer in self._writers:
                writer.transport.abort()

    async def connect(self, source: str = OWNER, *, tls: bool = True, door: int = 0) -> End:
        facts: dict[str, Any] = {"ssl": self._trusting, "server_hostname": HOSTNAME} if tls else {}
        reader, writer = await asyncio.open_connection(
            OWNER, self.ports[door], local_addr=(source, 0), **facts
        )
        self._writers.append(writer)
        return reader, writer


async def _ask(end: End) -> bytes:
    reader, writer = end
    writer.write(GET)
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    return head.split(b"\r\n")[0] + b" " + await reader.readexactly(4)


SERVED = b"HTTP/1.1 200 OK page"


async def _ended(end: End, within: float = 5) -> float:
    """Seconds until the server ended it. Fails if it does not."""
    begun = time.monotonic()
    with contextlib.suppress(ConnectionError, ssl.SSLError):
        await asyncio.wait_for(end[0].read(), within)
    return time.monotonic() - begun


async def _still_open(end: End) -> bool:
    try:
        await asyncio.wait_for(end[0].read(1), 0.3)
    except TimeoutError:
        return True
    except ConnectionError:
        return False
    return False


@pytest.fixture
def edge(tmp_path: Path) -> Edge:
    certificate = server_tls(write_tls(tmp_path, make_ca()), HOSTNAME, None)
    return Edge(certificate, ssl.create_default_context(cafile=str(tmp_path / "ca.crt")))


@pytest.fixture
def room(monkeypatch: pytest.MonkeyPatch) -> Callable[[int, int], None]:
    def make(most: int, share: int) -> None:
        monkeypatch.setattr(service_module, "Guests", lambda: Guests(most=most, share=share))

    return make


class TestHowMany:
    async def test_a_stranger_who_takes_all_they_can_leaves_the_owner_room(
        self, edge: Edge
    ) -> None:
        """They need not even speak TLS: a place is taken when the connection is."""
        async with edge.open():
            held = [await edge.connect(STRANGER, tls=False) for _ in range(SHARE)]
            assert await _ended(await edge.connect(STRANGER, tls=False)) < 1
            assert await _ask(await edge.connect(OWNER)) == SERVED
            assert await _still_open(held[0]), "control: those before it are held"
            assert await _still_open(held[-1])

    async def test_there_is_a_limit_on_all_of_them(
        self, edge: Edge, room: Callable[[int, int], None]
    ) -> None:
        """Over both doors together: it is one process and one memory."""
        room(3, 2)
        async with edge.open():
            for source, door in ((STRANGER, 0), (STRANGER, 1), (ANOTHER, 0)):
                await edge.connect(source, tls=False, door=door)
            assert await _ended(await edge.connect(OWNER, tls=False, door=1)) < 1

    async def test_the_share_is_over_both_doors(
        self, edge: Edge, room: Callable[[int, int], None]
    ) -> None:
        room(9, 1)
        async with edge.open():
            await edge.connect(STRANGER, tls=False, door=0)
            assert await _ended(await edge.connect(STRANGER, tls=False, door=1)) < 1

    @pytest.mark.parametrize("end", ["the client leaves", "not TLS", "served"])
    async def test_a_place_is_given_back(
        self, edge: Edge, room: Callable[[int, int], None], end: str
    ) -> None:
        room(9, 1)
        async with edge.open():
            for _ in range(3):
                reader, writer = await edge.connect(tls=end == "served")
                if end == "served":
                    assert await _ask((reader, writer)) == SERVED
                if end == "not TLS":
                    writer.write(b"GET / HTTP/1.1\r\n\r\n")
                    await _ended((reader, writer))
                writer.close()
                await asyncio.sleep(0.1)
            assert await _ask(await edge.connect()) == SERVED

    async def test_a_crowd_at_the_door_is_refused_one_at_a_time(self) -> None:
        """Between two of them the event loop does its other work."""
        with (
            Door(socket.create_server((OWNER, 0)), Guests(most=0, share=0)) as door,
            socket.create_connection(door.getsockname()) as first,
            socket.create_connection(door.getsockname()) as second,
        ):
            first.settimeout(5)
            second.settimeout(0.2)
            await asyncio.sleep(0.1)
            with pytest.raises(ConnectionAbortedError) as refused:
                door.accept()
            assert first.recv(1) == b"", "closed, and not left to wait"
            # Held until here, or Python closes what nobody holds, and not the code.
            assert refused.value.__traceback__ is not None
            with pytest.raises(TimeoutError):
                second.recv(1)

    async def test_who_was_refused_is_said_a_few_times(
        self,
        edge: Edge,
        room: Callable[[int, int], None],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        room(9, 1)
        async with edge.open():
            await edge.connect(STRANGER, tls=False)
            for _ in range(3 * BURST):
                await _ended(await edge.connect(STRANGER, tls=False))
        said = [r.getMessage() for r in caplog.records if r.name == connections.__name__]
        assert said[0] == (
            f"a connection from {STRANGER} was closed: 1 are open, 1 of them from there"
        )
        assert BURST <= len(said) <= BURST + 2


class TestForHowLong:
    async def test_a_handshake_nobody_makes(
        self, edge: Edge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(connections, "HANDSHAKE_SECONDS", 0.5)
        async with edge.open():
            assert await _ended(await edge.connect(tls=False)) < 3

    @pytest.mark.parametrize(
        "sent",
        [
            b"",
            b"GET /login HTT",
            GET[:-2],
            b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 9\r\n\r\nhalf",
        ],
    )
    async def test_a_request_that_is_not_finished(
        self, edge: Edge, monkeypatch: pytest.MonkeyPatch, sent: bytes
    ) -> None:
        monkeypatch.setattr(connections, "EXCHANGE_SECONDS", 0.5)
        async with edge.open():
            end = await edge.connect()
            end[1].write(sent)
            assert await _ended(end) < 3

    async def test_one_sent_a_letter_at_a_time(
        self, edge: Edge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The time is for the whole of it: only the first byte starts it again."""
        monkeypatch.setattr(connections, "EXCHANGE_SECONDS", 1.0)
        async with edge.open():
            end = await edge.connect()

            async def slowly() -> None:
                for letter in GET[:-2] + b"X-Slowly: " + b"a" * 200:
                    end[1].write(bytes([letter]))
                    await asyncio.sleep(0.1)

            await asyncio.sleep(0.5)
            writing = asyncio.create_task(slowly())
            assert 0.8 < await _ended(end, 10) < 2
            writing.cancel()
            # Nor after an answer: the next request has its time once, too.
            end = await edge.connect()
            assert await _ask(end) == SERVED
            writing = asyncio.create_task(slowly())
            assert 0.8 < await _ended(end, 10) < 2
            writing.cancel()

    async def test_one_that_was_opened_ahead_of_time_and_is_used_late(
        self, edge: Edge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It was cut off in the middle of the request, once its time since it was
        opened was over."""
        monkeypatch.setattr(connections, "EXCHANGE_SECONDS", 1.0)

        async def slow(scope: Any, receive: Any, send: Any) -> None:
            await asyncio.sleep(0.6)
            await _page(scope, receive, send)

        async with edge.open(slow):
            end = await edge.connect()
            for _ in range(2):  # and so is one that is used again
                await asyncio.sleep(0.7)
                assert await _ask(end) == SERVED

    async def test_an_answer_that_is_taken_late_is_taken_whole(
        self, edge: Edge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A phone that lost its signal for eight seconds got half of htmx, and buttons
        that did nothing: uvicorn closes what is idle for five, and asyncio threw the
        rest away two seconds after that."""
        monkeypatch.setattr(connections, "_GOODBYE_SECONDS", 0.2)
        # More than the two kernels' buffers hold, and none of it waits in the page.
        monkeypatch.setattr(connections, "_UNTAKEN_BYTES", 2**30)
        make = service_module._server

        def impatient(app: Any, certificate: Certificate) -> Any:
            server = make(app, certificate)
            server.config.timeout_keep_alive = 0.2  # type: ignore[assignment]
            return server

        monkeypatch.setattr(service_module, "_server", impatient)
        async with edge.open(_large):
            reader, writer = await edge.connect()
            writer.write(GET)
            await reader.readuntil(b"\r\n\r\n")
            writer.transport.pause_reading()  # type: ignore[attr-defined]
            await asyncio.sleep(1.5)
            writer.transport.resume_reading()  # type: ignore[attr-defined]
            assert len(await asyncio.wait_for(reader.readexactly(LARGE), 20)) == LARGE
            assert await _ended((reader, writer)) < 2, "control: it was closed meanwhile"

    async def test_an_answer_nobody_takes(
        self, edge: Edge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(connections, "EXCHANGE_SECONDS", 0.5)
        monkeypatch.setattr(connections, "_GOODBYE_SECONDS", 60)  # nobody is waited for
        released = asyncio.Event()

        async def endless(_scope: Any, _receive: Any, send: Any) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            for _ in range(1000):
                await send(
                    {"type": "http.response.body", "body": b"x" * 100_000, "more_body": True}
                )
            released.set()

        async with edge.open(endless):
            end = await edge.connect()
            end[1].transport.pause_reading()  # type: ignore[attr-defined]
            end[1].write(GET)
            await asyncio.wait_for(released.wait(), 5)

    async def test_control_one_that_is_used_stays(
        self, edge: Edge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each answer gives it the time again."""
        monkeypatch.setattr(connections, "EXCHANGE_SECONDS", 1.0)
        async with edge.open():
            end = await edge.connect()
            for _ in range(6):
                assert await _ask(end) == SERVED
                await asyncio.sleep(0.3)

    async def test_a_stop_does_not_wait_for_who_says_nothing(
        self, edge: Edge, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Nor for a client that never answers the goodbye: that was the whole
        of the time a stop has for the requests on their way."""
        async with edge.open():
            await edge.connect(tls=False)
            for _ in range(2):
                end = await edge.connect()
                end[1].transport.pause_reading()  # type: ignore[attr-defined]
            await asyncio.sleep(0.1)
            begun = time.monotonic()
        assert time.monotonic() - begun < service_module._GRACE_SECONDS - 1
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    async def test_a_stop_lets_a_request_on_its_way_be_answered(
        self, edge: Edge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(connections, "_GOODBYE_SECONDS", 0.2)
        asked = asyncio.Event()

        async def slow(scope: Any, receive: Any, send: Any) -> None:
            asked.set()
            await asyncio.sleep(1)
            await _page(scope, receive, send)

        async with edge.open(slow):
            answer = asyncio.create_task(_ask(await edge.connect()))
            await asyncio.wait_for(asked.wait(), 5)
            edge.stop.set()
            assert await answer == SERVED

    async def test_but_not_for_an_answer_that_nobody_takes(
        self, edge: Edge, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Half a minute is for a service that goes on: at a stop it is two seconds."""
        monkeypatch.setattr(connections, "_GOODBYE_SECONDS", 0.5)
        monkeypatch.setattr(connections, "_UNTAKEN_BYTES", 2**30)
        asked = asyncio.Event()

        async def slow(scope: Any, receive: Any, send: Any) -> None:
            asked.set()
            await asyncio.sleep(0.5)
            await _large(scope, receive, send)

        async with edge.open(slow):
            _reader, writer = await edge.connect()
            writer.transport.pause_reading()  # type: ignore[attr-defined]
            writer.write(GET)
            await asyncio.wait_for(asked.wait(), 5)
            begun = time.monotonic()
        assert time.monotonic() - begun < service_module._GRACE_SECONDS - 1
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    async def test_nor_for_a_heartbeat_that_loses_its_cancellation(self, edge: Edge) -> None:
        """One stop in 40 did, inside the Redis library (E19-S01): the service then
        waited for a Redis that did not answer, past Docker's patience."""
        told: list[float] = []

        async def beat() -> None:
            while len(told) < 2:
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    told.append(time.monotonic())

        async with edge.open(beat=beat):
            assert await _ask(await edge.connect()) == SERVED
            begun = time.monotonic()
        assert time.monotonic() - begun < service_module._GRACE_SECONDS + 2
        assert len(told) == 2, "control: the first was lost"

    async def test_little_is_kept_of_what_a_client_does_not_take(self, edge: Edge) -> None:
        """Half of the memory of the costliest client was this."""
        server = service_module._server(_page, edge._certificate)
        listening = socket.create_server((OWNER, 0))
        edge.ports = [listening.getsockname()[1]]
        serving = asyncio.create_task(server.serve(sockets=[Door(listening, Guests())]))
        try:
            await asyncio.sleep(0.2)
            assert await _ask(await edge.connect()) == SERVED
            (one,) = server.server_state.connections
            _low, high = one.transport.get_write_buffer_limits()  # type: ignore[union-attr]
            assert high == 64 * 1024
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 10)


@pytest.mark.parametrize(
    "sent",
    [
        b"not HTTP\r\n\r\n",
        b"GET /login HTTP/1.1\r\n\r\n",
        b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\nContent-Length: 6\r\n\r\nabcdef",
        b"GET / HTTP/1.1\r\nHost: x\r\nX: " + b"a" * 70_000,
    ],
    ids=["not HTTP", "no Host", "two lengths", "a header without an end"],
)
async def test_uvicorns_own_answer_has_the_gates_headers(edge: Edge, sent: bytes) -> None:
    """The gate never sees what is not a request."""
    async with edge.open():
        reader, writer = await edge.connect()
        writer.write(sent)
        answer = await asyncio.wait_for(reader.read(), 5)
    head, _, body = answer.partition(b"\r\n\r\n")
    status, *lines = head.lower().split(b"\r\n")
    assert status == b"http/1.1 400 bad request"
    assert {(b"%b: %b" % header).lower() for header in HEADERS} <= set(lines)
    assert b"connection: close" in lines
    assert body == b"Invalid HTTP request received."


def test_the_owner_and_a_few_strangers_fit() -> None:
    assert SHARE >= 12, "a browser opens six, and two may stand behind one address"
    assert OPEN >= 4 * SHARE
