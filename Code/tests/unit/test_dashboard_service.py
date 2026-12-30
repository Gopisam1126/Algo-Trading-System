"""api-server refuses to start on anything it cannot vouch for (E17-S01, AC1).

Fail closed: no certificate, no WireGuard address, a wildcard or public one, a
secret that is missing or too short, a file that changed, tables that do not
answer. Each is a refusal that names itself, with nothing listening, and there is
no setting under which plain HTTP is served instead.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import logging
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import uuid
from argparse import Namespace
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any, ClassVar

import pytest

from algotrader.api import __main__ as cmd
from algotrader.api import assets as assets_module
from algotrader.api import manage
from algotrader.api import service as service_module
from algotrader.api.listeners import HostFacts, Listener, ListenRefusedError
from algotrader.api.login import DATABASE_SECONDS
from algotrader.api.service import (
    DashboardRefusedError,
    Heart,
    Prepared,
    check_store,
    login_secrets,
    prepare,
    serve,
)
from algotrader.api.tls import Certificate, server_tls
from algotrader.common.audit import AuditEntry
from algotrader.common.audit_ahead import AheadWriter, sole_user
from algotrader.common.config import AppConfig, load_config
from algotrader.common.db.privilege import LeastPrivilegeError
from algotrader.common.entrypoint import EXIT_REFUSED, EXIT_WIRING
from algotrader.common.health import HEARTBEAT_TTL_SECONDS, ServiceState
from algotrader.common.logbudget import BURST
from algotrader.common.secrets import EnvSecretsProvider
from tests.dashboard import HOSTNAME, MORNING, Clock, fresh_key, fresh_seed, make_ca, write_tls

CODE = Path(__file__).resolve().parents[2]
VPN = "10.8.0.1"


class _WireGuardUp:
    def in_container(self) -> bool:
        return False

    def wireguard_address(self, interface: str) -> IPv4Address:
        return IPv4Address(VPN)


class _WireGuardDown(_WireGuardUp):
    def wireguard_address(self, interface: str) -> IPv4Address:
        raise ListenRefusedError(f"no network interface {interface}")


@pytest.fixture
def environ(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Everything a good deployment sets, in this process's environment."""
    for name in list(os.environ):
        if name.startswith("DASHBOARD_"):
            monkeypatch.delenv(name)
    values = {
        "DASHBOARD_HOSTNAME": HOSTNAME,
        "DASHBOARD_WIREGUARD_ADDRESS": VPN,
        "DASHBOARD_TLS_DIR": str(write_tls(tmp_path / "tls", make_ca())),
        "DASHBOARD_SESSION_SECRET": fresh_key().reveal(),
        "DASHBOARD_TOTP_SECRET": fresh_seed().reveal(),
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return values


def _prepare(host: HostFacts | None = None) -> Prepared:
    return prepare(os.environ, EnvSecretsProvider(), host or _WireGuardUp())


def _refusals(host: HostFacts | None = None) -> tuple[str, ...]:
    with pytest.raises(DashboardRefusedError, match=r"\w") as refused:
        _prepare(host)
    return refused.value.reasons


class TestPrepare:
    def test_control_a_good_deployment_is_accepted(self, environ: dict[str, str]) -> None:
        ready = _prepare()
        assert [str(one.address) for one in ready.listeners] == ["127.0.0.1", VPN]
        assert ready.settings.origin == f"https://{HOSTNAME}:8080"
        assert ready.certificate.valid_at(dt.datetime.now(dt.UTC))

    @pytest.mark.parametrize(
        "name",
        [
            "DASHBOARD_HOSTNAME",
            "DASHBOARD_WIREGUARD_ADDRESS",
            "DASHBOARD_TLS_DIR",
            "DASHBOARD_SESSION_SECRET",
            "DASHBOARD_TOTP_SECRET",
        ],
    )
    @pytest.mark.parametrize("value", [None, ""], ids=["absent", "empty"])
    def test_each_missing_value_is_a_refusal_naming_it(
        self,
        environ: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        name: str,
        value: str | None,
    ) -> None:
        if value is None:
            monkeypatch.delenv(name)
        else:
            monkeypatch.setenv(name, value)
        (reason,) = _refusals()
        assert reason.startswith(f"{name} is not set")

    @pytest.mark.parametrize(
        ("name", "value", "said"),
        [
            ("DASHBOARD_WIREGUARD_ADDRESS", "0.0.0.0", "never a wildcard"),
            ("DASHBOARD_WIREGUARD_ADDRESS", "8.8.8.8", "never a wildcard"),
            ("DASHBOARD_WIREGUARD_ADDRESS", "10.8.0.77", "wg0 holds 10.8.0.1"),
            ("DASHBOARD_TLS_DIR", "no/such/place", "cannot read server.crt"),
            ("DASHBOARD_HOSTNAME", "other.example.test", "Hostname mismatch"),
            ("DASHBOARD_HOSTNAME", "10.8.0.1", "WebAuthn accepts no IP address"),
            ("DASHBOARD_CONTAINER_ADDRESS", "172.31.17.2", "this is not a container"),
            ("DASHBOARD_SESSION_SECRET", "too-short", "is 9 characters; at least 32"),
            ("DASHBOARD_TOTP_SECRET", "too-short", "holds 40 bits; at least 128"),
        ],
    )
    def test_each_wrong_value_is_a_refusal(
        self,
        environ: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        name: str,
        value: str,
        said: str,
    ) -> None:
        monkeypatch.setenv(name, value)
        (reason,) = _refusals()
        assert said in reason
        if name.endswith("_SECRET"):
            assert value not in reason

    def test_no_wireguard_is_a_refusal(self, environ: dict[str, str]) -> None:
        assert _refusals(_WireGuardDown()) == ("no network interface wg0",)

    def test_a_changed_asset_is_a_refusal(
        self, environ: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(assets_module, "HTMX_SHA256", "0" * 64)
        (reason,) = _refusals()
        assert "is not htmx" in reason

    def test_every_fault_is_reported_at_once(
        self, environ: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DASHBOARD_TLS_DIR", "no/such/place")
        monkeypatch.delenv("DASHBOARD_TOTP_SECRET")
        monkeypatch.setenv("DASHBOARD_SESSION_SECRET", "short")
        assert len(_refusals(_WireGuardDown())) == 4

    def test_the_secrets_are_not_in_what_it_returns(self, environ: dict[str, str]) -> None:
        shown = repr(_prepare())
        assert environ["DASHBOARD_SESSION_SECRET"] not in shown
        assert environ["DASHBOARD_TOTP_SECRET"] not in shown

    def test_an_encrypted_keys_password_is_read(
        self, environ: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        password = "pass" + "-made-for-this-test"
        write_tls(tmp_path / "tls", make_ca(), key_password=password)
        assert "DASHBOARD_TLS_KEY_PASSWORD is not set" in _refusals()[0]
        monkeypatch.setenv("DASHBOARD_TLS_KEY_PASSWORD", password)
        _prepare()


def test_nothing_can_serve_without_a_certificate() -> None:
    """There is one server, and it takes a Certificate: only ``server_tls`` makes
    one, and only of a certificate a browser accepted."""
    assert inspect.signature(serve).parameters["certificate"].default is inspect.Parameter.empty
    source = "".join(p.read_text(encoding="utf-8") for p in (CODE / "src").rglob("*.py"))
    assert len(re.findall(r"uvicorn\.Config\(", source)) == 1
    assert len(re.findall(r"\buvicorn\.run\(", source)) == 0
    assert len(re.findall(r"\breturn Certificate\(", source)) == 1


def test_uvicorn_is_told_what_the_module_says(tmp_path: Path) -> None:
    certificate = server_tls(write_tls(tmp_path, make_ca()), HOSTNAME, None)
    config = service_module._server(_nothing, certificate).config
    config.load()
    assert config.ssl is certificate.context
    assert config.proxy_headers is False, "X-Forwarded-For would name the client"
    assert config.access_log is False
    assert config.log_config is None
    assert config.server_header is False


async def _nothing(_scope: Any, _receive: Any, _send: Any) -> None:
    raise AssertionError("not called")


class _Login:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def check(self) -> None:
        if self.error is not None:
            raise self.error


class _Audit:
    def __init__(
        self, landed: bool = True, seconds: float = 0, error: Exception | None = None
    ) -> None:
        self._landed = landed
        self._seconds = seconds
        self._error = error

    async def land(self) -> bool:
        await asyncio.sleep(self._seconds)
        if self._error is not None:
            raise self._error
        return self._landed

    land_left = land


class _Writer:
    def __init__(self) -> None:
        self.beats: list[tuple[ServiceState, str | None]] = []
        self.error: Exception | None = None

    async def beat(self, state: ServiceState, *, now: dt.datetime, detail: str | None) -> None:
        if self.error is not None:
            raise self.error
        self.beats.append((state, detail))


class TestTheHeartbeat:
    """READY only while someone could sign in and act."""

    def _heart(
        self,
        *,
        login: _Login | None = None,
        expires: dt.timedelta,
        audit: _Audit | None = None,
        manage_audit: _Audit | None = None,
    ) -> tuple[Heart, _Writer, Clock]:
        clock, writer = Clock(), _Writer()
        certificate = Certificate(None, MORNING + expires)  # type: ignore[arg-type]
        heart = Heart(
            writer,  # type: ignore[arg-type]
            login=login or _Login(),  # type: ignore[arg-type]
            certificate=certificate,
            audit=audit or _Audit(),  # type: ignore[arg-type]
            manage_audit=manage_audit or _Audit(),  # type: ignore[arg-type]
            clock=clock,
        )
        return heart, writer, clock

    async def test_ready_when_all_is_well(self) -> None:
        heart, writer, _ = self._heart(expires=dt.timedelta(days=90))
        await heart.beat()
        assert writer.beats == [(ServiceState.READY, None)]

    async def test_each_thing_that_makes_it_degraded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(service_module, "DATABASE_SECONDS", 0.2)
        ninety = dt.timedelta(days=90)
        for facts, said in (
            ({"login": _Login(OSError("down")), "expires": ninety}, "nobody can sign in (OSError)"),
            ({"audit": _Audit(landed=False), "expires": ninety}, "do not reach the chain"),
            ({"audit": _Audit(seconds=60), "expires": ninety}, "do not reach the chain"),
            ({"audit": _Audit(error=OSError()), "expires": ninety}, "do not reach the chain"),
            ({"manage_audit": _Audit(landed=False), "expires": ninety}, "do not reach the chain"),
            ({"expires": dt.timedelta(0)}, "certificate has expired"),
        ):
            heart, writer, _ = self._heart(**facts)  # type: ignore[arg-type]
            await heart.beat()
            ((state, detail),) = writer.beats
            assert state is ServiceState.DEGRADED
            assert said in str(detail)

    async def test_an_expiry_ahead_is_said_once_a_day(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        heart, writer, clock = self._heart(expires=dt.timedelta(days=30, seconds=1))
        await heart.beat()
        assert caplog.messages == []
        for _ in range(3):
            clock.advance(hours=12)
            await heart.beat()
            await heart.beat()
        assert len(caplog.messages) == 2
        assert "certificate expires at 2027-01-23" in caplog.text
        assert {state for state, _ in writer.beats} == {ServiceState.READY}

    async def test_redis_being_down_does_not_stop_the_pages(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        heart, writer, _ = self._heart(expires=dt.timedelta(days=90))
        writer.error = ConnectionError("redis is down")
        await heart.beat()
        assert "heartbeat write failed (ConnectionError)" in caplog.text

    async def test_it_lands_what_a_command_on_the_host_left(self, tmp_path: Path) -> None:
        """One that was cut off after its COMMIT, and that nobody runs again."""

        class Chain(AheadWriter):
            rows: ClassVar[list[str]] = []

            async def _insert(self, entry: AuditEntry) -> str:
                self.rows.append(entry.outcome)
                return "hash"

            async def _there(self, entry: AuditEntry) -> bool:
                return entry.outcome in self.rows

        def writer() -> Chain:
            return Chain(None, directory=tmp_path / "manage", insert_seconds=5)  # type: ignore[arg-type]

        heart, beats, _ = self._heart(
            expires=dt.timedelta(days=90),
            manage_audit=writer(),  # type: ignore[arg-type]
        )
        await heart.beat()
        assert not (tmp_path / "manage").exists(), "control: it makes nothing there"
        with sole_user(tmp_path / "manage"):
            writer().intend([AuditEntry(uuid.uuid4(), "X", "ENDED", "test", {})])
            await heart.beat()
            assert Chain.rows == [], "that command is still at work"
        await heart.beat()
        assert Chain.rows == ["NOT_KNOWN"]
        assert {state for state, _ in beats.beats} == {ServiceState.READY}

    def test_it_beats_well_inside_the_time_to_live(self) -> None:
        every = inspect.signature(serve).parameters["beat_every"].default
        assert every * 2 < HEARTBEAT_TTL_SECONDS


async def test_tables_that_do_not_answer_are_a_refusal() -> None:
    await check_store(_Login())  # type: ignore[arg-type]
    with pytest.raises(DashboardRefusedError, match="run `make migrate`"):
        await check_store(_Login(LookupError("no such table")))  # type: ignore[arg-type]


def test_a_missing_pair_of_secrets_names_both(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DASHBOARD_SESSION_SECRET", "DASHBOARD_TOTP_SECRET"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(DashboardRefusedError, match="new-secrets") as refused:
        login_secrets(EnvSecretsProvider())
    assert len(refused.value.reasons) == 2


# -- the command -------------------------------------------------------------


@pytest.fixture
def quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """``start_process`` would replace pytest's own handlers for later tests."""
    monkeypatch.setattr(cmd, "start_process", lambda *a, **k: None)
    monkeypatch.setattr(cmd, "configure_event_loop_policy", lambda: None)
    monkeypatch.setattr(cmd, "prepare", lambda *a: "prepared")


def _serving(monkeypatch: pytest.MonkeyPatch, error: Exception | None) -> None:
    async def serving(_config: AppConfig, _secrets: object, prepared: object) -> None:
        assert prepared == "prepared"
        if error is not None:
            raise error

    monkeypatch.setattr(cmd, "_serve", serving)


class TestMain:
    @pytest.mark.parametrize(
        ("error", "code", "said"),
        [
            (DashboardRefusedError(["no table"]), EXIT_REFUSED, "refused to start: no table"),
            (LeastPrivilegeError("owns the audit"), EXIT_REFUSED, "owns the audit"),
            (RuntimeError("a broken wire"), EXIT_WIRING, "RuntimeError: a broken wire"),
        ],
        ids=["refused", "least-privilege", "anything-else"],
    )
    def test_each_failure_has_its_code(
        self,
        quiet: None,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        error: Exception,
        code: int,
        said: str,
    ) -> None:
        _serving(monkeypatch, error)
        with pytest.raises(SystemExit) as raised:
            cmd.main()
        assert raised.value.code == code
        assert said in caplog.text

    def test_a_clean_stop_is_0(self, quiet: None, monkeypatch: pytest.MonkeyPatch) -> None:
        _serving(monkeypatch, None)
        assert cmd.main() == 0

    def test_a_refused_configuration(
        self, quiet: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def bad() -> AppConfig:
            raise ValueError("risk.capital must be positive")

        monkeypatch.setattr(cmd, "load_config", bad)
        with pytest.raises(SystemExit) as raised:
            cmd.main()
        assert raised.value.code == EXIT_REFUSED
        assert "the configuration is refused: risk.capital" in caplog.text


class TestServeReleasesEverything:
    """``_serve`` refuses before a socket opens, and closes both stores each time."""

    @pytest.fixture
    def wired(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
        said: list[str] = []

        async def engine(_db: object, *, answer_within: float) -> str:
            assert answer_within == DATABASE_SECONDS
            return "engine"

        def noted(what: str) -> Callable[..., Any]:
            async def note(*_a: object, **_k: object) -> None:
                said.append(what)

            return note

        def opened(_listeners: object) -> list[Any]:
            said.append("listening")
            return []

        monkeypatch.setenv("ALGOTRADER_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(cmd, "open_service_engine", engine)
        monkeypatch.setattr(cmd, "create_session_factory", lambda _e: None)
        monkeypatch.setattr(cmd, "build_client", lambda *_a: None)
        monkeypatch.setattr(cmd, "assert_noeviction", noted("redis checked"))
        monkeypatch.setattr(cmd, "check_store", noted("tables checked"))
        monkeypatch.setattr(cmd, "open_listeners", opened)
        monkeypatch.setattr(cmd, "serve_dashboard", noted("served"))
        monkeypatch.setattr(cmd.Login, "recorded", noted("audit entries written"))
        monkeypatch.setattr(cmd, "close", noted("redis closed"))
        monkeypatch.setattr(cmd, "dispose", noted("engine closed"))
        monkeypatch.setattr(cmd, "stop_on_signals", lambda _stop: None)
        return said

    @pytest.mark.parametrize(
        ("waiting", "only_here", "said"),
        [
            (0, 0, []),
            (2, 0, ["2 audit entries are on disk"]),
            (3, 1, ["1 audit entries did not reach the chain", "2 audit entries are on disk"]),
            (1, 1, ["1 audit entries did not reach the chain"]),
        ],
    )
    async def test_a_stop_says_where_the_entries_are_that_did_not_land(
        self,
        environ: dict[str, str],
        wired: list[str],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        waiting: int,
        only_here: int,
        said: list[str],
    ) -> None:
        """It said that all were on disk, also of those the disk had not taken (third look, L4)."""
        monkeypatch.setattr(cmd.AheadWriter, "waiting", lambda _self: waiting)
        monkeypatch.setattr(cmd.AheadWriter, "not_on_disk", lambda _self: only_here)
        await cmd._serve(load_config(), EnvSecretsProvider(), _prepare())
        lines = [r.getMessage() for r in caplog.records if "audit entries" in r.getMessage()]
        assert [line.startswith(start) for line, start in zip(lines, said, strict=True)] == [
            True
        ] * len(said)

    async def test_in_order(self, environ: dict[str, str], wired: list[str]) -> None:
        await cmd._serve(load_config(), EnvSecretsProvider(), _prepare())
        assert wired == [
            "redis checked",
            "tables checked",
            "listening",
            "served",
            "audit entries written",
            "redis closed",
            "engine closed",
        ]

    async def test_and_when_serving_fails(
        self, environ: dict[str, str], wired: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fails(*_args: object, **_facts: object) -> None:
            raise OSError("the socket went away")

        monkeypatch.setattr(cmd, "serve_dashboard", fails)
        with pytest.raises(OSError, match="went away"):
            await cmd._serve(load_config(), EnvSecretsProvider(), _prepare())
        assert wired[-3:] == ["audit entries written", "redis closed", "engine closed"]

    @pytest.mark.parametrize(
        ("step", "error", "said"),
        [
            ("open_service_engine", ValueError("no password"), "set DATABASE_URL"),
            ("assert_noeviction", RuntimeError("allkeys-lru"), "allkeys-lru"),
            ("check_store", DashboardRefusedError(["no table"]), "no table"),
        ],
    )
    async def test_a_store_that_is_wrong_refuses_with_nothing_listening(
        self,
        environ: dict[str, str],
        wired: list[str],
        monkeypatch: pytest.MonkeyPatch,
        step: str,
        error: Exception,
        said: str,
    ) -> None:
        async def fails(_arg: object, **_facts: object) -> None:
            raise error

        monkeypatch.setattr(cmd, step, fails)
        with pytest.raises(DashboardRefusedError, match=said):
            await cmd._serve(load_config(), EnvSecretsProvider(), _prepare())
        assert "listening" not in wired and "served" not in wired
        if step != "open_service_engine":
            assert wired[-2:] == ["redis closed", "engine closed"]

    async def test_an_address_that_will_not_bind_is_a_refusal(
        self, environ: dict[str, str], wired: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def taken(_listeners: object) -> list[Any]:
            raise ListenRefusedError("could not listen on 10.8.0.1:8080")

        monkeypatch.setattr(cmd, "open_listeners", taken)
        with pytest.raises(DashboardRefusedError, match="could not listen"):
            await cmd._serve(load_config(), EnvSecretsProvider(), _prepare())
        assert wired[-2:] == ["redis closed", "engine closed"]


@pytest.mark.parametrize(
    "sent",
    [
        b"not HTTP\r\n\r\n",
        b"GET / HTTP/1.1\r\nHost: x\r\nConnection: upgrade\r\nUpgrade: x\r\n\r\n",
    ],
)
async def test_requests_nobody_can_read_are_a_few_log_lines(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, sent: bytes
) -> None:
    """uvicorn writes a line for each, before the gate has seen it."""
    caplog.set_level(logging.INFO)
    certificate = server_tls(write_tls(tmp_path, make_ca()), HOSTNAME, None)
    trusting = ssl.create_default_context(cafile=str(tmp_path / "ca.crt"))
    stop = asyncio.Event()

    async def beat() -> None:
        await asyncio.sleep(0)

    async def closes(_scope: Any, _receive: Any, send: Any) -> None:
        await send(
            {"type": "http.response.start", "status": 204, "headers": [(b"connection", b"close")]}
        )
        await send({"type": "http.response.body"})

    with socket.create_server(("127.0.0.1", 0)) as listening:
        port = listening.getsockname()[1]
        serving = asyncio.create_task(serve(closes, certificate, [listening], beat=beat, stop=stop))
        for _ in range(3 * BURST):
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", port, ssl=trusting, server_hostname=HOSTNAME
            )
            writer.write(sent)
            assert (await reader.read()).startswith(b"HTTP/1.1 ")
            writer.close()
        stop.set()
        await asyncio.wait_for(serving, 10)
    lines = [
        r for r in caplog.records if r.name == "uvicorn.error" and r.levelno >= logging.WARNING
    ]
    assert 0 < len(lines) <= BURST + 2
    assert logging.getLogger("uvicorn.error").filters == [], "the next server has its own"


async def test_a_server_that_fails_ends_the_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not a process that beats READY with nothing listening behind it."""

    async def dies(_self: object, sockets: object = None) -> None:
        raise OSError("the socket went away")

    monkeypatch.setattr(service_module.Server, "serve", dies)
    certificate = server_tls(write_tls(tmp_path, make_ca()), HOSTNAME, None)
    stop = asyncio.Event()

    async def beat() -> None:
        await asyncio.sleep(0)

    with pytest.raises(ExceptionGroup) as ended:
        await asyncio.wait_for(serve(_nothing, certificate, [], beat=beat, stop=stop), 5)
    assert ended.group_contains(OSError, match="the socket went away")
    assert stop.is_set()


async def test_a_heartbeat_that_waits_does_not_hold_up_the_stop(tmp_path: Path) -> None:
    """Redis accepts and says nothing: a beat then takes longer than Docker waits."""
    certificate = server_tls(write_tls(tmp_path, make_ca()), HOSTNAME, None)
    stop, beating = asyncio.Event(), asyncio.Event()

    async def beat() -> None:
        beating.set()
        await asyncio.sleep(3600)

    with socket.create_server(("127.0.0.1", 0)) as listening:
        serving = asyncio.create_task(
            serve(_nothing, certificate, [listening], beat=beat, stop=stop)
        )
        await asyncio.wait_for(beating.wait(), 10)
        stop.set()
        await asyncio.wait_for(serving, 10)


def _process(*args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    """As compose runs it. This process's conftest has already configured what a
    command must configure for itself (SIT-011)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("DASHBOARD_")}
    return subprocess.run(
        [sys.executable, "-m", *args],
        cwd=CODE,
        env={**env, **extra},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_command_refuses_with_nothing_set_naming_all_of_it() -> None:
    done = _process("algotrader.api")
    said = done.stdout + done.stderr
    assert done.returncode == EXIT_REFUSED, said
    assert "api-server refused to start: " in said
    for name in ("HOSTNAME", "WIREGUARD_ADDRESS", "TLS_DIR", "SESSION_SECRET", "TOTP_SECRET"):
        assert f"DASHBOARD_{name} is not set" in said
    assert "Traceback" not in said


def test_the_command_refuses_a_host_that_has_no_such_interface(environ: dict[str, str]) -> None:
    """The real kernel is asked, for a name that no host has."""
    done = _process("algotrader.api", **{**environ, "DASHBOARD_WIREGUARD_INTERFACE": "no-such-wg"})
    said = done.stdout + done.stderr
    assert done.returncode == EXIT_REFUSED, said
    assert "no network interface no-such-wg to be found on this host" in said
    assert "Traceback" not in said
    assert environ["DASHBOARD_SESSION_SECRET"] not in said


class TestManage:
    @pytest.fixture(autouse=True)
    def _own_directory(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Not this checkout's, which every other run of these tests would share."""
        monkeypatch.setenv("ALGOTRADER_DATA_DIR", str(tmp_path))

    def test_it_refuses_without_its_settings(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(manage, "configure_logging", lambda **_k: None)
        for name in ("HOSTNAME", "WIREGUARD_ADDRESS", "TLS_DIR"):
            monkeypatch.delenv(f"DASHBOARD_{name}", raising=False)
        assert manage.main(["enrol"]) == 1
        assert "refused: DASHBOARD_HOSTNAME is not set" in capsys.readouterr().err

    def test_a_database_that_says_nothing_is_a_sentence(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Not a traceback, and not a claim that nothing was done."""

        async def silent(_args: Namespace) -> int:
            raise TimeoutError("no answer within 5 s")

        monkeypatch.setattr(manage, "configure_logging", lambda **_k: None)
        monkeypatch.setattr(manage, "_with_store", silent)
        assert manage.main(["end-sessions"]) == 1
        said = capsys.readouterr().err
        assert "PostgreSQL: no answer within 5 s. It is not known whether" in said

    def test_new_secrets_needs_nothing(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert manage.main(["new-secrets"]) == 0
        printed = capsys.readouterr().out
        link = re.search(
            r"otpauth://totp/Algo%20Trading%3Adashboard\?secret=([A-Z2-7]{32})&", printed
        )
        assert link is not None
        assert f"DASHBOARD_TOTP_SECRET={link.group(1)}\n" in printed

    async def test_its_audit_entry_lands_before_it_ends(
        self, environ: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        said: list[str] = []

        async def engine(_db: object, *, answer_within: float) -> str:
            assert answer_within == DATABASE_SECONDS
            return "engine"

        async def fails(_args: object, _login: object) -> int:
            raise OSError("the terminal went away")

        async def recorded(_login: object) -> None:
            said.append("audit entries written")

        async def closed(_engine: object) -> None:
            said.append("engine closed")

        monkeypatch.setattr(manage, "open_service_engine", engine)
        monkeypatch.setattr(manage, "create_session_factory", lambda _e: None)
        monkeypatch.setattr(manage, "run", fails)
        monkeypatch.setattr(manage.Login, "recorded", recorded)
        monkeypatch.setattr(manage, "dispose", closed)
        with pytest.raises(OSError, match="terminal went away"):
            await manage._with_store(Namespace(command="enrol"))
        assert said == ["audit entries written", "engine closed"]

    @pytest.mark.parametrize("landed", [True, False])
    async def test_an_entry_that_stays_on_disk_is_said(
        self,
        environ: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        landed: bool,
    ) -> None:
        """The owner is there to read it, and may look for the entry."""

        async def engine(_db: object, *, answer_within: float) -> str:
            assert answer_within == DATABASE_SECONDS
            return "engine"

        async def done(*_args: object) -> int:
            return 0

        async def land(_audit: object) -> bool:
            return landed

        monkeypatch.setattr(manage, "open_service_engine", engine)
        monkeypatch.setattr(manage, "create_session_factory", lambda _e: None)
        monkeypatch.setattr(manage, "run", done)
        monkeypatch.setattr(manage.AheadWriter, "land", land)
        monkeypatch.setattr(manage, "dispose", done)
        assert await manage._with_store(Namespace(command="end-sessions")) == 0
        assert ("not in the audit chain yet" in capsys.readouterr().err) is not landed

    def test_a_second_command_at_the_same_time_is_refused(
        self,
        environ: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        async def nothing(_args: Namespace) -> int:
            return 0

        monkeypatch.setattr(manage, "configure_logging", lambda **_k: None)
        monkeypatch.setattr(manage, "_WAIT_SECONDS", 0.0)
        monkeypatch.setattr(manage, "_with_store", nothing)
        with sole_user(tmp_path / "audit_buffer_api_manage"):
            assert manage.main(["end-sessions"]) == 1
        assert "Nothing was done: try again in a minute" in capsys.readouterr().err
        assert manage.main(["end-sessions"]) == 0, "control: once that is over"

    def test_or_waits_for_one_that_is_soon_over(
        self, environ: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        async def nothing(_args: Namespace) -> int:
            return 0

        monkeypatch.setattr(manage, "configure_logging", lambda **_k: None)
        monkeypatch.setattr(manage, "_with_store", nothing)
        with ThreadPoolExecutor(1) as second:
            with sole_user(tmp_path / "audit_buffer_api_manage"):
                asked = second.submit(manage.main, ["end-sessions"])
                time.sleep(0.5)
                assert not asked.done()
            assert asked.result(manage._WAIT_SECONDS) == 0

    def test_there_is_no_command_that_clears_a_lock(self) -> None:
        commands = re.search(r"\{([a-z,-]+)\}", manage._parser().format_usage())
        assert commands is not None
        assert commands.group(1).split(",") == [
            "new-secrets",
            "enrol",
            "passkeys",
            "revoke",
            "end-sessions",
        ]


def test_a_listener_that_is_public_cannot_be_prepared() -> None:
    with pytest.raises(ListenRefusedError, match="refusing to listen"):
        Listener(IPv4Address("203.0.113.7"), 8080)
