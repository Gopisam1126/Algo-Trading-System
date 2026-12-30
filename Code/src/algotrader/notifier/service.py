"""notifier: what must be true before it starts, and how it runs (E19-S01).

It holds the bot's token and the owner's chat id, and reaches Telegram and Redis; no
broker, no database, no order. Redis is where the heartbeat goes and nothing else, so
losing it does not silence the bot.

**The heartbeat says DEGRADED, and does so on purpose** (:data:`NO_ALERTS_YET`). The
health gate counts ``notifier`` among the services an entry needs because someone must
hear about a position without a stop (``common/health.py``). The bot can reach the owner
now, and nothing in the system uses it for that until E19-S03. READY would switch off a
refusal that is still right.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final

from algotrader.common.config import NotificationConfig
from algotrader.common.health import HEARTBEAT_INTERVAL_SECONDS, HeartbeatWriter, ServiceState
from algotrader.common.secrets import SecretsProvider, SecretString
from algotrader.common.tasks import end_task
from algotrader.notifier.bot import Bot, BotRefusedError, Recipient
from algotrader.notifier.telegram import check_token

__all__ = [
    "BOT_TOKEN",
    "CHAT_ID",
    "NO_ALERTS_YET",
    "SERVICE",
    "Heart",
    "NotifierRefusedError",
    "Prepared",
    "prepare",
    "run",
]

log = logging.getLogger(__name__)

SERVICE: Final = "notifier"
BOT_TOKEN: Final = "TELEGRAM_BOT_TOKEN"  # noqa: S105 - the variable's name
CHAT_ID: Final = "TELEGRAM_CHAT_ID"
#: E19-S03 takes this out, with the alerts it brings.
NO_ALERTS_YET: Final = "no service's alerts are sent yet (E19-S03)"


class NotifierRefusedError(Exception):
    """The notifier may not start. ``reasons`` names each thing that is wrong."""

    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = tuple(reasons)
        super().__init__("; ".join(self.reasons))


@dataclass(frozen=True)
class Prepared:
    token: SecretString
    recipient: Recipient


def prepare(config: NotificationConfig, secrets: SecretsProvider) -> Prepared:
    """Everything that can be judged before Telegram is asked, all at once."""
    reasons: list[str] = []
    recipient: Recipient | None = None
    token, chat = (secrets.get_optional(name) for name in (BOT_TOKEN, CHAT_ID))
    if token is None:
        reasons.append(f"{BOT_TOKEN} is not set (@BotFather gives one: DEPLOYMENT.md §6)")
    else:
        try:
            check_token(token)
        except ValueError as exc:
            reasons.append(str(exc))
    if chat is None:
        reasons.append(f"{CHAT_ID} is not set (`python -m algotrader.notifier.setup` finds it)")
    else:
        try:
            recipient = Recipient(chat)
        except ValueError as exc:
            reasons.append(str(exc))
    # The id is personal and the repository is public, so it lives in the environment.
    # A second place that names somebody else must not pass for the one that counts.
    if recipient and any(one.strip() != str(recipient.chat_id) for one in config.recipients):
        reasons.append(f"notifications.recipients names someone other than {CHAT_ID}")
    if reasons or token is None or recipient is None:
        raise NotifierRefusedError(reasons)
    return Prepared(token, recipient)


class Heart:
    """The service's heartbeat: READY only while an alert would reach the owner."""

    def __init__(
        self,
        writer: HeartbeatWriter,
        bot: Bot,
        *,
        clock: Callable[[], dt.datetime],
        missing: str | None = NO_ALERTS_YET,
    ) -> None:
        self._writer = writer
        self._bot = bot
        self._clock = clock
        self._missing = [missing] if missing else []

    async def beat(self) -> None:
        """Say how the service is. Never raises: Redis is not what the bot needs."""
        wrong = self._bot.trouble() + self._missing
        state = ServiceState.DEGRADED if wrong else ServiceState.READY
        try:
            await self._writer.beat(state, now=self._clock(), detail="; ".join(wrong) or None)
        except Exception as exc:
            log.warning(
                "heartbeat write failed (%s); the roll-up will read %s as down until one succeeds",
                type(exc).__name__,
                SERVICE,
            )


async def run(
    bot: Bot, heart: Heart, stop: asyncio.Event, *, beat_every: float = HEARTBEAT_INTERVAL_SECONDS
) -> None:
    """Listen, and beat, until ``stop``. Refuses if Telegram will not have this bot."""

    async def beating() -> None:
        while not stop.is_set():
            await heart.beat()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), beat_every)

    listening = asyncio.create_task(bot.listen(stop))
    others = [asyncio.create_task(beating()), asyncio.create_task(stop.wait())]
    try:
        # The first to end: listening, which was refused, or the stop.
        await asyncio.wait({listening, *others}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.set()
        # A request for updates waits 25 s, and one for Redis can take as long. What
        # was not confirmed comes again at the next start.
        for task in (listening, *others):
            end_task(task)
        ended = await asyncio.gather(listening, *others, return_exceptions=True)
    for result in ended:
        if isinstance(result, BotRefusedError):
            raise NotifierRefusedError([str(result)])
        if isinstance(result, Exception):
            raise result
