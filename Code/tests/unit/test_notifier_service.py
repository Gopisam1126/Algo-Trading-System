"""How the notifier starts, what its heartbeat says, and how it is set up (E19-S01)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest

from algotrader.common import config as config_module
from algotrader.common.config import NotificationConfig
from algotrader.common.entrypoint import EXIT_REFUSED, EXIT_WIRING
from algotrader.common.enums import SystemMode
from algotrader.common.health import HeartbeatWriter
from algotrader.common.secrets import EnvSecretsProvider, SecretString
from algotrader.notifier import __main__ as cmd
from algotrader.notifier import bot as bot_module
from algotrader.notifier import setup as setup_command
from algotrader.notifier.bot import Bot, Recipient
from algotrader.notifier.service import (
    BOT_TOKEN,
    CHAT_ID,
    NO_ALERTS_YET,
    Heart,
    NotifierRefusedError,
    prepare,
    run,
)
from algotrader.notifier.telegram import Method
from tests.telegram_api import (
    MORNING,
    OWNER,
    SECOND,
    STRANGER,
    TOKEN,
    Heard,
    Listening,
    TelegramServer,
    api,
    eventually,
    failure,
    owner,
)

CODE = Path(__file__).resolve().parents[2]


@pytest.fixture
def server() -> TelegramServer:
    return TelegramServer()


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bot_module, "FIRST_BACKOFF", 0.01)


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BOT_TOKEN, TOKEN)
    monkeypatch.setenv(CHAT_ID, str(OWNER))


class FakeRedis:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.beats: list[dict[str, Any]] = []

    async def set(self, key: str, value: str, **_: Any) -> None:
        assert key == "control:health:notifier"
        if self.error:
            raise self.error
        self.beats.append(json.loads(value))


def _heart(redis: FakeRedis, bot: Bot, **over: Any) -> Heart:
    return Heart(HeartbeatWriter(redis, service="notifier"), bot, clock=lambda: MORNING, **over)


class TestPrepare:
    def test_what_it_was_given(self, configured: None) -> None:
        ready = prepare(NotificationConfig(), EnvSecretsProvider())
        assert ready.token.reveal() == TOKEN and ready.recipient.chat_id == OWNER
        assert TOKEN not in repr(ready) and str(OWNER) not in repr(ready)

    def test_everything_wrong_is_said_at_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(BOT_TOKEN, raising=False)
        monkeypatch.setenv(CHAT_ID, "@the_owner")
        with pytest.raises(NotifierRefusedError) as refused:
            prepare(NotificationConfig(), EnvSecretsProvider())
        token, chat = refused.value.reasons
        assert token.startswith(f"{BOT_TOKEN} is not set")
        assert chat.startswith(f"{CHAT_ID} is not one person's chat id")

    @pytest.mark.parametrize("named", [str(OWNER), f" {OWNER} "])
    def test_a_config_that_names_the_same_person_is_fine(
        self, configured: None, named: str
    ) -> None:
        prepare(NotificationConfig(recipients=[named]), EnvSecretsProvider())

    @pytest.mark.parametrize("named", [[str(STRANGER)], [str(OWNER), str(STRANGER)], [""]])
    def test_one_that_names_anybody_else_is_refused(
        self, configured: None, named: list[str]
    ) -> None:
        try:
            config = NotificationConfig(recipients=named)
        except ValueError:
            return  # two people do not even load
        with pytest.raises(NotifierRefusedError, match="someone other than") as refused:
            prepare(config, EnvSecretsProvider())
        assert str(STRANGER) not in str(refused.value)


class TestTheHeartbeat:
    async def test_it_is_degraded_while_no_alert_is_sent(self, server: TelegramServer) -> None:
        """The health gate must not read a working bot as "someone will hear"."""
        redis = FakeRedis()
        bot = Bot(api(server), owner(), Heard())
        async with Listening(bot):
            await eventually(lambda: bot.trouble() == [])
            await _heart(redis, bot).beat()
            await _heart(redis, bot, missing=None).beat()
        assert [(b["state"], b["detail"]) for b in redis.beats] == [
            ("DEGRADED", NO_ALERTS_YET),
            ("READY", None),
        ]

    async def test_it_says_what_is_wrong(self, server: TelegramServer) -> None:
        redis = FakeRedis()
        await _heart(redis, Bot(api(server), owner(), Heard()), missing=None).beat()
        [beat] = redis.beats
        assert beat["state"] == "DEGRADED"
        assert beat["detail"] == "Telegram has not answered yet"

    async def test_redis_is_not_what_the_bot_needs(
        self, server: TelegramServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        heard, stop = Heard(), asyncio.Event()
        bot = Bot(api(server), owner(), heard)
        redis = FakeRedis(ConnectionError("redis://:hunter2@host"))
        task = asyncio.create_task(run(bot, _heart(redis, bot), stop, beat_every=0.01))
        await eventually(lambda: caplog.text.count("heartbeat write failed") > 2)
        server.write("still there?")
        await eventually(lambda: heard.texts == ["still there?"])
        stop.set()
        await asyncio.wait_for(task, 2)
        assert "hunter2" not in caplog.text


class TestRun:
    async def test_a_stop_does_not_wait_for_the_long_poll(self, server: TelegramServer) -> None:
        stop, redis = asyncio.Event(), FakeRedis()
        bot = Bot(api(server), owner(), Heard())
        task = asyncio.create_task(run(bot, _heart(redis, bot), stop))
        await eventually(lambda: server.being_waited_on)
        stop.set()
        await asyncio.wait_for(task, 1)
        assert redis.beats and not server.being_waited_on

    async def test_nor_for_a_heartbeat_that_loses_its_cancellation(
        self, server: TelegramServer
    ) -> None:
        told: list[int] = []

        async def beat() -> None:
            while len(told) < 2:
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    told.append(1)

        stop, bot = asyncio.Event(), Bot(api(server), owner(), Heard())
        heart = _heart(FakeRedis(), bot)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(heart, "beat", beat)
            task = asyncio.create_task(run(bot, heart, stop))
            await eventually(lambda: server.being_waited_on)
            stop.set()
            await asyncio.wait_for(task, 2)
        assert len(told) == 2, "control: the first was lost"

    async def test_a_refusal_ends_it(self, server: TelegramServer) -> None:
        server.token = "1:" + "x" * 35
        bot = Bot(api(server), owner(), Heard())
        with pytest.raises(NotifierRefusedError, match="refuses the bot's token"):
            await asyncio.wait_for(run(bot, _heart(FakeRedis(), bot), asyncio.Event()), 2)

    async def test_a_defect_ends_it_and_is_not_hidden(self, server: TelegramServer) -> None:
        bot = Bot(api(server), owner(), Heard())
        heart = _heart(FakeRedis(), bot)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(heart, "_clock", lambda: 1 / 0)
            stop = asyncio.Event()
            task = asyncio.create_task(run(bot, heart, stop))
            await asyncio.sleep(0.05)
            stop.set()
            await asyncio.wait_for(task, 2)
            patch.setattr(bot, "listen", _broken)
            with pytest.raises(ZeroDivisionError):
                await asyncio.wait_for(run(bot, heart, asyncio.Event()), 2)


async def _broken(_: asyncio.Event) -> None:
    raise ZeroDivisionError


class TestTheProcess:
    """``main()`` with the network and Redis replaced, and its exit codes."""

    @pytest.fixture(autouse=True)
    def world(
        self, configured: None, server: TelegramServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.stops: list[asyncio.Event] = []
        monkeypatch.setattr(cmd, "TelegramApi", lambda token: api(server))
        monkeypatch.setattr(cmd, "build_client", lambda *_: SimpleNamespace(set=FakeRedis().set))
        monkeypatch.setattr(cmd, "stop_on_signals", self.stops.append)
        monkeypatch.setattr(cmd, "start_process", lambda *_, **__: None)

    def _stop_when(
        self, true: Callable[[], object], server: TelegramServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def watched(bot: Bot, heart: Heart, stop: asyncio.Event) -> None:
            async def end() -> None:
                await eventually(true)
                stop.set()

            await asyncio.gather(run(bot, heart, stop), end())

        monkeypatch.setattr(cmd, "run", watched)

    def test_it_answers_the_owner_and_stops_cleanly(
        self, server: TelegramServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Until E19-S04 no message does anything, and it says so: silence after
        "stop" would read as stopped."""
        server.write("stop trading now")
        server.write("stop", chat=STRANGER)
        self._stop_when(lambda: server.sent and server.being_waited_on, server, monkeypatch)
        assert cmd.main() == 0
        [(chat, text, _)] = server.sent
        assert chat == OWNER and "Nothing was done" in text and len(self.stops) == 1

    def test_78_when_telegram_refuses_it(
        self, server: TelegramServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        server.token = "1:" + "x" * 35
        with pytest.raises(SystemExit) as ended:
            cmd.main()
        assert ended.value.code == EXIT_REFUSED
        assert "notifier refused to start: Telegram refuses the bot's token" in caplog.text

    def test_78_on_a_bad_configuration(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("ALGOTRADER_CONFIG", "no/such.yaml")
        with pytest.raises(SystemExit) as ended:
            cmd.main()
        assert ended.value.code == EXIT_REFUSED and "configuration is refused" in caplog.text

    def test_70_on_a_defect(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(cmd, "Bot", lambda *_: 1 / 0)
        with pytest.raises(SystemExit) as ended:
            cmd.main()
        assert ended.value.code == EXIT_WIRING and "ZeroDivisionError" in caplog.text


class Owner:
    """What the setup command prints, and an owner who does what it asks."""

    def __init__(self, server: TelegramServer, *, first: Callable[[str], None] | None = None):
        self.server, self.first = server, first
        self.lines: list[str] = []

    def __call__(self, line: str) -> None:
        self.lines.append(line)
        if "send it this code: " in line:
            code = line.rsplit(" ", 1)[1]
            if self.first:
                self.first(code)
            self.server.write(code)

    @property
    def said(self) -> str:
        return "\n".join(self.lines)


class TestSetup:
    async def test_it_finds_the_owner_and_tries_the_bot(self, server: TelegramServer) -> None:
        owner_ = Owner(server)
        assert await setup_command.setup(api(server), owner_) == 0
        assert "@example_bot" in owner_.said and f"{CHAT_ID}={OWNER}" in owner_.said
        assert [chat for chat, *_ in server.sent] == [OWNER]
        Recipient(SecretString(owner_.said.split(f"{CHAT_ID}=")[1].split()[0], name=CHAT_ID))
        # The code is not left for the notifier to answer.
        assert await api(server).call(Method.GET_UPDATES, seconds=2, timeout=0) == []

    async def test_only_the_code_says_who_the_owner_is(self, server: TelegramServer) -> None:
        """Anyone can write to a bot, and somebody may have done so first."""

        def others(code: str) -> None:
            server.write("hello", chat=STRANGER)
            server.write(code[:-1], chat=STRANGER)
            server.write(code, chat=-100123, chat_type="group")
            server.arrive({"edited_message": {"text": code, "chat": {"id": STRANGER}}})
            server.arrive({"message": None})

        server.chats[-100123] = "group"
        owner_ = Owner(server, first=others)
        assert await setup_command.setup(api(server), owner_) == 0
        assert f"{CHAT_ID}={OWNER}" in owner_.said and str(STRANGER) not in owner_.said

    async def test_nobody_answers(
        self, server: TelegramServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lines: list[str] = []
        find = setup_command.find_chat

        async def briefly(*args: Any) -> int | None:
            return await find(*args, wait_seconds=0.01)

        monkeypatch.setattr(setup_command, "find_chat", briefly)
        assert await setup_command.setup(api(server), lines.append) == 1
        assert "did not arrive" in lines[-1] and not server.sent

    @pytest.mark.parametrize(
        ("method", "answer", "says"),
        [
            ("getUpdates", failure(409, SECOND), "Stop the notifier first"),
            ("getMe", failure(401, "Unauthorized"), "Unauthorized"),
            ("getMe", httpx.ConnectError("x"), "ConnectError"),
            ("getChat", failure(400, "Bad Request: chat not found"), "press Start"),
            ("sendMessage", failure(403, "Forbidden: bot was blocked by the user"), "blocked"),
        ],
    )
    async def test_what_went_wrong_is_said(
        self, server: TelegramServer, method: str, answer: Any, says: str
    ) -> None:
        server.scripted[method] = [answer]
        owner_ = Owner(server)
        assert await setup_command.setup(api(server), owner_) == 1
        assert says in owner_.lines[-1]

    @pytest.mark.parametrize(
        ("token", "says"), [(None, "is not set"), ("not a token", "is not a bot token")]
    )
    def test_without_a_token(
        self,
        token: str | None,
        says: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(setup_command, "start_process", lambda *_, **__: None)
        monkeypatch.delenv(BOT_TOKEN, raising=False)
        if token:
            monkeypatch.setenv(BOT_TOKEN, token)
        assert setup_command.main(EnvSecretsProvider()) == 1
        said = capsys.readouterr().out
        assert says in said and "not a token" not in said

    def test_the_command(
        self,
        configured: None,
        server: TelegramServer,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(setup_command, "start_process", lambda *_, **__: None)
        monkeypatch.setattr(setup_command, "TelegramApi", lambda token: api(server))
        server.scripted["getMe"] = [failure(401, "Unauthorized")]
        assert setup_command.main(EnvSecretsProvider()) == 1
        assert "Unauthorized" in capsys.readouterr().out


@pytest.fixture(scope="module")
def doctor() -> ModuleType:
    path = CODE / "scripts" / "doctor.py"
    spec = importlib.util.spec_from_file_location("script_doctor_telegram", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # @dataclass looks its module up there
    spec.loader.exec_module(module)
    return module


class TestDoctor:
    @pytest.fixture
    def judge(
        self, doctor: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> Callable[[SystemMode], tuple[list[str], list[str]]]:
        def ask(mode: SystemMode) -> tuple[list[str], list[str]]:
            loaded = SimpleNamespace(
                system=SimpleNamespace(mode=mode), notifications=NotificationConfig()
            )
            monkeypatch.setattr(config_module, "load_config", lambda: loaded)
            report = doctor.Report()
            doctor.check_notifier(report)
            return report.warnings, report.failures

        return ask

    @pytest.mark.parametrize("mode", [SystemMode.PAPER, SystemMode.LIVE])
    def test_a_good_one(
        self,
        judge: Callable[[SystemMode], tuple[list[str], list[str]]],
        configured: None,
        capsys: pytest.CaptureFixture[str],
        mode: SystemMode,
    ) -> None:
        assert judge(mode) == ([], [])
        said = capsys.readouterr().out
        assert "Telegram bot configured" in said and TOKEN not in said and str(OWNER) not in said

    @pytest.mark.parametrize(
        ("chat", "says"),
        [(None, "Telegram not configured"), ("-5", "the notifier would refuse to start")],
    )
    def test_a_fault_is_as_grave_as_the_mode(
        self,
        judge: Callable[[SystemMode], tuple[list[str], list[str]]],
        monkeypatch: pytest.MonkeyPatch,
        chat: str | None,
        says: str,
    ) -> None:
        monkeypatch.delenv(BOT_TOKEN, raising=False)
        monkeypatch.delenv(CHAT_ID, raising=False)
        if chat:
            monkeypatch.setenv(BOT_TOKEN, TOKEN)
            monkeypatch.setenv(CHAT_ID, chat)
        assert judge(SystemMode.PAPER) == ([says], [])
        assert judge(SystemMode.LIVE) == ([], [says])

    def test_doctor_asks(self) -> None:
        source = (CODE / "scripts" / "doctor.py").read_text(encoding="utf-8")
        assert "    check_notifier(r)\n" in source.split("def main()", 1)[1]


def test_the_libraries_that_log_addresses_are_quiet() -> None:
    api(TelegramServer())
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
