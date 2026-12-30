"""A stand-in for Telegram's Bot API, one level below our client (E19-S01).

The tests run the client production builds and replace the network under it. The
queue, the 409s and their wording follow the server's own source (``Client.cpp`` in
tdlib/telegram-bot-api, read 30 Dec 2026): a request that waits ends the OLDER one
that waits; one that does not wait ends nothing; an offset past the end of the queue
starts at its head again. Messages are read by Telegram's rules for HTML, so one that
the real server would refuse is refused here.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from algotrader.common.secrets import SecretString
from algotrader.notifier.bot import Bot, OwnerMessage, Recipient
from algotrader.notifier.telegram import API_BASE_URL, TelegramApi

#: Shaped like a real token and assembled here, so no scanner reads it as one.
SECRET = "AAF-" + "NotARealToken_0123456789abcdef"
TOKEN = "987654321:" + SECRET
OWNER = 555000111
STRANGER = 777000222
START = 1_798_600_000  # 30 Dec 2026, in Telegram's whole seconds
MORNING = dt.datetime.fromtimestamp(START, dt.UTC)


class RefusedHtmlError(Exception):
    pass


def read_html(text: str) -> tuple[str, list[tuple[str, str]]]:
    """What a phone shows, and the ``(tag, text)`` of each entity - or a refusal."""
    shown, entities, open_tag, begun = "", [], None, 0
    parts = re.findall(r"(<[^>]*>)|(&[^;\s]*;?)|([^<&]+)", text)
    if "".join(map("".join, parts)) != text:
        raise RefusedHtmlError("a < that opens nothing")
    for tag, entity, plain in parts:
        if tag:
            name = tag.strip("</>")
            if name not in ("b", "code") or (open_tag is None) == tag.startswith("</"):
                raise RefusedHtmlError(tag)
            if open_tag is None:
                open_tag, begun = name, len(shown)
            elif open_tag != name:
                raise RefusedHtmlError(tag)
            else:
                entities.append((name, shown[begun:]))
                open_tag = None
        elif entity:
            if entity not in ("&lt;", "&gt;", "&amp;", "&quot;"):
                raise RefusedHtmlError(entity)
            shown += html.unescape(entity)
        elif ">" in plain:
            raise RefusedHtmlError(plain)
        else:
            shown += plain
    if open_tag is not None or not shown.strip():
        raise RefusedHtmlError(open_tag or "nothing to show")
    return shown, entities


def failure(status: int, description: str, **parameters: Any) -> httpx.Response:
    body = {"ok": False, "error_code": status, "description": description}
    return httpx.Response(status, json=body | ({"parameters": parameters} if parameters else {}))


SECOND = (
    "Conflict: terminated by other getUpdates request; "
    "make sure that only one bot instance is running"
)
WEBHOOK_SET = "Conflict: terminated by setWebhook request"
WEBHOOK_ACTIVE = (
    "Conflict: can't use getUpdates method while webhook is active; "
    "use deleteWebhook to delete the webhook first"
)


class TelegramServer:
    def __init__(self) -> None:
        self.token = TOKEN
        self.chats: dict[int, str] = {OWNER: "private", STRANGER: "private"}
        self.queue: list[dict[str, Any]] = []
        self.next_id = 100
        self.webhook = ""
        #: Every call, as ``(method, parameters)``, whoever made it.
        self.calls: list[tuple[str, dict[str, Any]]] = []
        #: What arrived: ``(chat, text on the screen, entities)``.
        self.sent: list[tuple[int, str, list[tuple[str, str]]]] = []
        #: The next answers to a method, before the server's own.
        self.scripted: defaultdict[str, list[httpx.Response | Exception]] = defaultdict(list)
        self._waiting: asyncio.Future[str | None] | None = None

    # --- What the world does --------------------------------------------------

    def write(self, text: str | None, *, chat: int = OWNER, **over: Any) -> dict[str, Any]:
        """Somebody writes to the bot."""
        message = {
            "message_id": self.next_id,
            "from": {"id": chat, "is_bot": False, "first_name": "X"},
            "chat": {"id": chat, "type": self.chats.get(chat, "private"), "first_name": "X"},
            "date": START,
        } | ({} if text is None else {"text": text})
        return self.arrive({"message": message | over})

    def arrive(self, update: dict[str, Any]) -> dict[str, Any]:
        update = {"update_id": self.next_id} | update
        self.next_id += 1
        self.queue.append(update)
        self._wake(None)
        return update

    def set_webhook(self, url: str) -> None:
        """Whoever holds the token can."""
        self.webhook = url
        self._wake(WEBHOOK_SET)

    def quiet_week(self, next_id: int) -> None:
        """The queue is dropped and the numbers go on from anywhere."""
        self.queue.clear()
        self.next_id = next_id

    @property
    def being_waited_on(self) -> bool:
        return self._waiting is not None

    @property
    def texts(self) -> list[str]:
        return [text for _, text, _ in self.sent]

    def _wake(self, conflict: str | None) -> None:
        waiting, self._waiting = self._waiting, None
        if waiting is not None and not waiting.done():
            waiting.set_result(conflict)

    # --- The API --------------------------------------------------------------

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        prefix, _, method = str(request.url).rpartition("/")
        assert prefix.startswith(API_BASE_URL + "/bot"), request.url
        params = json.loads(request.content)
        self.calls.append((method, params))
        if self.scripted[method]:
            answer = self.scripted[method].pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        if prefix != f"{API_BASE_URL}/bot{self.token}":
            return failure(401, "Unauthorized")
        result = await {
            "getMe": self._get_me,
            "getChat": self._get_chat,
            "getUpdates": self._get_updates,
            "sendMessage": self._send_message,
            "deleteWebhook": self._delete_webhook,
        }[method](params)
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(200, json={"ok": True, "result": result})

    async def _get_me(self, _: dict[str, Any]) -> Any:
        return {"id": 987654321, "is_bot": True, "username": "example_bot"}

    async def _get_chat(self, params: dict[str, Any]) -> Any:
        kind = self.chats.get(params["chat_id"])
        if kind is None:
            return failure(400, "Bad Request: chat not found")
        return {"id": params["chat_id"], "type": kind}

    async def _delete_webhook(self, _: dict[str, Any]) -> Any:
        self.webhook = ""
        return True

    async def _send_message(self, params: dict[str, Any]) -> Any:
        if params["chat_id"] not in self.chats:
            return failure(400, "Bad Request: chat not found")
        assert params["parse_mode"] == "HTML"
        try:
            shown, entities = read_html(params["text"])
        except RefusedHtmlError as exc:
            return failure(400, f"Bad Request: can't parse entities: {exc}")
        if len(shown.encode("utf-16-le")) // 2 > 4096:
            return failure(400, "Bad Request: message is too long")
        self.sent.append((params["chat_id"], shown, entities))
        return {"message_id": len(self.sent), "chat": {"id": params["chat_id"]}, "text": shown}

    async def _get_updates(self, params: dict[str, Any]) -> Any:
        if self.webhook:
            return failure(409, WEBHOOK_ACTIVE)
        offset = params.get("offset", 0)
        if 0 < offset <= self.next_id:
            self.queue = [u for u in self.queue if u["update_id"] >= offset]
        if not self.queue and params.get("timeout", 0) > 0:
            self._wake(SECOND)
            mine = self._waiting = asyncio.get_running_loop().create_future()
            try:
                conflict = await asyncio.wait_for(mine, params["timeout"])
            except TimeoutError:
                conflict = None
            finally:
                if self._waiting is mine:
                    self._waiting = None
            if conflict:
                return failure(409, conflict)
        return self.queue[: params.get("limit", 100)]


def api(server: Callable[[httpx.Request], Awaitable[httpx.Response]]) -> TelegramApi:
    token = SecretString(TOKEN, name="TELEGRAM_BOT_TOKEN")
    return TelegramApi(token, transport=httpx.MockTransport(server))


def owner() -> Recipient:
    return Recipient(SecretString(str(OWNER), name="TELEGRAM_CHAT_ID"))


class Heard:
    """A handler that keeps what it was given."""

    def __init__(self) -> None:
        self.messages: list[OwnerMessage] = []

    async def __call__(self, message: OwnerMessage) -> None:
        self.messages.append(message)

    @property
    def texts(self) -> list[str | None]:
        return [one.text for one in self.messages]


async def eventually(true: Callable[[], object], *, within: float = 5.0) -> None:
    """Wait for ``true()``; fail, naming nothing but the time, if it never is."""
    async with asyncio.timeout(within):
        while not true():
            await asyncio.sleep(0.002)


class Listening:
    """``async with Listening(bot):`` - the bot listens, and stops at the end."""

    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self.stop = asyncio.Event()

    async def __aenter__(self) -> Listening:
        self.task = asyncio.create_task(self.bot.listen(self.stop))
        return self

    async def __aexit__(self, *_: object) -> None:
        self.stop.set()
        self.task.cancel()
        ended = (await asyncio.gather(self.task, return_exceptions=True))[0]
        if isinstance(ended, Exception):
            raise ended
