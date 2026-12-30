"""``python -m algotrader.notifier.setup`` - find the owner's chat id, and try the bot.

Run it by hand, once, with ``TELEGRAM_BOT_TOKEN`` set and the notifier stopped. It
prints a code; the owner sends that code to the bot; it prints the chat id the code
came from and sends one message there. The code is what makes it the owner's chat:
anyone can write to a bot, and the log shows only the last two characters of an id.
"""

from __future__ import annotations

import asyncio
import secrets as random
import time
from collections.abc import Callable
from typing import Final

from algotrader.common.entrypoint import start_process
from algotrader.common.secrets import SecretsProvider, SecretString, build_provider
from algotrader.notifier.bot import Bot, BotRefusedError, OwnerMessage, Recipient, Sent, read_update
from algotrader.notifier.messages import CONNECTED
from algotrader.notifier.service import BOT_TOKEN, CHAT_ID
from algotrader.notifier.telegram import Kind, Method, TelegramApi, TelegramError

WAIT_SECONDS: Final = 300.0
_POLL_SECONDS: Final = 20


async def _ignore(_: OwnerMessage) -> None:
    return None


def _sender_of(code: str, updates: object) -> int | None:
    """Whose private message says ``code``."""
    for update in updates if isinstance(updates, list) else ():
        try:
            chat_id = update["message"]["chat"]["id"]
        except (KeyError, TypeError):
            continue
        # The bot's own judgement, so that what is found here is what it will accept.
        got = read_update(update, chat_id)
        if isinstance(got, OwnerMessage) and got.text and got.text.strip() == code:
            return int(chat_id)
    return None


async def find_chat(
    api: TelegramApi, say: Callable[[str], None], *, wait_seconds: float = WAIT_SECONDS
) -> int | None:
    me = await api.call(Method.GET_ME, seconds=10)
    code = random.token_hex(4)
    say(f"Open @{me['username']} in Telegram, press Start, and send it this code: {code}")
    ends = time.monotonic() + wait_seconds
    offset: dict[str, int] = {}
    while (left := ends - time.monotonic()) > 0:
        updates = await api.call(
            Method.GET_UPDATES,
            seconds=left + 5,
            timeout=min(_POLL_SECONDS, max(1, int(left))),
            allowed_updates=["message"],
            **offset,
        )
        found = _sender_of(code, updates)
        if updates:
            offset = {"offset": updates[-1]["update_id"] + 1}
        if found is not None:
            # Confirmed, or the notifier would answer the code when it starts.
            await api.call(Method.GET_UPDATES, seconds=10, timeout=0, **offset)
            return found
    return None


async def setup(api: TelegramApi, say: Callable[[str], None]) -> int:
    try:
        found = await find_chat(api, say)
        if found is None:
            say("The code did not arrive in five minutes. Run this again.")
            return 1
        say(f"Put this in .env:\n{CHAT_ID}={found}")
        bot = Bot(api, Recipient(SecretString(str(found), name=CHAT_ID)), _ignore)
        await bot.check()
        sent = await bot.send(CONNECTED())
    except TelegramError as exc:
        if exc.kind is Kind.CONFLICT:
            say("Something else is reading this bot's messages. Stop the notifier first.")
        else:
            say(f"Telegram did not take it: {exc}")
        return 1
    except BotRefusedError as exc:
        say(str(exc))
        return 1
    say("A message is on its way to that chat." if isinstance(sent, Sent) else sent.reason)
    return 0 if isinstance(sent, Sent) else 1


def main(provider: SecretsProvider | None = None) -> int:
    start_process("notifier-setup", level="ERROR")
    token = (provider or build_provider()).get_optional(BOT_TOKEN)
    if token is None:
        print(f"{BOT_TOKEN} is not set.")
        return 1
    try:
        api = TelegramApi(token)
    except ValueError as exc:
        print(exc)
        return 1

    async def go() -> int:
        try:
            return await setup(api, print)
        finally:
            await api.aclose()

    return asyncio.run(go())


if __name__ == "__main__":
    raise SystemExit(main())
