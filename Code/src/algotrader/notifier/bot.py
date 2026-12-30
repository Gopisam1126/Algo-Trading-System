"""The Telegram bot: one private chat, asked for by long polling (E19-S01).

Design record
-------------
**Decision.** One :class:`Recipient`, fixed when the service starts, is the only chat
written to and the only one listened to. An update becomes an :class:`OwnerMessage`
only if its chat AND its sender are that one person's; everything else is an
:class:`Ignored`, which holds no text and has no handler. The recipient is a person:
a group would make several people of one, and sending trade signals to others can need
a SEBI registration (MVP_UI_AND_LEGAL.md §2.3).

**Alternatives rejected.** *A webhook* needs a public address, and whoever holds a
leaked token can point it elsewhere (OQ-1). *Checking the chat in each handler*: the
kill switch (E14-S12), the approvals (E19-S03) and the commands (E19-S04) would each
have to remember to. *Trusting* ``allowed_updates``: Telegram says that kinds left out
can still arrive for a while.

**A second reader (AC3).** Telegram lets one ``getUpdates`` wait at a time and ends the
OLDER with a 409, so whoever joins in is seen at once, by us. The bot tells the owner,
removes a webhook if that is what it was, and stays in trouble until it is restarted:
a leaked token does not heal, and its replacement needs a restart. *What this does not
see:* a reader that never waits (``timeout=0``) causes no 409, by the Bot API server's
own source (``Client.cpp``, ``do_get_updates``, read 30 Dec 2026). No alert is not
proof that the token is safe.

**Delivery.** An update is confirmed by the next request, after it has been handled, so
a crash repeats it rather than losing it. A message that may or may not have arrived is
sent again: an alert twice is better than none. Whatever acts on an update or needs an
answer has to survive both.

**What would make it wrong.** A handler that takes long. Polling waits for it.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final, TypeAlias

from algotrader.common.logbudget import LogBudget
from algotrader.common.secrets import SecretString, mask_identifier
from algotrader.common.text import one_safe_line
from algotrader.notifier.messages import SECOND_READER, Message
from algotrader.notifier.telegram import Kind, Method, TelegramApi, TelegramError

__all__ = [
    "Bot",
    "BotRefusedError",
    "Handler",
    "Ignored",
    "NotSent",
    "OwnerMessage",
    "Recipient",
    "Sent",
    "read_update",
]

log = logging.getLogger(__name__)

#: How long one request for updates waits at Telegram, and how much longer we do.
POLL_SECONDS: Final = 25
_POLL_SLACK: Final = 10.0
#: The limit on any other request, and on sending one message, retries included.
CALL_SECONDS: Final = 10.0
SEND_SECONDS: Final = 30.0
#: The first wait after a failure, doubled each time.
FIRST_BACKOFF: Final = 1.0
#: The longest wait after a failure; and the longest one Telegram may ask for.
MAX_BACKOFF: Final = 30.0
MAX_WAIT: Final = 300.0
#: While a second reader stays, the owner is told again this often.
REMIND_SECONDS: Final = 3600.0

_RETRIED = frozenset({Kind.UNREACHABLE, Kind.BUSY, Kind.UNREADABLE})
#: Telegram's ids have at most 52 significant bits (Bot API).
_MAX_ID: Final = 2**52
_ID: Final = re.compile("[1-9][0-9]{0,15}")


class BotRefusedError(Exception):
    """The bot cannot work with what it was given; trying again will not help."""


class Recipient:
    """The one person this system talks to. Their id is not shown."""

    __slots__ = ("chat_id",)

    def __init__(self, configured: SecretString) -> None:
        text = configured.reveal().strip()
        # A group's or a channel's id is negative, and @names belong to those too.
        if not (_ID.fullmatch(text) and int(text) < _MAX_ID):
            raise ValueError(
                f"{configured.name} is not one person's chat id, a positive number: a group, a "
                "channel or an @name has more than one reader. "
                "`python -m algotrader.notifier.setup` finds yours"
            )
        self.chat_id: Final = int(text)

    def __repr__(self) -> str:
        return f"Recipient({mask_identifier(str(self.chat_id))})"


@dataclass(frozen=True, slots=True)
class OwnerMessage:
    """Something the one recipient wrote. ``text`` is ``None`` for a picture or the like.

    ``sent_at`` can be a day old: Telegram keeps updates for 24 hours while nobody asks.
    """

    update_id: int
    sent_at: dt.datetime
    text: str | None


@dataclass(frozen=True, slots=True)
class Ignored:
    kind: str
    chat: str  # masked


@dataclass(frozen=True, slots=True)
class Sent:
    message_id: int | None


@dataclass(frozen=True, slots=True)
class NotSent:
    reason: str


Handler: TypeAlias = Callable[[OwnerMessage], Awaitable[None]]


def read_update(update: object, chat_id: int) -> OwnerMessage | Ignored:
    """Whether ``update`` is the owner's own new message. Anything unclear is not."""
    body = update if isinstance(update, dict) else {}
    message = body.get("message")
    if isinstance(message, dict):
        chat, sender = message.get("chat"), message.get("from")
        number, date, text = body.get("update_id"), message.get("date"), message.get("text")
        if (
            isinstance(chat, dict)
            and isinstance(sender, dict)
            and chat.get("id") == chat_id
            and chat.get("type") == "private"
            and sender.get("id") == chat_id
            and type(number) is int
            and type(date) is int
            and 0 < date < 2**33
        ):
            sent_at = dt.datetime.fromtimestamp(date, dt.UTC)
            return OwnerMessage(number, sent_at, text if isinstance(text, str) else None)
    kinds = [name for name in body if name != "update_id"]
    kind = one_safe_line(str(kinds[0]))[:40] if kinds else "unreadable update"
    return Ignored(kind, _masked_chat(body.get(kinds[0]) if kinds else None))


