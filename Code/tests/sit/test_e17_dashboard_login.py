"""SIT: the dashboard as it runs, across a day (E17-S01).

The integration tests ask one question at a time of the login. This runs what
``python -m algotrader.api`` runs - ``_serve``, the production wiring - on a real
TLS socket with a certificate from a CA made for the run, over real PostgreSQL
and Redis, and asks what only the whole can answer: **from the first morning to
the next one, through a restart, an outage of each datastore and an attack while
the owner is signed in, is a page ever served to anyone else - and is the owner
ever left looking at a dashboard that says it is well and is not?**

Two things are not real. The clock is driven. And the one socket is on loopback:
this machine has no WireGuard interface, so the second address, and the port scan
from outside it, are for the owner to check on the VPS.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import re
import socket
import ssl
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import replace
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any

import pytest
import redis.asyncio as aioredis
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from algotrader.api import __main__ as cmd
from algotrader.api import login as login_module
from algotrader.api.connections import SHARE
from algotrader.api.csp import POLICY
from algotrader.api.gate import CSRF_HEADER, SESSION_COOKIE
from algotrader.api.listeners import LOOPBACK, Listener
from algotrader.api.service import DashboardRefusedError, prepare
from algotrader.common.config import load_config
from algotrader.common.db.engine import (
    create_engine_from_url,
    create_session_factory,
    dispose,
    read_only,
    unit_of_work,
)
from algotrader.common.health import HeartbeatHealth
from algotrader.common.redis import keys
from algotrader.common.secrets import EnvSecretsProvider
from tests.dashboard import (
    HOSTNAME,
    Authenticator,
    Browser,
    Cable,
    Clock,
    Reply,
    Site,
    free_port,
    fresh_key,
    fresh_seed,
    make_ca,
    over_tls,
    reset_login_tables,
    totp_now,
    write_tls,
    wrong_code,
)

pytestmark = [pytest.mark.integration]


class _VpnUp:
    def in_container(self) -> bool:
        return False

    def wireguard_address(self, interface: str) -> IPv4Address:
        return IPv4Address("10.8.0.1")


class World:
    """The host: its datastores, its certificate, its secrets - and the service."""

    def __init__(self, database: Cable, redis: Cable, tls: Path, clock: Clock) -> None:
        self.database = database
        self.redis = redis
        self.clock = clock
        self.seed = fresh_seed()
        self.key = fresh_key()
        self.port = free_port()
        self.tls = tls
        self._stop: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None

    # -- the service --------------------------------------------------------

    def caught(self, stop: asyncio.Event) -> None:
        """What ``stop_on_signals`` is given, which this stands in for."""
        self._stop = stop

    async def start(self) -> None:
        prepared = prepare(
            {
                "DASHBOARD_HOSTNAME": HOSTNAME,
                "DASHBOARD_WIREGUARD_ADDRESS": "10.8.0.1",
                "DASHBOARD_TLS_DIR": str(self.tls),
            },
            EnvSecretsProvider(),
            _VpnUp(),
        )
        prepared = replace(
            prepared,
            settings=prepared.settings.model_copy(update={"port": self.port}),
            listeners=(Listener(LOOPBACK, self.port),),
        )
        self._task = asyncio.create_task(cmd._serve(load_config(), EnvSecretsProvider(), prepared))
        # In a thread: a refused connection takes Windows half a second to report,
        # and this loop is the one the service is starting on.
        while not await asyncio.to_thread(self.listening):
            if self._task.done():
                await self._task  # raises what stopped it
                raise AssertionError("the service ended before it listened")
            await asyncio.sleep(0.02)

    async def stop(self) -> None:
        assert self._stop is not None and self._task is not None
        self._stop.set()
        await asyncio.wait_for(self._task, 15)
        self._task = None

    async def ensure_stopped(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def listening(self, address: str = "127.0.0.1") -> bool:
        with socket.socket() as probe:
            probe.settimeout(0.5)
            return probe.connect_ex((address, self.port)) == 0

    # -- the owner ----------------------------------------------------------

    @property
    def authority(self) -> str:
        return f"{HOSTNAME}:{self.port}"

    def browser(self) -> Browser:
        return Browser(over_tls(HOSTNAME, self.port, self.tls / "ca.crt"), authority=self.authority)

    def code(self) -> str:
        return totp_now(self.seed, self.clock)

    async def is_healthy(self, redis_url: str) -> str | None:
        """What the risk engine's health gate would say of this service."""
        client = aioredis.Redis.from_url(redis_url, decode_responses=True)
        try:
            unhealthy = await HeartbeatHealth(client).unhealthy_services(now=self.clock())
            return next((u for u in unhealthy or () if u.startswith("api-server")), None)
        finally:
            await client.aclose()

    async def until(self, true: Callable[[], object], seconds: float = 10) -> None:
        async with asyncio.timeout(seconds):
            while True:
                answer = true()
                if asyncio.iscoroutine(answer):
                    answer = await answer
                if answer:
                    return
                await asyncio.sleep(0.05)


