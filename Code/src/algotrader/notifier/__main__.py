"""``python -m algotrader.notifier`` - the Telegram bot (E19-S01).

Exits 0 on a clean stop, 78 when it refuses to start or Telegram refuses the bot, and
70 when building or running it failed. ``python -m algotrader.notifier.setup`` finds
the chat id it needs.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging

from pydantic import ValidationError

from algotrader.common.config import AppConfig, load_config
from algotrader.common.entrypoint import refuse, start_process, stop_on_signals, wiring_failed
from algotrader.common.health import HeartbeatWriter
from algotrader.common.redis.client import build_client, close
from algotrader.common.secrets import SecretsProvider, build_provider
from algotrader.notifier.bot import Bot, OwnerMessage
from algotrader.notifier.messages import NOTHING_DONE
from algotrader.notifier.service import (
    SERVICE,
    Heart,
    NotifierRefusedError,
    Prepared,
    prepare,
    run,
)
from algotrader.notifier.telegram import TelegramApi

log = logging.getLogger(__name__)


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


async def _serve(config: AppConfig, secrets: SecretsProvider, prepared: Prepared) -> None:
    async def answer(_: OwnerMessage) -> None:
        # Someone who writes "stop" has to learn that nothing stopped.
        await bot.send(NOTHING_DONE())

    redis_secret = secrets.get_optional("REDIS_PASSWORD")
    redis = build_client(config.redis, redis_secret.reveal() if redis_secret else None)
    api = TelegramApi(prepared.token)
    bot = Bot(api, prepared.recipient, answer)
    try:
        stop = asyncio.Event()
        stop_on_signals(stop)
        await run(bot, Heart(HeartbeatWriter(redis, service=SERVICE), bot, clock=_utc_now), stop)
        log.info("%s stopped", SERVICE)
    finally:
        await api.aclose()
        await close(redis)


def main() -> int:
    start_process(SERVICE)
    try:
        config = load_config()
    except (OSError, ValidationError, ValueError) as exc:
        refuse(SERVICE, [f"the configuration is refused: {exc}"])
    start_process(SERVICE, level=config.system.log_level)
    try:
        secrets = build_provider()
        asyncio.run(_serve(config, secrets, prepare(config.notifications, secrets)))
    except NotifierRefusedError as exc:
        refuse(SERVICE, exc.reasons)
    except Exception as exc:
        wiring_failed(SERVICE, exc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
