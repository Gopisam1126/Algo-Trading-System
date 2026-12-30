"""The bot's token is written nowhere, and nothing can be pointed at us (E19-S01, AC2, AC4).

The token is part of every address the client asks for. So the probe is every way a
request can end, with the deployed log at DEBUG, and the token looked for in pieces.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import traceback
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from algotrader.common.config import NotificationConfig
from algotrader.common.health import HeartbeatWriter
from algotrader.common.logging import NOISY_LIBRARIES
from algotrader.common.secrets import EnvSecretsProvider, SecretString
from algotrader.notifier import bot as bot_module
from algotrader.notifier.bot import Bot
from algotrader.notifier.messages import SECOND_READER, Template
from algotrader.notifier.service import Heart, NotifierRefusedError, prepare
from algotrader.notifier.telegram import API_BASE_URL, Kind, Method, TelegramApi, TelegramError
from tests.ai_api import deployed_logging
from tests.import_closure import closure
from tests.telegram_api import (
    MORNING,
    OWNER,
    SECRET,
    TOKEN,
    Listening,
    TelegramServer,
    api,
    failure,
    owner,
)

CODE = Path(__file__).resolve().parents[2]
ADDRESS = f"{API_BASE_URL}/bot{TOKEN}/getUpdates"
PIECES = [SECRET[i : i + 8] for i in range(len(SECRET) - 7)]


def _found(text: str) -> list[str]:
    return [piece for piece in PIECES if piece in text]


ENDINGS: dict[str, httpx.Response | Exception] = {
    "no connection": httpx.ConnectError(f"cannot connect to {ADDRESS}"),
    "cut off": httpx.ReadError(ADDRESS, request=httpx.Request("POST", ADDRESS)),
    "bad address": httpx.InvalidURL(ADDRESS),
    "a defect": RuntimeError(ADDRESS),
    "not json": httpx.Response(502, text=f"<a href='{ADDRESS}'>"),
    "redirect": httpx.Response(302, headers={"location": f"https://evil.example/bot{TOKEN}/x"}),
    "quoted back": failure(400, f"Bad Request: no method in {ADDRESS}"),
    "refused": failure(401, f"Unauthorized {TOKEN}"),
    "not found": failure(404, "Not Found"),
    "busy": failure(429, f"Too Many Requests {TOKEN}", retry_after=0),
    "conflict": failure(409, f"Conflict: {ADDRESS}"),
    "no description": httpx.Response(400, json={"ok": False}),
    "not an object": httpx.Response(200, json=[TOKEN]),
}


class TestTheTokenIsWrittenNowhere:
    def test_control_the_probe_finds_it(self) -> None:
        assert len(_found(ADDRESS)) == len(PIECES) > 20

    @pytest.mark.parametrize("ending", ENDINGS.values(), ids=ENDINGS.keys())
    async def test_not_in_an_error(self, ending: httpx.Response | Exception) -> None:
        async def answer(_: httpx.Request) -> httpx.Response:
            if isinstance(ending, Exception):
                raise ending
            return ending

        with pytest.raises(TelegramError, match=r"\w: ") as raised:
            await api(answer).call(Method.GET_UPDATES, seconds=5)
        shown = "".join(traceback.format_exception(raised.value))
        assert not _found(shown + repr(raised.value) + repr(vars(raised.value)))

    async def test_not_in_the_log_the_heartbeat_or_a_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """All of them at once, through the bot, and what the owner is told."""
        monkeypatch.setattr(bot_module, "FIRST_BACKOFF", 0.01)
        monkeypatch.setattr(bot_module, "MAX_BACKOFF", 0.01)
        server = TelegramServer()
        fatal = {"refused", "not found"}
        once = [ending for name, ending in ENDINGS.items() if name not in fatal]
        server.scripted["getUpdates"] = list(once)
        server.scripted["sendMessage"] = list(once)
        beats: list[str] = []

        class Redis:
            async def set(self, _key: str, value: str, **_: Any) -> None:
                beats.append(value)

        async def fails(_: object) -> None:
            raise RuntimeError(f"while asking {ADDRESS}")

        with deployed_logging(monkeypatch) as out:
            for name in NOISY_LIBRARIES:  # as if somebody had turned them on
                logging.getLogger(name).setLevel(logging.DEBUG)
            made = api(server)
            for name in NOISY_LIBRARIES:
                logging.getLogger(name).setLevel(logging.DEBUG)
            bot = Bot(made, owner(), fails, sleep=lambda _: asyncio.sleep(0))
            heart = Heart(HeartbeatWriter(Redis(), service="notifier"), bot, clock=lambda: MORNING)
            server.write("x")
            async with Listening(bot):
                while not server.being_waited_on:
                    await heart.beat()
                    await asyncio.sleep(0.005)
            while server.scripted["sendMessage"]:
                await bot.send(SECOND_READER(said=ADDRESS))
            await bot.send(SECOND_READER(said=ADDRESS))
        log = out.getvalue()
        assert "HTTP Request: POST" in log, "control: the library's own lines are in it"
        assert "could not be handled" in log and "someone else uses" in log
        assert any("no updates" in one for one in beats) and server.texts
        for where in (log, "".join(beats), "".join(server.texts), repr(bot), repr(made)):
            assert not _found(where)

    def test_nor_by_a_script_that_never_configured_the_log(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``httpx`` logs the address of every request at INFO, and only the deployed
        handler has the redactor."""
        out = io.StringIO()
        handler = logging.StreamHandler(out)
        root = logging.getLogger()
        monkeypatch.setattr(root, "handlers", [handler])
        monkeypatch.setattr(root, "level", logging.DEBUG)
        for name in NOISY_LIBRARIES:
            logging.getLogger(name).setLevel(logging.NOTSET)

        async def go() -> None:
            await api(TelegramServer()).call(Method.GET_ME, seconds=5)
            logging.getLogger("script").info("done")

        asyncio.run(go())
        assert "done" in out.getvalue() and not _found(out.getvalue())

    @pytest.mark.parametrize("bad", ["12:short", "no colon", f"{TOKEN}/../x", f"{TOKEN}\n", ""])
    def test_one_that_is_not_a_token_is_refused_without_being_shown(self, bad: str) -> None:
        with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN is not a bot token") as refused:
            TelegramApi(SecretString(bad, name="TELEGRAM_BOT_TOKEN"))
        assert not _found(str(refused.value))

    def test_nor_in_a_refusal_to_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN + "!")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", f"-{OWNER}")
        with pytest.raises(NotifierRefusedError, match="not a bot token") as refused:
            prepare(NotificationConfig(), EnvSecretsProvider())
        assert not _found(str(refused.value)) and str(OWNER) not in str(refused.value)