def _masked_chat(event: object) -> str:
    """The chat an update came from, or else its sender, masked."""
    if isinstance(event, dict):
        inner = event.get("message")
        for holder in (event, inner if isinstance(inner, dict) else {}):
            for name in ("chat", "from"):
                who = holder.get(name)
                if isinstance(who, dict) and type(who.get("id")) is int:
                    return mask_identifier(str(who["id"]))
    return "unknown"


class Bot:
    def __init__(
        self,
        api: TelegramApi,
        recipient: Recipient,
        handle: Handler,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._api = api
        self._recipient = recipient
        self._handle = handle
        self._monotonic = monotonic
        self._sleep = sleep
        self._ignored, self._failed = LogBudget(monotonic), LogBudget(monotonic)
        self._checked = False
        #: Follows the last update, not the highest: after a quiet week Telegram goes on
        #: from a random number, and a lower one would then be sent for ever.
        self._offset: int | None = None
        self._not_listening: str | None = "Telegram has not answered yet"
        self._not_sending: str | None = None
        self._second_reader = False
        self._reminded: float | None = None

    def trouble(self) -> list[str]:
        """Why the owner may not hear from the bot, or the bot from the owner."""
        wrong = [text for text in (self._not_listening, self._not_sending) if text]
        if self._second_reader:
            wrong.append("someone else uses the bot's token: replace it and restart")
        return wrong

    # --- Out ------------------------------------------------------------------

    async def send(self, message: Message) -> Sent | NotSent:
        """Send to the one recipient. Never raises: a caller in trouble has enough."""
        ends = self._monotonic() + SEND_SECONDS
        backoff = FIRST_BACKOFF
        while True:
            if not self._checked:  # it might be a group
                return self._unsent(message, "the chat has not been checked yet")
            try:
                result = await self._api.call(
                    Method.SEND_MESSAGE,
                    seconds=min(CALL_SECONDS, max(ends - self._monotonic(), 0.1)),
                    chat_id=self._recipient.chat_id,
                    text=message.html,
                    parse_mode="HTML",
                    link_preview_options={"is_disabled": True},
                )
            except TelegramError as exc:
                wait = max(backoff, exc.retry_after)
                if exc.kind not in _RETRIED or self._monotonic() + wait >= ends:
                    return self._unsent(message, str(exc))
                await self._sleep(wait)
                backoff *= 2
                continue
            self._not_sending = None
            number = result.get("message_id") if isinstance(result, dict) else None
            return Sent(number if type(number) is int else None)

    def _unsent(self, message: Message, reason: str) -> NotSent:
        self._not_sending = f"the last message was not sent ({reason})"
        log.error("telegram: %s was not sent: %s", message.template.name, reason)
        return NotSent(reason)

    # --- In -------------------------------------------------------------------

    async def listen(self, stop: asyncio.Event) -> None:
        """Ask for updates until ``stop``. Raises :class:`BotRefusedError`, and nothing else."""
        backoff = FIRST_BACKOFF
        while not stop.is_set():
            try:
                await (self._poll() if self._checked else self.check())
            except TelegramError as exc:
                if exc.kind is Kind.TOKEN_REFUSED:
                    raise BotRefusedError(f"Telegram refuses the bot's token ({exc})") from None
                self._not_listening = f"no updates from Telegram ({exc})"
                if (unsaid := self._failed.spend()) is not None:
                    more = f" ({unsaid} more not logged)" if unsaid else ""
                    log.warning("telegram: %s%s", self._not_listening, more)
                if exc.kind is Kind.CONFLICT:
                    await self._conflict(exc)
                wait = min(max(backoff, exc.retry_after), MAX_WAIT)
                backoff = min(backoff * 2, MAX_BACKOFF)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), wait)
            else:
                backoff = FIRST_BACKOFF

    async def check(self) -> None:
        """The token works, and the recipient is one person who has opened the bot."""
        me = await self._api.call(Method.GET_ME, seconds=CALL_SECONDS)
        try:
            chat = await self._api.call(
                Method.GET_CHAT, seconds=CALL_SECONDS, chat_id=self._recipient.chat_id
            )
        except TelegramError as exc:
            if exc.kind is not Kind.REFUSED:
                raise
            raise BotRefusedError(
                f"the bot cannot see the chat in TELEGRAM_CHAT_ID ({exc}): open the bot in "
                "Telegram and press Start"
            ) from None
        kind = chat.get("type") if isinstance(chat, dict) else None
        if kind != "private":
            raise BotRefusedError("the chat in TELEGRAM_CHAT_ID is not a private chat")
        self._checked = True
        name = me.get("username") if isinstance(me, dict) else None
        log.info("telegram: the bot is @%s", one_safe_line(str(name))[:64])

    async def _poll(self) -> None:
        asked = {} if self._offset is None else {"offset": self._offset}
        # After trouble the first one does not wait: a quiet Telegram would leave the
        # heartbeat saying "no answer" until the wait is over.
        waits = 0 if self._not_listening else POLL_SECONDS
        updates: Any = await self._api.call(
            Method.GET_UPDATES,
            seconds=waits + _POLL_SLACK,
            timeout=waits,
            allowed_updates=["message"],
            **asked,
        )
        numbers = [
            one["update_id"]
            for one in (updates if isinstance(updates, list) else ())
            if isinstance(one, dict) and type(one.get("update_id")) is int
        ]
        if not isinstance(updates, list) or (updates and not numbers):
            # Without a number it cannot be confirmed, and would come back at once.
            raise TelegramError(Kind.UNREADABLE, "updates without a number")
        self._not_listening = None
        for update in updates:
            await self._take(update)
        if numbers:
            self._offset = numbers[-1] + 1

    async def _take(self, update: object) -> None:
        got = read_update(update, self._recipient.chat_id)
        if isinstance(got, Ignored):
            unsaid = self._ignored.spend()
            if unsaid is not None:
                more = f" ({unsaid} more not logged)" if unsaid else ""
                log.warning("telegram: ignored a %s from chat %s%s", got.kind, got.chat, more)
            return
        try:
            await self._handle(got)
        except Exception:
            # The next update must not wait for this one to be put right.
            log.exception("telegram: update %d could not be handled", got.update_id)

    async def _conflict(self, exc: TelegramError) -> None:
        self._second_reader = True
        now = self._monotonic()
        if self._reminded is None or now - self._reminded >= REMIND_SECONDS:
            log.critical("telegram: someone else uses the bot's token (%s)", exc)
            if isinstance(await self.send(SECOND_READER(said=exc.description)), Sent):
                self._reminded = now
        with contextlib.suppress(TelegramError):  # if it stays, the next request says so
            await self._api.call(Method.DELETE_WEBHOOK, seconds=CALL_SECONDS)
