"""``python -m algotrader.api`` - api-server, the dashboard (E17-S01).

Exits 0 on a clean stop, 78 when it refuses to start - every setting, secret,
certificate and address it needs is judged before anything listens
(``service.py``) - and 70 when building or running it failed.

``python -m algotrader.api.manage`` holds what is done from the host's shell:
making the secrets, the code that lets a passkey be added, and removing one.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os

from pydantic import ValidationError

from algotrader.api.app import build_app
from algotrader.api.listeners import Host, ListenRefusedError, open_listeners
from algotrader.api.login import DATABASE_SECONDS, SERVICE, Login
from algotrader.api.passkeys import RelyingParty
from algotrader.api.service import (
    DashboardRefusedError,
    Heart,
    Prepared,
    audit_directory,
    check_store,
    manage_audit_directory,
    prepare,
)
from algotrader.api.service import serve as serve_dashboard
from algotrader.common.audit_ahead import AheadWriter
from algotrader.common.config import AppConfig, load_config
from algotrader.common.db.engine import create_session_factory, dispose, open_service_engine
from algotrader.common.db.eventloop import configure_event_loop_policy
from algotrader.common.db.limits import within
from algotrader.common.db.privilege import LeastPrivilegeError
from algotrader.common.entrypoint import refuse, start_process, stop_on_signals, wiring_failed
from algotrader.common.health import HeartbeatWriter
from algotrader.common.redis.client import assert_noeviction, build_client, close
from algotrader.common.secrets import SecretsProvider, build_provider

log = logging.getLogger(__name__)

#: psycopg alone waits 130 seconds for a server that never answers - and on
#: Windows for one that refuses - with nothing said and nothing listening.
_START_SECONDS = 20.0


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


async def _serve(config: AppConfig, secrets: SecretsProvider, prepared: Prepared) -> None:
    try:
        engine = await within(
            _START_SECONDS, open_service_engine(config.database, answer_within=DATABASE_SECONDS)
        )
    except TimeoutError:
        raise TimeoutError(f"PostgreSQL did not answer in {_START_SECONDS:g} s") from None
    except ValueError as exc:  # no DATABASE_URL, and so no password
        raise DashboardRefusedError([f"set DATABASE_URL to the services' login: {exc}"]) from None
    redis_secret = secrets.get_optional("REDIS_PASSWORD")
    redis = build_client(config.redis, redis_secret.reveal() if redis_secret else None)
    try:
        try:
            await assert_noeviction(redis)
        except RuntimeError as exc:
            raise DashboardRefusedError([str(exc)]) from None
        settings = prepared.settings
        factory = create_session_factory(engine)
        # A directory belongs to one program at a time (common/audit_ahead.py).
        audit, manage_audit = (
            AheadWriter(factory, directory=directory, insert_seconds=DATABASE_SECONDS)
            for directory in (audit_directory(os.environ), manage_audit_directory(os.environ))
        )
        login = Login(
            factory,
            keyring=prepared.keyring,
            totp_secret=prepared.totp_secret,
            relying_party=RelyingParty(hostname=settings.hostname, origin=settings.origin),
            audit=audit,
            clock=_utc_now,
        )
        await check_store(login)
        gate, _app = build_app(
            login, settings=settings, keyring=prepared.keyring, assets=prepared.assets
        )
        heart = Heart(
            HeartbeatWriter(redis, service=SERVICE),
            login=login,
            certificate=prepared.certificate,
            audit=audit,
            manage_audit=manage_audit,
            clock=_utc_now,
        )
        stop = asyncio.Event()
        stop_on_signals(stop)
        try:
            sockets = open_listeners(prepared.listeners)
        except ListenRefusedError as exc:
            raise DashboardRefusedError([str(exc)]) from None
        log.info(
            "%s serves %s on %s",
            SERVICE,
            settings.origin,
            ", ".join(f"{one.address}:{one.port}" for one in prepared.listeners),
        )
        try:
            await serve_dashboard(gate, prepared.certificate, sockets, beat=heart.beat, stop=stop)
        finally:
            await login.recorded()
            if lost := audit.not_on_disk():
                log.critical(
                    "%d audit entries did not reach the chain, and the disk does not have them "
                    "whole: they are in this log, at AUDIT DISK UNUSABLE",
                    lost,
                )
            if left := audit.waiting() - lost:
                log.warning("%d audit entries are on disk: they land at the next start", left)
        log.info("%s stopped", SERVICE)
    finally:
        await close(redis)
        await dispose(engine)


def main() -> int:
    # Before any event loop exists: async psycopg refuses Windows' default
    # loop at its first query (SIT-011).
    configure_event_loop_policy()
    start_process(SERVICE)
    try:
        config = load_config()
    except (OSError, ValidationError, ValueError) as exc:
        refuse(SERVICE, [f"the configuration is refused: {exc}"])
    start_process(SERVICE, level=config.system.log_level)
    try:
        secrets = build_provider()
        prepared = prepare(os.environ, secrets, Host())
        asyncio.run(_serve(config, secrets, prepared))
    except DashboardRefusedError as exc:
        refuse(SERVICE, exc.reasons)
    except LeastPrivilegeError as exc:
        refuse(SERVICE, [str(exc)])
    except Exception as exc:
        wiring_failed(SERVICE, exc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
