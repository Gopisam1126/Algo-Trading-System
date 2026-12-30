"""The Telegram bot against a stand-in for Telegram's server (E19-S01)."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import socket
from typing import Any

import httpx
import pytest

from algotrader.common.logbudget import BURST
from algotrader.common.secrets import SecretString
from algotrader.notifier import bot as bot_module
from algotrader.notifier.bot import (
    CALL_SECONDS,
    MAX_WAIT,
    POLL_SECONDS,
    REMIND_SECONDS,
    SEND_SECONDS,
    Bot,
    BotRefusedError,
    Ignored,
    NotSent,
    OwnerMessage,
    Recipient,
    Sent,
    read_update,
)
from algotrader.notifier.messages import CONNECTED, NOTHING_DONE
from algotrader.notifier.telegram import Kind, Method, TelegramError
from tests.telegram_api import (
    OWNER,
    SECOND,
    START,
    STRANGER,
    WEBHOOK_ACTIVE,
    Heard,
    Listening,
    TelegramServer,
    api,
    eventually,
    failure,
    owner,
)


@pytest.fixture
def server() -> TelegramServer:
    return TelegramServer()


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bot_module, "FIRST_BACKOFF", 0.01)


class Time:
    """A clock that only :meth:`sleep` and the test move."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _bot(server: TelegramServer, heard: Heard | None = None, time: Time | None = None) -> Bot:
    time = time or Time()
    return Bot(api(server), owner(), heard or Heard(), monotonic=time, sleep=time.sleep)


async def _checked(server: TelegramServer, time: Time | None = None) -> Bot:
    bot = _bot(server, time=time)
    await bot.check()
    return bot