@pytest.fixture
async def world(
    deployed_database: dict[str, str],
    redis_url: str,
    redis_client: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[World]:
    reset_login_tables(deployed_database["owner"])
    clock = Clock()
    database, redis = Cable(deployed_database["svc"]), Cable(redis_url)
    built = World(database, redis, write_tls(tmp_path / "tls", make_ca()), clock)
    await database.plug()
    await redis.plug()
    monkeypatch.setenv("DATABASE_URL", database.url)
    monkeypatch.setenv("REDIS_URL", redis.url)
    monkeypatch.setenv("ALGOTRADER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DASHBOARD_TOTP_SECRET", built.seed.reveal())
    monkeypatch.setenv("DASHBOARD_SESSION_SECRET", built.key.reveal())
    monkeypatch.setattr(cmd, "_utc_now", clock)
    monkeypatch.setattr(cmd, "stop_on_signals", built.caught)
    monkeypatch.setattr(cmd, "serve_dashboard", _beating_fast(cmd.serve_dashboard))
    yield built
    await built.ensure_stopped()
    await database.pull()
    await redis.pull()


def _beating_fast(serve: Callable[..., object]) -> Callable[..., object]:
    return lambda *a, **k: serve(*a, **k, beat_every=0.1)


async def _enrol(world: World, browser: Browser) -> Authenticator:
    """The code comes from ``manage enrol``: another process, over the same tables."""
    engine = create_engine_from_url(world.database.url)
    try:
        host = Site(
            create_session_factory(engine), clock=world.clock, seed=world.seed, key=world.key
        )
        code = (await host.login.mint_enrolment_code()).reveal()
    finally:
        await dispose(engine)
    passkey = Authenticator(f"https://{world.authority}")
    reply = await browser.add_passkey(passkey, code, "phone")
    assert reply.status == 204, reply.text
    return passkey


async def test_from_one_morning_to_the_next(
    world: World, redis_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    # 08:00. The service starts, and says it is well.
    await world.start()
    await world.until(lambda: _healthy(world, redis_url))

    # The owner's phone opens the address, signs in with the code, and adds itself.
    phone = world.browser()
    assert (await phone.get("/")).header("location") == "/login"
    page = await phone.open_login()
    assert page.status == 200
    assert page.header("content-security-policy") == POLICY
    assert (await phone.sign_in_with_code(world.code())).status == 204
    passkey = await _enrol(world, phone)
    assert (await phone.post_form("/logout")).status == 204
    assert (await phone.get("/")).status == 303

    # From now on it is a fingerprint.
    assert (await phone.sign_in_with_passkey(passkey)).status == 204
    assert "Signed in by passkey" in (await phone.get("/")).text

    # 11:00. Someone on the VPN guesses. The owner stays signed in throughout.
    world.clock.advance(hours=3)
    stranger = world.browser()
    statuses = [
        (await stranger.sign_in_with_code(wrong_code(world.seed, world.clock))).status
        for _ in range(8)
    ]
    assert statuses == [401] * 4 + [429] * 4
    assert (await phone.get("/")).status == 200

    # 11:05. The service is restarted. The lock holds, and so does the session.
    world.clock.advance(minutes=5)
    await world.stop()
    assert not world.listening()
    await world.start()
    assert (await world.browser().sign_in_with_code(world.code())).status == 429
    assert (await world.browser().sign_in_with_passkey(passkey)).status == 429
    assert (await phone.get("/")).status == 200

    # 11:15. The lock ends by itself.
    world.clock.advance(minutes=10)
    laptop = world.browser()
    assert (await laptop.sign_in_with_code(world.code())).status == 204

    # 20:00. Twelve hours from the phone's login, to the second, whatever it did.
    world.clock.now = dt.datetime(2026, 12, 24, 14, 29, 59, tzinfo=dt.UTC)
    assert (await phone.get("/")).status == 200
    world.clock.advance(seconds=1)
    assert (await phone.get("/")).status == 303
    assert (await laptop.get("/")).status == 200, "its own twelve hours are not up"

    # The next morning: everyone signs in again, and nothing secret was logged.
    world.clock.advance(hours=12)
    assert (await laptop.get("/")).status == 303
    assert (await phone.sign_in_with_passkey(passkey)).status == 204
    await world.stop()
    secrets = [world.seed.reveal(), world.key.reveal(), phone.cookies[SESSION_COOKIE]]
    assert "api-server serves https://" in caplog.text, "control: this text is searched"
    assert [s[:4] for s in secrets if s in caplog.text] == []


async def _healthy(world: World, redis_url: str) -> bool:
    return await world.is_healthy(redis_url) is None


async def test_each_datastore_goes_and_comes_back(
    world: World, redis_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    await world.start()
    browser = world.browser()
    assert (await browser.sign_in_with_code(world.code())).status == 204
    await world.until(lambda: _healthy(world, redis_url))

    # PostgreSQL goes. Nobody is shown anything, the owner included, and the
    # risk engine is told that this service is not whole.
    await world.database.pull()
    for path in ("/", "/passkeys", "/login"):
        reply = await browser.get(path)
        assert reply.status == 503, path
        assert "<" not in reply.text
        assert reply.header("content-security-policy") == POLICY
    stranger = world.browser()
    assert (await stranger.get("/")).status == 303, "no cookie: nothing to look up"
    world.clock.advance(seconds=30)
    await world.until(lambda: _says(world, redis_url, "DEGRADED"), 20)

    # It comes back, without a restart, and the session is where it was.
    await world.database.plug()
    await world.until(lambda: _serves(browser), 20)
    await world.until(lambda: _healthy(world, redis_url), 20)

    # Redis goes. The pages stay - that is where the way to halt will be - and
    # the missing heartbeat refuses entries once the last one is thirty seconds old.
    await world.redis.pull()
    await asyncio.sleep(0.5)
    assert (await browser.get("/")).status == 200
    world.clock.advance(seconds=31)
    assert await world.is_healthy(redis_url) is not None
    await world.redis.plug()
    await world.until(lambda: _healthy(world, redis_url), 20)
    await world.stop()


async def _in_time(asked: Coroutine[Any, Any, Reply], limit: float) -> Reply:
    """``asked``, a page and then an answer, each of which has ``limit`` seconds."""
    return await asyncio.wait_for(asked, 2 * limit + 3)


async def test_a_database_that_accepts_and_says_nothing(
    world: World, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not closed, not refused: silent. Every wait still ends at its limit."""
    await world.start()
    browser = world.browser()
    assert (await browser.sign_in_with_code(world.code())).status == 204
    await world.until(lambda: _healthy(world, redis_url))
    world.clock.advance(seconds=30)
    stranger = world.browser()
    await stranger.open_login()

    world.database.silence()
    with monkeypatch.context() as hurried:
        hurried.setattr(login_module, "DATABASE_SECONDS", 1.0)
        assert (await _in_time(browser.get("/"), 1.0)).status == 503
        for _ in range(3):  # and the turn is given up each time
            reply = await _in_time(stranger.sign_in_with_code(world.code()), 1.0)
            assert reply.status == 503
        await world.until(lambda: _says(world, redis_url, "DEGRADED"), 20)

    await world.database.plug()
    await world.until(lambda: _serves(browser), 20)
    assert (await stranger.sign_in_with_code(world.code())).status == 204, "control"
    await world.until(lambda: _healthy(world, redis_url), 20)
    await world.stop()


async def test_a_dead_pooled_connection_costs_one_attempt(
    world: World, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New connections are healthy, and the login must reach them."""
    monkeypatch.setattr(login_module, "DATABASE_SECONDS", 2.0)
    await world.start()
    await world.until(lambda: _healthy(world, redis_url))
    browser = world.browser()
    await browser.open_login()

    dead = world.database.kill_open()
    assert dead >= 1, "control: there was one in the pool"
    statuses = []
    for _ in range(dead + 1):
        reply = await _in_time(browser.sign_in_with_code(world.code()), 2.0)
        statuses.append(reply.status)
        if reply.status == 204:
            break
    assert statuses[-1] == 204, statuses
    assert set(statuses[:-1]) <= {503}
    await world.stop()


async def test_a_stop_while_the_chain_is_locked_keeps_the_entry(
    world: World, redis_url: str, deployed_database: dict[str, str]
) -> None:
    """Another service holds the audit chain while the owner signs in and the host
    restarts. The stop is in time, and the entry lands by the next heartbeat."""
    engine = create_engine_from_url(deployed_database["svc"])
    factory = create_session_factory(engine)
    entries = text(
        "SELECT count(*) FROM decision_log WHERE stage = 'DASHBOARD_LOGIN'"
        " AND payload->>'signed_in_at' IS NULL AND outcome = 'GRANTED'"
    )

    async def recorded() -> int:
        async with read_only(factory) as db:
            return int((await db.execute(entries)).scalar_one())

    try:
        before = await recorded()
        await world.start()
        browser = world.browser()
        async with unit_of_work(factory) as other:
            await other.execute(text("SELECT pg_advisory_xact_lock(hashtext('audit_chain'))"))
            assert (await browser.sign_in_with_code(world.code())).status == 204
            world.clock.advance(seconds=30)
            await world.until(lambda: _says(world, redis_url, "DEGRADED"), 20)
            await world.stop()
            assert await recorded() == before, "control: nothing could be written"
        await world.start()
        await world.until(lambda: _healthy(world, redis_url), 20)
        assert await recorded() == before + 1
        await world.stop()
    finally:
        await dispose(engine)


async def _serves(browser: Browser) -> bool:
    return (await browser.get("/")).status == 200


async def _says(world: World, redis_url: str, state: str) -> bool:
    client = aioredis.Redis.from_url(redis_url, decode_responses=True)
    try:
        raw = await client.get(str(keys.health("api-server")))
    finally:
        await client.aclose()
    return raw is not None and json.loads(raw)["state"] == state


def _this_hosts_addresses() -> set[str]:
    """Every IPv4 address this machine answers to, besides the one it serves on."""
    named = {a for a in socket.gethostbyname_ex(socket.gethostname())[2] if ":" not in a}
    return (named | {"127.0.0.2"}) - {"127.0.0.1"}


async def test_the_socket_answers_on_one_address_and_only_in_tls(world: World) -> None:
    """AC1, as far as one machine can show it. The scan from outside is the owner's."""
    await world.start()
    others = _this_hosts_addresses()
    assert others, "control: there is another address to try"
    assert world.listening(), "control: the port is open where it should be"
    assert {a for a in others if world.listening(a)} == set()

    # Plain HTTP is never answered with anything at all.
    def in_the_clear() -> bytes:
        with socket.create_connection(("127.0.0.1", world.port), timeout=5) as raw:
            raw.sendall(f"GET /login HTTP/1.1\r\nHost: {world.authority}\r\n\r\n".encode())
            raw.shutdown(socket.SHUT_WR)
            got = b""
            with contextlib.suppress(OSError):
                while data := raw.recv(4096):
                    got += data
            return got

    answer = await asyncio.to_thread(in_the_clear)
    assert b"HTTP/" not in answer and b"html" not in answer.lower()

    # A client without the owner's CA is not fooled, nor one asking another name.
    def handshake(context: ssl.SSLContext, name: str) -> str | None:
        with socket.create_connection(("127.0.0.1", world.port), timeout=5) as raw:
            with context.wrap_socket(raw, server_hostname=name) as tls:
                return tls.version()

    trusting = ssl.create_default_context(cafile=str(world.tls / "ca.crt"))
    with pytest.raises(ssl.SSLCertVerificationError, match="unable to get local issuer"):
        await asyncio.to_thread(handshake, ssl.create_default_context(), HOSTNAME)
    with pytest.raises(ssl.SSLCertVerificationError, match="Hostname mismatch"):
        await asyncio.to_thread(handshake, trusting, "other.example.test")
    assert await asyncio.to_thread(handshake, trusting, HOSTNAME) == "TLSv1.3"
    await world.stop()


async def test_a_stranger_who_holds_all_they_can_does_not_stop_the_owner(world: World) -> None:
    """About 1,550 connections that said nothing ended the process, and with it
    the heartbeat: no new entry until it was back."""
    await world.start()
    held = []
    try:
        for _ in range(SHARE + 1):
            held.append(
                await asyncio.open_connection("127.0.0.1", world.port, local_addr=("127.0.0.2", 0))
            )
        one_too_many, _writer = held[-1]
        assert await asyncio.wait_for(one_too_many.read(), 5) == b""
        phone = world.browser()
        assert (await phone.sign_in_with_code(world.code())).status == 204
        assert (await phone.get("/")).status == 200
        assert not held[0][0].at_eof(), "control: the others are still there"
    finally:
        for _reader, writer in held:
            writer.close()
    await world.stop()


async def test_a_request_cut_off_half_way_is_not_acted_on(world: World) -> None:
    """The phone loses its signal in the middle of one. Signing out stands in for the
    controls to come: whether it was acted on shows on the next page."""
    await world.start()
    browser = world.browser()
    assert (await browser.sign_in_with_code(world.code())).status == 204
    assert (await browser.get("/")).status == 200

    def cut_off() -> bytes:
        lines = (
            "POST /logout HTTP/1.1",
            f"Host: {world.authority}",
            f"Cookie: {SESSION_COOKIE}={browser.cookies[SESSION_COOKIE]}",
            f"{CSRF_HEADER}: {browser.csrf}",
            "Content-Length: 100",
            "Expect: 100-continue",
        )
        context = ssl.create_default_context(cafile=str(world.tls / "ca.crt"))
        with socket.create_connection(("127.0.0.1", world.port), timeout=5) as raw:
            with context.wrap_socket(raw, server_hostname=HOSTNAME) as tls:
                tls.sendall("\r\n".join((*lines, "", "")).encode())
                go_on = tls.recv(4096)
                tls.sendall(b"half")
        return go_on

    # The server says this when the gate starts to read the body, having let the
    # session and the token through: the connection is cut after that.
    assert b" 100 " in await asyncio.to_thread(cut_off), "control"
    await world.stop()  # which waits for whatever that request set going
    await world.start()
    assert (await browser.get("/")).status == 200
    assert (await browser.post_form("/logout")).status == 204, "control: a whole one is"
    assert (await browser.get("/")).status == 303
    await world.stop()


async def test_a_blocked_script_is_reported_and_logged_once_it_is_safe(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """AC5 over the wire, as a browser posts it: no cookie, no token."""
    await world.start()
    token = "tok" + "en" + "a1b2c3d4" * 4
    report = {
        "csp-report": {
            "document-uri": f"https://{world.authority}/login?request_token={token}",
            "effective-directive": "script-src-elem",
            "blocked-uri": "inline",
        }
    }
    reply = await world.browser().post_json("/csp-report", report)
    assert reply.status == 204
    (line,) = [r.getMessage() for r in caplog.records if "CSP violation" in r.getMessage()]
    assert re.match(r"CSP violation: script-src-elem blocked inline on https://", line)
    assert token not in caplog.text
    await world.stop()


@pytest.mark.parametrize("how", ["gone", "silent"])
async def test_it_will_not_start_over_a_database_that_is_not_there(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Refused at once on Linux; Windows does not tell psycopg, so there it is the
    bound that ends the wait (130 seconds without one, measured 24 Dec 2026)."""
    monkeypatch.setattr(cmd, "_START_SECONDS", 1.0)
    if how == "gone":
        await world.database.pull()
    else:
        world.database.silence()
    with pytest.raises((OperationalError, TimeoutError), match=r"did not answer in 1 s|refused"):
        await asyncio.wait_for(world.start(), 8)
    assert not world.listening()


async def test_it_will_not_start_over_a_database_without_its_tables(
    world: World, deployed_database: dict[str, str]
) -> None:
    import psycopg

    owner = deployed_database["owner"].replace("postgresql+psycopg://", "postgresql://")

    def rename(old: str, new: str) -> None:
        with psycopg.connect(owner) as conn:
            conn.execute(f"ALTER TABLE {old} RENAME TO {new}")
            conn.commit()

    rename("dashboard_login_guard", "dashboard_login_guard_away")
    try:
        with pytest.raises(DashboardRefusedError, match="run `make migrate`"):
            await world.start()
        assert not world.listening()
    finally:
        rename("dashboard_login_guard_away", "dashboard_login_guard")
    await world.start()  # control
    await world.stop()