class TestWhereItGoes:
    async def test_only_to_telegram_whatever_the_environment_says(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
        made = TelegramApi(SecretString(TOKEN, name="TELEGRAM_BOT_TOKEN"))
        assert made._http.trust_env is False and made._http._mounts == {}
        assert made._http.follow_redirects is False
        await made.aclose()

    async def test_a_redirect_is_not_followed(self) -> None:
        asked: list[str] = []

        async def away(request: httpx.Request) -> httpx.Response:
            asked.append(request.url.host)
            return httpx.Response(302, headers={"location": "https://evil.example/"})

        with pytest.raises(TelegramError, match="HTTP 302") as raised:
            await api(away).call(Method.GET_ME, seconds=5)
        assert raised.value.kind is Kind.UNREADABLE and asked == ["api.telegram.org"]


class TestNothingComesIn:
    def test_the_client_cannot_set_a_webhook(self) -> None:
        """AC2. ``setWebhook`` is not a call it can make, and no file names it as one."""
        assert {one.value for one in Method} == {
            "getMe",
            "getChat",
            "getUpdates",
            "sendMessage",
            "deleteWebhook",
        }

    def test_the_container_publishes_no_port(self) -> None:
        services = yaml.safe_load((CODE / "ops" / "docker-compose.yml").read_text("utf-8"))
        notifier = services["services"]["notifier"]
        assert "ports" not in notifier and "expose" not in notifier
        assert set(notifier["networks"]) == {"core", "notify-egress"}
        assert "ports" in services["services"]["api-server"], "control: one that does"


def test_the_notifier_cannot_reach_a_broker_an_order_or_the_database() -> None:
    reached = closure(["algotrader.notifier.__main__", "algotrader.notifier.setup"])
    assert "httpx" in reached, "control: it was followed"
    # The settings know each broker's rate limits; that file has no code to call one.
    reached = {n for n in reached if not n.startswith("algotrader.broker.profiles")}
    for package in ("broker.", "execution", "strategy", "signals", "ai", "api", "common.db"):
        assert not {n for n in reached if n.startswith(f"algotrader.{package}")}, package
    assert not reached & {"kiteconnect", "sqlalchemy", "psycopg", "anthropic", "uvicorn"}


def test_a_template_never_asks_for_a_secret() -> None:
    from algotrader.notifier import messages

    holes = {h for one in vars(messages).values() if isinstance(one, Template) for h in one.limits}
    assert json.dumps(sorted(holes)) == '["said"]', "a new hole is looked at here first"
