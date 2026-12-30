"""SIT: the notifier as it runs, from one evening to the next (E19-S01).

What ``python -m algotrader.notifier`` runs - ``_serve``, the production wiring - over
real Redis and a stand-in for Telegram that keeps the server's own rules about who is
ended by whom. The question: **through an outage of Telegram and of Redis, a restart, a
stranger and a stolen token, is anyone but the owner ever heard or answered, is the
owner told, and does the risk engine's health gate ever read the bot as well?**

Telegram itself is not real: no token exists here. Its rules are from its source.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator

import httpx
import pytest
import redis.asyncio as aioredis

from algotrader.common.config import load_config
from algotrader.common.health import HeartbeatHealth
from algotrader.common.secrets import EnvSecretsProvider
from algotrader.notifier import __main__ as cmd
from algotrader.notifier import bot as bot_module
from algotrader.notifier.service import NotifierRefusedError, prepare, run
from algotrader.notifier.telegram import API_BASE_URL
from tests.dashboard import Cable
from tests.telegram_api import (
    MORNING,
    OWNER,
    SECRET,
    STRANGER,
    TOKEN,
    TelegramServer,
    api,
    eventually,
)

pytestmark = [pytest.mark.integration]


class World:
    def __init__(self, redis: Cable, url: str) -> None:
        self.telegram = TelegramServer()
        self.redis = redis
        self._url = url
        self._stop: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None

    def caught(self, stop: asyncio.Event) -> None:
        self._stop = stop

    async def start(self) -> None:
        config, secrets = load_config(), EnvSecretsProvider()
        self._task = asyncio.create_task(
            cmd._serve(config, secrets, prepare(config.notifications, secrets))
        )

    async def stop(self) -> None:
        assert self._stop is not None and self._task is not None
        self._stop.set()
        await asyncio.wait_for(self._task, 5)
        self._task = None

    async def ended(self) -> None:
        assert self._task is not None
        task, self._task = self._task, None
        await asyncio.wait_for(task, 5)

    async def ensure_stopped(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def health(self) -> str:
        """What the risk engine's health gate says of this service, past the cable."""
        client = aioredis.Redis.from_url(self._url, decode_responses=True)
        try:
            wrong = await HeartbeatHealth(client).unhealthy_services(now=MORNING)
            return next((one for one in wrong or () if one.startswith("notifier")), "well")
        finally:
            await client.aclose()

    async def says(self, words: str) -> None:
        async with asyncio.timeout(8):
            while words not in await self.health():
                await asyncio.sleep(0.02)

    async def steal(self) -> object:
        """Someone with the token asks for the updates too, and waits."""
        stolen = {"timeout": 1, "allowed_updates": ["message"]}
        url = f"{API_BASE_URL}/bot{TOKEN}/getUpdates"
        return (await self.telegram(httpx.Request("POST", url, json=stolen))).json()


@pytest.fixture
async def world(
    redis_url: str, redis_client: object, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[World]:
    cable = Cable(redis_url)
    await cable.plug()
    built = World(cable, redis_url)
    monkeypatch.setenv("REDIS_URL", cable.url)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(OWNER))
    monkeypatch.setattr(cmd, "TelegramApi", lambda token: api(built.telegram))
    monkeypatch.setattr(cmd, "_utc_now", lambda: MORNING)
    monkeypatch.setattr(cmd, "stop_on_signals", built.caught)
    monkeypatch.setattr(cmd, "run", lambda bot, heart, stop: run(bot, heart, stop, beat_every=0.05))
    monkeypatch.setattr(bot_module, "FIRST_BACKOFF", 0.02)
    monkeypatch.setattr(bot_module, "MAX_BACKOFF", 0.05)
    yield built
    await built.ensure_stopped()
    await cable.pull()


async def test_from_one_evening_to_the_next(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    telegram = world.telegram

    # 20:00. Telegram is out of reach when the service starts. It waits, and says so.
    telegram.scripted["getMe"] = [httpx.ConnectError("down")] * 20
    await world.start()
    await world.says("no updates from Telegram")
    # It comes back. The gate still does not read the bot as well: nothing alerts yet.
    await eventually(lambda: telegram.being_waited_on)
    await world.says("(DEGRADED: no service's alerts are sent yet")

    # The owner writes; so does a stranger, and somebody puts the bot in a group.
    telegram.write("stop everything", chat=STRANGER)
    telegram.write("/start", chat=-1009, chat_type="supergroup")
    telegram.write("is it running?")
    await eventually(lambda: len(telegram.sent) == 1)
    assert telegram.sent[0][0] == OWNER and "Nothing was done" in telegram.texts[0]

    # 23:00. Redis goes. The bot is still there, and the gate is not told it is well.
    await world.redis.pull()
    telegram.write("still there?")
    await eventually(lambda: len(telegram.sent) == 2)
    await world.redis.plug()

    # 02:00. The host restarts. What the owner wrote meanwhile is read once.
    await world.stop()
    telegram.write("good morning")
    await world.start()
    await eventually(lambda: len(telegram.sent) == 3 and telegram.being_waited_on)
    assert telegram.queue == [], "and confirmed, or it would come again"

    # 11:00. The token is stolen, and the thief waits for updates like we do.
    caplog.clear()
    thief = asyncio.create_task(world.steal())
    await eventually(lambda: "someone else uses the bot's token" in caplog.text)
    await eventually(lambda: any("someone else" in t.lower() for t in telegram.texts))
    await world.says("someone else uses the bot's token")
    await asyncio.gather(thief, return_exceptions=True)
    # The thief goes away. The token is still stolen, and it still says so.
    await eventually(lambda: telegram.being_waited_on)
    await asyncio.sleep(0.2)
    assert "someone else uses" in await world.health()

    # The owner replaces the token. Until .env has the new one, the bot refuses.
    await world.stop()
    telegram.token = "987654321:" + "N" * 35
    await world.start()
    with pytest.raises(NotifierRefusedError, match="refuses the bot's token"):
        await world.ended()

    # Through all of it nobody else was written to, and nothing secret was logged.
    assert {chat for chat, *_ in telegram.sent} == {OWNER}
    assert {c for m, p in telegram.calls if m == "sendMessage" for c in [p["chat_id"]]} == {OWNER}
    assert not {method for method, _ in telegram.calls} & {"setWebhook", "logOut", "close"}
    assert SECRET[:12] not in caplog.text and str(STRANGER) not in caplog.text


async def test_a_redis_that_accepts_and_never_answers_does_not_silence_it(world: World) -> None:
    await world.start()
    await eventually(lambda: world.telegram.being_waited_on)
    world.redis.silence()
    for number in range(3):
        world.telegram.write(f"{number}")
    await eventually(lambda: len(world.telegram.sent) == 3)
    await world.stop()
