"""``python -m algotrader.execution`` - execution-svc (E23-S08).

Builds the service with :func:`~algotrader.execution.composition.build_execution`
and runs it until SIGTERM. Exits 0 on a clean stop, and otherwise with a code
from ``common/entrypoint.py``: 78 when a dependency it needs to run safely is
missing (a refused config, LIVE without a broker session, an empty instrument
master, an unreadable paper account, a login that could rewrite the record,
Redis that may evict), 70 when building or running it failed.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Sequence
from pathlib import Path

import redis as sync_redis
from pydantic import ValidationError

from algotrader.common.calendar import HolidayDataError, MarketCalendar
from algotrader.common.config import AppConfig, load_config
from algotrader.common.db.engine import create_session_factory, dispose, open_service_engine
from algotrader.common.db.eventloop import configure_event_loop_policy
from algotrader.common.db.privilege import LeastPrivilegeError
from algotrader.common.entrypoint import refuse, start_process, stop_on_signals, wiring_failed
from algotrader.common.redis.client import assert_noeviction, build_client, close
from algotrader.common.secrets import build_provider
from algotrader.execution.composition import StartRefusedError, build_execution
from algotrader.execution.service import SERVICE

log = logging.getLogger(__name__)

#: The process's one writable directory (the compose volume at /app/data).
DATA_DIR_VARIABLE = "ALGOTRADER_DATA_DIR"


class _RefusedError(Exception):
    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = tuple(reasons)
        super().__init__("; ".join(self.reasons))


async def _serve(config: AppConfig) -> None:
    secrets = build_provider()
    try:
        # No owner password is read here: a service connects as the services'
        # login through DATABASE_URL, and open_service_engine refuses any other.
        engine = await open_service_engine(config.database)
    except ValueError as exc:  # no DATABASE_URL, and so no password
        raise _RefusedError([f"set DATABASE_URL to the services' login: {exc}"]) from None
    redis_secret = secrets.get_optional("REDIS_PASSWORD")
    password = redis_secret.reveal() if redis_secret else None
    redis = build_client(config.redis, password)
    quotes = sync_redis.Redis.from_url(
        config.redis.dsn(password),
        decode_responses=True,
        socket_timeout=config.redis.socket_timeout_seconds,
        socket_connect_timeout=config.redis.socket_connect_timeout_seconds,
    )
    try:
        try:
            await assert_noeviction(redis)
            calendar = MarketCalendar.from_file()
        except (RuntimeError, HolidayDataError) as exc:
            raise _RefusedError([str(exc)]) from None
        process = await build_execution(
            config,
            factory=create_session_factory(engine),
            redis=redis,
            quotes=quotes,
            calendar=calendar,
            secrets=secrets,
            data_dir=Path(os.environ.get(DATA_DIR_VARIABLE, "data")),
        )
        log.info(
            "%s built over the %s venue (mode %s, autonomy %s)",
            SERVICE,
            process.venue.value,
            config.system.mode.value,
            config.autonomy.level.value,
        )
        stop = asyncio.Event()
        stop_on_signals(stop)
        await process.service.run(process.source, stop)
        log.info("%s stopped", SERVICE)
    finally:
        await close(redis)
        quotes.close()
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
        asyncio.run(_serve(config))
    except (StartRefusedError, _RefusedError) as exc:
        refuse(SERVICE, exc.reasons)
    except LeastPrivilegeError as exc:
        refuse(SERVICE, [str(exc)])
    except Exception as exc:
        wiring_failed(SERVICE, exc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