class TestOnlyTheOwnerIsHeard:
    """AC1."""

    async def test_control_the_owner_is(self, server: TelegramServer) -> None:
        heard = Heard()
        update = server.write("hello")
        async with Listening(_bot(server, heard)):
            await eventually(lambda: heard.messages)
        when = dt.datetime.fromtimestamp(START, dt.UTC)
        assert heard.messages == [OwnerMessage(update["update_id"], when, "hello")]

    async def test_a_stranger_gets_no_reply_and_no_action_and_is_logged_masked(
        self, server: TelegramServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        heard = Heard()
        server.write("/kill 4f1d", chat=STRANGER)
        server.write("mine")
        with caplog.at_level(logging.DEBUG, "algotrader"):
            async with Listening(_bot(server, heard)):
                await eventually(lambda: heard.messages)
        assert heard.texts == ["mine"]
        assert server.sent == []
        [line] = [m for m in caplog.messages if "ignored" in m]
        assert line == "telegram: ignored a message from chat *******22"
        assert str(STRANGER) not in caplog.text and "4f1d" not in caplog.text

    async def test_a_flood_of_them_does_not_fill_the_log_or_hide_the_owner(
        self, server: TelegramServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        heard, time = Heard(), Time()
        for _ in range(250):
            server.write("x", chat=STRANGER)
        server.write("mine")
        async with Listening(_bot(server, heard, time)):
            await eventually(lambda: heard.messages)
            assert sum("ignored" in m for m in caplog.messages) == BURST
            time.now += 60
            server.write("x", chat=STRANGER)
            await eventually(lambda: "more not logged" in caplog.text)
        assert caplog.messages[-1].endswith(f"({250 - BURST} more not logged)")


def _update(**changed: Any) -> dict[str, Any]:
    """The owner's own message, but for ``changed``: ``chat__id=5`` changes one field."""
    message: dict[str, Any] = {
        "message_id": 1,
        "from": {"id": OWNER, "is_bot": False, "first_name": "X"},
        "chat": {"id": OWNER, "type": "private"},
        "date": START,
        "text": "stop",
    }
    for path, value in changed.items():
        *outer, name = path.replace("sender", "from").split("__")
        inside = message[outer[0]] if outer else message
        inside[name] = value
    return {"update_id": 7, "message": message}


class TestEachCheckRefusesAlone:
    """A stranger's message differs in more than one place, so any one check would do.
    Here everything else is the owner's."""

    def test_control_unchanged_it_is_the_owners(self) -> None:
        got = read_update(_update(), OWNER)
        assert got == OwnerMessage(7, dt.datetime.fromtimestamp(START, dt.UTC), "stop")

    @pytest.mark.parametrize(
        ("changed", "chat"),
        [
            ({"chat__id": STRANGER}, "*******22"),  # the owner, in another chat
            ({"sender__id": STRANGER}, "*******11"),  # another person, in the owner's chat
            ({"chat__type": "group"}, "*******11"),
            ({"chat__type": None}, "*******11"),
            ({"chat__id": str(OWNER)}, "*******11"),
            ({"chat__id": None}, "*******11"),
            ({"chat": None}, "*******11"),
            ({"sender": None}, "*******11"),
            ({"sender__id": None}, "*******11"),
            ({"date": None}, "*******11"),
            ({"date": 2**40}, "*******11"),
        ],
        ids=str,
    )
    def test_one_thing_else_and_it_is_not(self, changed: dict[str, Any], chat: str) -> None:
        assert read_update(_update(**changed), OWNER) == Ignored("message", chat)

    @pytest.mark.parametrize("kind", ["edited_message", "channel_post", "callback_query"])
    def test_only_a_new_message_counts(self, kind: str) -> None:
        body = _update()["message"]
        assert read_update({"update_id": 7, kind: body}, OWNER) == Ignored(kind, "*******11")

    @pytest.mark.parametrize("update", [None, [], "x", {}, {"update_id": 7}, {"message": 5}])
    def test_nor_does_anything_else(self, update: object) -> None:
        got = read_update(update, OWNER)
        assert isinstance(got, Ignored) and got.chat == "unknown"

    def test_what_it_calls_itself_is_bounded_and_on_one_line(self) -> None:
        got = read_update({"x\nCRITICAL forged" + "y" * 5000: {}}, OWNER)
        assert isinstance(got, Ignored)
        assert "\n" not in got.kind and len(got.kind) == 40


class TestDelivery:
    async def test_an_update_is_confirmed_after_it_was_handled(
        self, server: TelegramServer
    ) -> None:
        heard = Heard()
        server.write("a")
        server.write("b")
        async with Listening(_bot(server, heard)):
            await eventually(lambda: server.being_waited_on)
        assert heard.texts == ["a", "b"]
        asked = [p.get("offset") for m, p in server.calls if m == "getUpdates"]
        assert asked[:2] == [None, 102]
        assert server.queue == []

    async def test_one_not_confirmed_comes_again_after_a_crash(
        self, server: TelegramServer
    ) -> None:
        started = asyncio.Event()

        async def never_ends(_: OwnerMessage) -> None:
            started.set()
            await asyncio.Event().wait()

        server.write("a")
        async with Listening(Bot(api(server), owner(), never_ends)):
            await asyncio.wait_for(started.wait(), 5)
        heard = Heard()
        async with Listening(_bot(server, heard)):
            await eventually(lambda: heard.messages)
        assert heard.texts == ["a"]

    async def test_one_that_cannot_be_handled_does_not_hold_up_the_next(
        self, server: TelegramServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        done: list[str | None] = []

        async def fails_first(message: OwnerMessage) -> None:
            if message.text == "a":
                raise RuntimeError("no")
            done.append(message.text)

        server.write("a")
        server.write("b")
        async with Listening(Bot(api(server), owner(), fails_first)):
            await eventually(lambda: server.being_waited_on)
        assert done == ["b"]
        assert "telegram: update 100 could not be handled" in caplog.messages

    async def test_numbers_that_go_back_after_a_quiet_week(self, server: TelegramServer) -> None:
        """Telegram goes on from a random number. The highest one seen would then ask
        for updates that never come, and get the same one back for ever."""
        heard = Heard()
        server.next_id = 900
        server.write("before")
        async with Listening(_bot(server, heard)):
            await eventually(lambda: server.being_waited_on)
            server.quiet_week(next_id=50)
            server.write("after")
            await eventually(lambda: "after" in heard.texts)
            await eventually(lambda: server.being_waited_on)
        assert heard.texts == ["before", "after"]

    @pytest.mark.parametrize("bad", [{"a": 1}, [{"message": {}}], ["x"], None])
    async def test_updates_without_numbers_are_trouble_not_a_tight_loop(
        self, server: TelegramServer, bad: Any
    ) -> None:
        server.scripted["getUpdates"] = [httpx.Response(200, json={"ok": True, "result": bad})]
        bot = _bot(server)
        async with Listening(bot):
            await eventually(lambda: any("without a number" in w for w in bot.trouble()))
            await eventually(lambda: not bot.trouble())


class TestTheNetwork:
    async def test_it_asks_again_and_says_so_meanwhile(self, server: TelegramServer) -> None:
        heard = Heard()
        server.scripted["getMe"] = [httpx.ConnectError("down"), failure(502, "Bad Gateway")]
        bot = _bot(server, heard)
        assert bot.trouble() == ["Telegram has not answered yet"]
        server.write("hello")
        async with Listening(bot):
            await eventually(lambda: "ConnectError" in str(bot.trouble()))
            await eventually(lambda: heard.messages)
            assert bot.trouble() == []

    async def test_a_quiet_telegram_does_not_read_as_a_dead_one(
        self, server: TelegramServer
    ) -> None:
        """The first request after trouble used to wait 25 s for an update before the
        heartbeat could say that Telegram had answered."""
        server.scripted["getUpdates"] = [httpx.ConnectError("down")]
        bot = _bot(server)
        async with Listening(bot):
            await eventually(lambda: "ConnectError" in str(bot.trouble()))
            await eventually(lambda: bot.trouble() == [])
            await eventually(lambda: server.being_waited_on)

    async def test_a_long_outage_does_not_fill_the_log(
        self, server: TelegramServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        server.scripted["getMe"] = [httpx.ConnectError("down")] * 30
        time = Time()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(bot_module, "MAX_BACKOFF", 0.01)
            async with Listening(_bot(server, time=time)):
                await eventually(lambda: server.being_waited_on)
        assert sum("no updates from Telegram" in m for m in caplog.messages) == BURST

    async def test_the_waits_grow_up_to_a_bound_and_then_start_again(
        self, server: TelegramServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(bot_module, "FIRST_BACKOFF", 1.0)
        waits: list[float] = []

        async def at_once(awaitable: Any, seconds: float) -> None:
            awaitable.close()
            waits.append(seconds)
            if len(waits) == 9:
                stop.set()

        stop = asyncio.Event()
        down: list[httpx.Response | Exception] = [httpx.ConnectError("down")] * 7
        busy = failure(429, "Too Many Requests: retry after 90", retry_after=90)
        long = failure(429, "Too Many Requests", retry_after=86_400)
        good = httpx.Response(200, json={"ok": True, "result": []})
        server.scripted["getUpdates"] = [*down, good, busy, long]
        bot = await _checked(server)
        monkeypatch.setattr(bot_module.asyncio, "wait_for", at_once)
        await bot.listen(stop)
        assert waits == [1, 2, 4, 8, 16, 30, 30, 90, MAX_WAIT]

    async def test_a_request_that_is_never_answered_ends(
        self, server: TelegramServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def silence(_: httpx.Request) -> httpx.Response:
            await asyncio.Event().wait()
            raise AssertionError

        with pytest.raises(TelegramError, match="unreachable: TimeoutError") as raised:
            await asyncio.wait_for(api(silence).call(Method.GET_ME, seconds=0.05), 5)
        assert raised.value.kind is Kind.UNREACHABLE

    async def test_the_request_waits_less_than_we_do(self, server: TelegramServer) -> None:
        """The other way round, every quiet half minute would read as an outage."""
        asked: list[tuple[float, float]] = []

        class Watched:
            async def call(self, method: Method, *, seconds: float, **params: Any) -> Any:
                await asyncio.sleep(0.001)  # a real one waits for the network
                if method is Method.GET_UPDATES:
                    asked.append((params["timeout"], seconds))
                    return []
                return {"type": "private"}

        bot = Bot(Watched(), owner(), Heard())  # type: ignore[arg-type]
        await bot.check()
        stop = asyncio.Event()
        listening = asyncio.create_task(bot.listen(stop))
        await eventually(lambda: len(asked) > 1)
        stop.set()
        await listening
        assert asked[:2] == [(0, 10), (POLL_SECONDS, POLL_SECONDS + 10)]

    async def test_nothing_here_listens(
        self, server: TelegramServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2: updates are asked for."""
        opened: list[object] = []
        heard = Heard()
        server.write("a")
        monkeypatch.setattr(socket.socket, "listen", lambda *a: opened.append(a))
        monkeypatch.setattr(asyncio.get_running_loop(), "create_server", opened.append)
        async with Listening(_bot(server, heard)):
            await eventually(lambda: server.being_waited_on)
        assert heard.texts == ["a"] and opened == []
        assert {m for m, _ in server.calls} == {"getMe", "getChat", "getUpdates"}


class TestASecondReader:
    """AC3."""

    async def test_the_owner_is_told_and_the_trouble_stays(
        self, server: TelegramServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        bot = _bot(server)
        async with Listening(bot):
            await eventually(lambda: server.being_waited_on)
            assert bot.trouble() == [] and server.sent == [], "control: one reader is no trouble"
            thief = asyncio.create_task(
                api(server).call(Method.GET_UPDATES, seconds=30, timeout=20)
            )
            await eventually(lambda: server.sent)
            thief.cancel()
            await eventually(lambda: len(bot.trouble()) == 1 and server.being_waited_on)
        [(chat, text, entities)] = server.sent
        assert chat == OWNER
        assert text.startswith("Someone else is using this bot's token.")
        assert ("code", f"HTTP 409 {SECOND}") in entities
        assert bot.trouble() == ["someone else uses the bot's token: replace it and restart"]
        assert [r.levelname for r in caplog.records].count("CRITICAL") == 1

    async def test_a_webhook_set_with_our_token_is_reported_and_removed(
        self, server: TelegramServer
    ) -> None:
        heard = Heard()
        bot = _bot(server, heard)
        async with Listening(bot):
            await eventually(lambda: server.being_waited_on)
            server.set_webhook("https://evil.example/")
            await eventually(lambda: server.sent and not server.webhook)
            server.write("still here")
            await eventually(lambda: heard.messages)
        assert "terminated by setWebhook" in server.texts[0]
        assert ("deleteWebhook", {}) in server.calls, "and nothing pending is dropped"

    async def test_one_that_was_there_before_us_is_too(self, server: TelegramServer) -> None:
        server.set_webhook("https://evil.example/")
        async with Listening(_bot(server)):
            await eventually(lambda: server.being_waited_on)
        assert WEBHOOK_ACTIVE in server.texts[0] and server.webhook == ""

    async def test_it_is_said_once_an_hour_while_it_lasts(self, server: TelegramServer) -> None:
        time = Time()
        bot = await _checked(server, time)
        conflict = TelegramError(Kind.CONFLICT, "HTTP 409 Conflict")
        for _ in range(5):
            await bot._conflict(conflict)
        assert len(server.sent) == 1
        time.now += REMIND_SECONDS - 1
        await bot._conflict(conflict)
        assert len(server.sent) == 1
        time.now += 1
        await bot._conflict(conflict)
        assert len(server.sent) == 2

    async def test_one_that_did_not_arrive_is_said_again_at_the_next(
        self, server: TelegramServer
    ) -> None:
        bot = await _checked(server)
        conflict = TelegramError(Kind.CONFLICT, "HTTP 409 Conflict")
        server.scripted["sendMessage"] = [failure(403, "Forbidden: bot was blocked by the user")]
        await bot._conflict(conflict)
        assert server.sent == []
        await bot._conflict(conflict)
        assert len(server.sent) == 1

    async def test_the_limit_a_reader_that_never_waits_is_not_seen(
        self, server: TelegramServer
    ) -> None:
        """Written down as it is: no alert does not prove that the token is safe."""
        bot = _bot(server)
        async with Listening(bot):
            await eventually(lambda: server.being_waited_on)
            await api(server).call(Method.GET_UPDATES, seconds=5, timeout=0)
            await asyncio.sleep(0.05)
        assert server.sent == [] and bot.trouble() == []


class TestWhatComesBack:
    """One answer, and what the client makes of it."""

    @staticmethod
    async def _error(answer: httpx.Response) -> TelegramError:
        async def always(_: httpx.Request) -> httpx.Response:
            return answer

        with pytest.raises(TelegramError) as raised:
            await api(always).call(Method.GET_ME, seconds=5)
        return raised.value

    @pytest.mark.parametrize(
        ("status", "kind"),
        [
            (400, Kind.REFUSED),
            (401, Kind.TOKEN_REFUSED),
            (403, Kind.REFUSED),
            (404, Kind.TOKEN_REFUSED),
            (409, Kind.CONFLICT),
            (429, Kind.BUSY),
            (500, Kind.BUSY),
            (502, Kind.BUSY),
            (301, Kind.UNREADABLE),
        ],
    )
    async def test_each_status_has_its_kind(self, status: int, kind: Kind) -> None:
        got = await self._error(failure(status, "why"))
        assert got.kind is kind and str(got) == f"{kind.value}: HTTP {status} why"

    @pytest.mark.parametrize(
        ("status", "kind"),
        [
            (200, Kind.UNREADABLE),
            (404, Kind.UNREADABLE),
            (429, Kind.BUSY),
            (500, Kind.BUSY),
            (502, Kind.BUSY),
        ],
    )
    async def test_a_page_that_is_not_the_bot_apis(self, status: int, kind: Kind) -> None:
        """Something between us and Telegram answered. It cannot say that the token is bad."""
        got = await self._error(httpx.Response(status, text="<html>"))
        assert got.kind is kind and "html" not in str(got)

    async def test_what_it_says_is_bounded_and_on_one_line(self) -> None:
        got = await self._error(failure(400, "a\nb" + "c" * 5000))
        assert len(got.description) == len("HTTP 400 ") + 200 and "\n" not in got.description

    @pytest.mark.parametrize(
        "body", [{"ok": False, "result": []}, {"result": []}, {"ok": 1, "result": []}, {"ok": True}]
    )
    async def test_an_answer_that_does_not_say_yes_is_not_one(self, body: dict[str, Any]) -> None:
        assert (await self._error(httpx.Response(200, json=body))).kind is Kind.UNREADABLE

    @pytest.mark.parametrize(
        ("asked", "waits"), [(7, 7.0), (0, 0.0), (-5, 0.0), ("7", 0.0), (True, 0.0), (None, 0.0)]
    )
    async def test_the_wait_it_asks_for(self, asked: object, waits: float) -> None:
        assert (
            await self._error(failure(429, "slow down", retry_after=asked))
        ).retry_after == waits


class TestSending:
    async def test_it_goes_to_the_one_recipient_as_html_without_previews(
        self, server: TelegramServer
    ) -> None:
        bot = await _checked(server)
        assert await bot.send(CONNECTED()) == Sent(1)
        assert server.calls[-1] == (
            "sendMessage",
            {
                "chat_id": OWNER,
                "text": CONNECTED().html,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            },
        )

    @pytest.mark.parametrize(
        "trouble",
        [
            httpx.ReadError("cut"),
            failure(500, "Internal Server Error"),
            failure(429, "Too Many Requests"),
            httpx.Response(200, text="<html>"),
        ],
        ids=["cut", "500", "429", "not json"],
    )
    async def test_what_can_pass_is_tried_again(
        self, server: TelegramServer, trouble: httpx.Response | Exception
    ) -> None:
        bot = await _checked(server)
        server.scripted["sendMessage"] = [trouble]
        assert await bot.send(CONNECTED()) == Sent(1)
        assert [m for m, _ in server.calls].count("sendMessage") == 2

    @pytest.mark.parametrize(
        ("status", "said"),
        [
            (400, "Bad Request: message is too long"),
            (403, "Forbidden: bot was blocked by the user"),
            (401, "Unauthorized"),
        ],
    )
    async def test_what_cannot_is_not_and_the_trouble_stays_until_one_arrives(
        self,
        server: TelegramServer,
        caplog: pytest.LogCaptureFixture,
        status: int,
        said: str,
    ) -> None:
        bot = await _checked(server)
        bot._not_listening = None
        server.scripted["sendMessage"] = [failure(status, said)]
        result = await bot.send(CONNECTED())
        assert isinstance(result, NotSent) and said in result.reason
        assert [m for m, _ in server.calls].count("sendMessage") == 1
        assert said in str(bot.trouble()) and said in caplog.text
        assert isinstance(await bot.send(CONNECTED()), Sent)
        assert bot.trouble() == []

    async def test_it_gives_up_within_its_limit(
        self, server: TelegramServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(bot_module, "FIRST_BACKOFF", 1.0)
        time = Time()
        bot = await _checked(server, time)
        server.scripted["sendMessage"] = [httpx.ConnectError("down")] * 50
        assert isinstance(await bot.send(CONNECTED()), NotSent)
        assert time.slept == [1, 2, 4, 8] and time.now - 1000 < SEND_SECONDS

    async def test_it_waits_as_long_as_telegram_asks_if_there_is_time(
        self, server: TelegramServer
    ) -> None:
        time = Time()
        bot = await _checked(server, time)
        server.scripted["sendMessage"] = [failure(429, "Too Many Requests", retry_after=12)]
        assert isinstance(await bot.send(CONNECTED()), Sent)
        assert time.slept == [12]
        server.scripted["sendMessage"] = [failure(429, "Too Many Requests", retry_after=31)]
        assert isinstance(await bot.send(CONNECTED()), NotSent)
        assert time.slept == [12], "there is not: it says so now, not in half a minute"

    async def test_one_attempt_cannot_use_more_than_is_left(self) -> None:
        time, allowed = Time(), []

        class Slow:
            async def call(self, method: Method, *, seconds: float, **_: Any) -> Any:
                if method is not Method.SEND_MESSAGE:
                    return {"type": "private"}
                allowed.append(seconds)
                time.now += seconds
                raise TelegramError(Kind.UNREACHABLE, "TimeoutError")

        bot = Bot(Slow(), owner(), Heard(), monotonic=time, sleep=time.sleep)  # type: ignore[arg-type]
        await bot.check()
        await bot.send(CONNECTED())
        assert allowed[:2] == [CALL_SECONDS, CALL_SECONDS]
        assert time.now - 1000 <= SEND_SECONDS


class TestTheRecipient:
    @pytest.mark.parametrize(
        "text",
        [
            "",
            "-1001234567890",
            "-5",
            "0",
            "@owner",
            "12 34",
            "1e9",
            "\u0661\u0662",
            "9" * 16,
            "9" * 40,
            "0" * 19 + "7" * 20,
            str(2**52),
        ],
    )
    def test_only_a_persons_id_will_do(self, text: str) -> None:
        with pytest.raises(ValueError, match="not one person's chat id") as refused:
            Recipient(SecretString(text, name="TELEGRAM_CHAT_ID"))
        assert not text.strip("-0") or text not in str(refused.value)

    def test_control_one_is_accepted_and_not_shown(self) -> None:
        recipient = Recipient(SecretString(f" {OWNER}\n", name="TELEGRAM_CHAT_ID"))
        assert recipient.chat_id == OWNER
        assert f"{recipient} {recipient!r}" == "Recipient(*******11) Recipient(*******11)"

    @pytest.mark.parametrize("kind", ["group", "supergroup", "channel", None])
    async def test_telegram_is_asked_whether_it_is_a_private_chat(
        self, server: TelegramServer, kind: str | None
    ) -> None:
        server.chats[OWNER] = kind  # type: ignore[assignment]
        bot = _bot(server)
        says = "press Start" if kind is None else "not a private chat"
        with pytest.raises(BotRefusedError, match=says):
            await bot.listen(asyncio.Event())
        assert isinstance(await bot.send(CONNECTED()), NotSent)
        assert server.sent == []

    async def test_nothing_is_sent_before_that_is_known(self, server: TelegramServer) -> None:
        assert await _bot(server).send(CONNECTED()) == NotSent("the chat has not been checked yet")
        assert server.calls == []

    async def test_a_token_telegram_refuses_ends_it(self, server: TelegramServer) -> None:
        bot = _bot(server)
        async with Listening(bot) as listening:
            await eventually(lambda: server.being_waited_on)
            server.token = "another"
            server.write("x")
            await eventually(listening.task.done)
            with pytest.raises(BotRefusedError, match="refuses the bot's token"):
                listening.task.result()
            listening.task = asyncio.create_task(asyncio.sleep(0))


async def test_the_answer_to_a_command_says_that_nothing_happened(server: TelegramServer) -> None:
    """Someone who writes "stop" has to learn that nothing stopped."""
    bot = await _checked(server)
    await bot.send(NOTHING_DONE())
    assert server.texts[0].startswith("Nothing was done.")
    assert "cannot stop trading" in server.texts[0]
