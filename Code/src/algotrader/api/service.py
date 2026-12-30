"""api-server: what must be true before it listens, and how it runs (E17-S01).

**In order,** and a failure at any step is a refusal that names it, with nothing
listening: :func:`prepare` judges the settings, the two secrets, the certificate,
the addresses and the vendored files, and reports every fault at once;
:func:`check_store` proves the login tables answer; only then are sockets opened,
every one of them wrapped in the TLS context :mod:`~algotrader.api.tls` proved.
No setting turns TLS off, and no argument here takes a socket without a
:class:`~algotrader.api.tls.Certificate`.

**While it runs** a database that stops answering is a 503 on every page
(``gate.py``) and a DEGRADED heartbeat, which refuses new entries: the page that
will hold the kill switch is part of the system being whole (``common/health.py``).
An expired certificate is the same, because the phone will refuse it. Redis is
where the heartbeat goes and nothing else, so losing it costs entries, not pages.

**uvicorn's own behaviour, turned off where it would be a hole.**
``proxy_headers``: it would believe ``X-Forwarded-For`` from 127.0.0.1, and there
is no proxy. Its logging configuration: it installs handlers that bypass the
redacting pipeline. Its access log: a line per request, with the query string.
Its signal handlers: the entrypoint's ``stop`` event is the one way to stop. Its
warning for every request it cannot read stays, within a bound (``common/logbudget.py``).
What it has no setting for - how many connections, and for how long - is in
``connections.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import socket
import ssl
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import uvicorn
from starlette.types import ASGIApp

from algotrader.api.assets import Asset, AssetError, load_assets
from algotrader.api.connections import Connection, Door, Guests, Server
from algotrader.api.keyring import Keyring, KeyringError
from algotrader.api.listeners import HostFacts, Listener, ListenRefusedError, plan_listeners
from algotrader.api.login import DATABASE_SECONDS, SERVICE, Login
from algotrader.api.settings import DashboardSettings, SettingsRefusedError
from algotrader.api.tls import Certificate, TlsRefusedError, server_tls
from algotrader.api.totp import TotpSecretError, check_secret
from algotrader.common.audit_ahead import AheadWriter
from algotrader.common.db.limits import within
from algotrader.common.health import HEARTBEAT_INTERVAL_SECONDS, HeartbeatWriter, ServiceState
from algotrader.common.logbudget import LogBudget, budgeted
from algotrader.common.secrets import SecretsProvider, SecretString
from algotrader.common.tasks import end_task

__all__ = [
    "SESSION_SECRET",
    "TLS_KEY_PASSWORD",
    "TOTP_SECRET",
    "DashboardRefusedError",
    "Heart",
    "Prepared",
    "check_store",
    "login_secrets",
    "prepare",
    "serve",
]

log = logging.getLogger(__name__)

SESSION_SECRET: Final = "DASHBOARD_SESSION_SECRET"  # noqa: S105 - the variable's name
TOTP_SECRET: Final = "DASHBOARD_TOTP_SECRET"  # noqa: S105 - the variable's name
TLS_KEY_PASSWORD: Final = "DASHBOARD_TLS_KEY_PASSWORD"  # noqa: S105 - the variable's name
_GRACE_SECONDS: Final = 5


class DashboardRefusedError(Exception):
    """The dashboard may not start. ``reasons`` names each thing that is wrong."""

    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = tuple(reasons)
        super().__init__("; ".join(self.reasons))


@dataclass(frozen=True)
class Prepared:
    settings: DashboardSettings
    keyring: Keyring
    totp_secret: SecretString
    certificate: Certificate
    listeners: tuple[Listener, ...]
    assets: Mapping[str, Asset]


def login_secrets(secrets: SecretsProvider) -> tuple[Keyring, SecretString]:
    """The two secrets the login rests on, or a refusal naming each missing one."""
    reasons: list[str] = []
    keyring: Keyring | None = None
    session, seed = (secrets.get_optional(name) for name in (SESSION_SECRET, TOTP_SECRET))
    for name, value in ((SESSION_SECRET, session), (TOTP_SECRET, seed)):
        if not value:
            reasons.append(
                f"{name} is not set (`python -m algotrader.api.manage new-secrets` makes one)"
            )
    try:
        keyring = Keyring(session) if session else None
    except KeyringError as exc:
        reasons.append(str(exc))
    try:
        if seed:
            check_secret(seed)
    except TotpSecretError as exc:
        reasons.append(str(exc))
    if reasons or keyring is None or not seed:
        raise DashboardRefusedError(reasons)
    return keyring, seed


def prepare(environ: Mapping[str, str], secrets: SecretsProvider, host: HostFacts) -> Prepared:
    """Everything that can be judged before a datastore is asked, all at once."""
    reasons: list[str] = []
    settings: DashboardSettings | None = None
    certificate: Certificate | None = None
    listeners: tuple[Listener, ...] = ()
    login: tuple[Keyring, SecretString] | None = None
    assets: Mapping[str, Asset] = {}
    try:
        settings = DashboardSettings.from_environment(environ)
    except SettingsRefusedError as exc:
        reasons += exc.reasons
    try:
        login = login_secrets(secrets)
    except DashboardRefusedError as exc:
        reasons += exc.reasons
    try:
        assets = load_assets()
    except AssetError as exc:
        reasons.append(str(exc))
    if settings is not None:
        try:
            certificate = server_tls(
                settings.tls_dir, settings.hostname, secrets.get_optional(TLS_KEY_PASSWORD)
            )
        except TlsRefusedError as exc:
            reasons.append(str(exc))
        try:
            listeners = plan_listeners(settings, host)
        except ListenRefusedError as exc:
            reasons.append(str(exc))
    if reasons or settings is None or certificate is None or login is None or not listeners:
        raise DashboardRefusedError(reasons)
    return Prepared(settings, *login, certificate, listeners, assets)


def audit_directory(environ: Mapping[str, str]) -> Path:
    """Where audit entries wait: in the process's one writable directory (in compose, the
    volume at ``/app/data``)."""
    return Path(environ.get("ALGOTRADER_DATA_DIR", "data")) / "audit_buffer_api"


def manage_audit_directory(environ: Mapping[str, str]) -> Path:
    """The same for ``python -m algotrader.api.manage``, which runs beside the service."""
    return audit_directory(environ).with_name("audit_buffer_api_manage")


async def check_store(login: Login) -> None:
    """Refuse to start on a database without the login tables, or without an answer."""
    try:
        await login.check()
    except Exception as exc:
        raise DashboardRefusedError(
            [f"the login tables cannot be read ({type(exc).__name__}): run `make migrate`"]
        ) from exc


class Heart:
    """The service's heartbeat: READY only while someone could sign in."""

    def __init__(
        self,
        writer: HeartbeatWriter,
        *,
        login: Login,
        certificate: Certificate,
        audit: AheadWriter,
        manage_audit: AheadWriter,
        clock: Callable[[], dt.datetime],
    ) -> None:
        self._writer = writer
        self._login = login
        self._certificate = certificate
        self._audit = audit
        self._manage_audit = manage_audit
        self._clock = clock
        self._warned_on: dt.date | None = None

    async def _wrong(self, now: dt.datetime) -> list[str]:
        wrong = []
        try:
            await self._login.check()
        except Exception as exc:
            wrong.append(f"nobody can sign in ({type(exc).__name__})")
        try:
            # An entry the chain had no room for is on disk. Without this it would
            # wait there for the next login, which can be days away.
            landed = await within(DATABASE_SECONDS, self._land())
        except Exception:  # time is up; nothing else is raised, and if it were
            landed = False
        if not landed:
            wrong.append("audit entries do not reach the chain")
        if not self._certificate.valid_at(now):
            wrong.append("the TLS certificate has expired")
        elif self._certificate.expires_soon(now) and self._warned_on != now.date():
            self._warned_on = now.date()
            log.warning("the dashboard certificate expires at %s", self._certificate.not_after)
        return wrong

    async def _land(self) -> bool:
        """What waits here, and what a ``manage`` command that was cut off left behind."""
        return await self._audit.land() and await self._manage_audit.land_left()

    async def beat(self) -> None:
        """Say how the service is. Never raises: see ``execution/service.py``."""
        now = self._clock()
        wrong = await self._wrong(now)
        state = ServiceState.DEGRADED if wrong else ServiceState.READY
        try:
            await self._writer.beat(state, now=now, detail="; ".join(wrong) or None)
        except Exception as exc:
            log.warning(
                "heartbeat write failed (%s); the roll-up will read %s as down until one succeeds",
                type(exc).__name__,
                SERVICE,
            )


def _server(app: ASGIApp, certificate: Certificate) -> Server:
    def context(_config: uvicorn.Config, _default: Any) -> ssl.SSLContext:
        return certificate.context

    return Server(
        uvicorn.Config(
            app,
            ssl_context_factory=context,
            http=Connection,
            ws="none",
            lifespan="off",
            log_config=None,
            access_log=False,
            proxy_headers=False,
            server_header=False,
            timeout_graceful_shutdown=_GRACE_SECONDS,
        )
    )


async def serve(
    app: ASGIApp,
    certificate: Certificate,
    sockets: list[socket.socket],
    *,
    beat: Callable[[], Awaitable[None]],
    stop: asyncio.Event,
    beat_every: float = HEARTBEAT_INTERVAL_SECONDS,
) -> None:
    """Serve over TLS, and beat, until ``stop``. Either one failing ends both."""
    server = _server(app, certificate)
    guests = Guests()

    async def stopping() -> None:
        await stop.wait()
        server.should_exit = True

    async def beating() -> None:
        while not stop.is_set():
            await beat()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), beat_every)

    with budgeted(logging.getLogger("uvicorn.error"), LogBudget()):
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(stopping())
            heartbeat = tasks.create_task(beating())
            try:
                await server.serve(sockets=[Door(one, guests) for one in sockets])
            finally:
                stop.set()
                # One that waits for Redis can take half a minute, and the stop
                # has to be over before Docker ends it.
                end_task(heartbeat)
