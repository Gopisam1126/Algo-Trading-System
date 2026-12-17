"""The service commands' ``main`` and ``_serve``, in this process (E23-S08).

``tests/unit/test_service_commands.py`` and the integration tests run every
command as a PROCESS, as compose runs it - the only honest test of a command,
because this process's conftest has already configured what a command must
configure itself (SIT-011). Coverage does not follow a subprocess, though, and
two things are easier to probe here: every exception ``main`` can meet and the
exit code each becomes, and ``_serve`` releasing the engine and both Redis
clients on every way out.

``start_process`` is stubbed: it installs the process's log pipeline, which in
here would replace pytest's own handlers for every later test.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
from pathlib import Path
from typing import Any

import pytest
import yaml

from algotrader.broker.adapter import Venue
from algotrader.common.config import AppConfig
from algotrader.common.db.privilege import LeastPrivilegeError
from algotrader.common.entrypoint import EXIT_NOT_BUILT, EXIT_REFUSED, EXIT_WIRING
from algotrader.execution import __main__ as cmd
from algotrader.execution.composition import StartRefusedError

CODE = Path(__file__).resolve().parents[2]

#: Each refusing command's module and the service it names.
REFUSING = {
    "algotrader.orchestrator.__main__": "orchestrator",
    "algotrader.api.__main__": "api-server",
    "algotrader.notifier.__main__": "notifier",
    "algotrader.ingest.__main__": "market-ingest",
    "algotrader.signals.__main__": "signal-engine",
    "algotrader.macro.__main__": "macro-svc",
    "algotrader.premarket.__main__": "premarket-job",
    "algotrader.strategy.service": "strategy-svc",
}


def _config() -> AppConfig:
    raw = yaml.safe_load((CODE / "config" / "system.yaml").read_text(encoding="utf-8"))
    return AppConfig.model_validate(raw)


@pytest.mark.parametrize("module", sorted(REFUSING))
def test_each_refusing_main_exits_not_built_naming_its_service(
    module: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as raised:
        importlib.import_module(module).main()
    assert raised.value.code == EXIT_NOT_BUILT
    (message,) = caplog.messages
    assert message.startswith(f"{REFUSING[module]} is not built: ")


@pytest.fixture
def quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cmd, "start_process", lambda *a, **k: None)
    monkeypatch.setattr(cmd, "configure_event_loop_policy", lambda: None)


class TestMainMapsEachOutcomeToItsCode:
    def test_a_refused_configuration_is_78(
        self, quiet: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def bad() -> AppConfig:
            raise ValueError("risk.capital must be positive")

        monkeypatch.setattr(cmd, "load_config", bad)
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as raised:
            cmd.main()
        assert raised.value.code == EXIT_REFUSED
        assert "the configuration is refused: risk.capital must be positive" in caplog.text

    @pytest.mark.parametrize(
        ("error", "code", "said"),
        [
            (
                StartRefusedError(["the instrument master is empty"]),
                EXIT_REFUSED,
                "master is empty",
            ),
            (cmd._RefusedError(["set DATABASE_URL"]), EXIT_REFUSED, "set DATABASE_URL"),
            (LeastPrivilegeError("the login owns the audit log"), EXIT_REFUSED, "owns the audit"),
            (RuntimeError("a broken wire"), EXIT_WIRING, "RuntimeError: a broken wire"),
        ],
        ids=["start-refused", "refused", "least-privilege", "anything-else"],
    )
    def test_each_failure(
        self,
        quiet: None,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        error: Exception,
        code: int,
        said: str,
    ) -> None:
        async def serve(_config: AppConfig) -> None:
            raise error

        monkeypatch.setattr(cmd, "load_config", _config)
        monkeypatch.setattr(cmd, "_serve", serve)
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as raised:
            cmd.main()
        assert raised.value.code == code
        assert said in caplog.text

    def test_a_clean_stop_is_0(self, quiet: None, monkeypatch: pytest.MonkeyPatch) -> None:
        async def serve(_config: AppConfig) -> None:
            return None

        monkeypatch.setattr(cmd, "load_config", _config)
        monkeypatch.setattr(cmd, "_serve", serve)
        assert cmd.main() == 0


class _Released:
    """Records what ``_serve`` releases."""

    def __init__(self) -> None:
        self.released: list[str] = []


class _Quotes:
    def __init__(self, released: _Released) -> None:
        self._released = released

    def close(self) -> None:
        self._released.released.append("quotes")


class _Process:
    venue = Venue.PAPER
    source = object()

    def __init__(self) -> None:
        self.ran = False
        self.service = self

    async def run(self, _source: object, _stop: asyncio.Event) -> None:
        self.ran = True


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> tuple[_Released, dict[str, Any]]:
    """``_serve``'s collaborators, each recording - nothing reaches a database."""
    released, built = _Released(), {}

    async def engine(_db: object) -> str:
        return "engine"

    async def dispose(_engine: object) -> None:
        released.released.append("engine")

    async def close(_redis: object) -> None:
        released.released.append("redis")

    async def noeviction(_redis: object) -> None:
        return None

    async def build(_config: AppConfig, **kw: Any) -> _Process:
        built.update(kw)
        built["process"] = _Process()
        return built["process"]  # type: ignore[no-any-return]

    monkeypatch.setattr(cmd, "open_service_engine", engine)
    monkeypatch.setattr(cmd, "dispose", dispose)
    monkeypatch.setattr(cmd, "create_session_factory", lambda e: f"factory({e})")
    monkeypatch.setattr(cmd, "build_client", lambda *a: "redis")
    monkeypatch.setattr(cmd, "close", close)
    monkeypatch.setattr(cmd.sync_redis.Redis, "from_url", lambda *a, **k: _Quotes(released))
    monkeypatch.setattr(cmd, "assert_noeviction", noeviction)
    monkeypatch.setattr(cmd, "build_execution", build)
    monkeypatch.setattr(cmd, "stop_on_signals", lambda stop: None)
    return released, built


class TestServeReleasesEverything:
    def test_without_a_database_url_it_refuses_naming_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def no_url(_db: object) -> None:
            raise ValueError("no DATABASE_URL and no password")

        monkeypatch.setattr(cmd, "open_service_engine", no_url)
        with pytest.raises(cmd._RefusedError, match="set DATABASE_URL to the services' login"):
            asyncio.run(cmd._serve(_config()))

    def test_a_clean_run(
        self,
        wired: tuple[_Released, dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        released, built = wired
        monkeypatch.setenv(cmd.DATA_DIR_VARIABLE, str(tmp_path))
        with caplog.at_level(logging.INFO):
            asyncio.run(cmd._serve(_config()))
        assert built["process"].ran
        assert built["data_dir"] == tmp_path
        assert built["factory"] == "factory(engine)"
        assert "built over the paper venue" in caplog.text
        assert sorted(released.released) == ["engine", "quotes", "redis"]

    def test_redis_that_may_evict_refuses_and_releases(
        self, wired: tuple[_Released, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        released, built = wired

        async def evicts(_redis: object) -> None:
            raise RuntimeError("maxmemory-policy is allkeys-lru, not noeviction")

        monkeypatch.setattr(cmd, "assert_noeviction", evicts)
        with pytest.raises(cmd._RefusedError, match="not noeviction"):
            asyncio.run(cmd._serve(_config()))
        assert "process" not in built
        assert sorted(released.released) == ["engine", "quotes", "redis"]

    def test_a_refused_build_releases(
        self, wired: tuple[_Released, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        released, _ = wired

        async def refused(_config: AppConfig, **_kw: Any) -> None:
            raise StartRefusedError(["the instrument master is empty"])

        monkeypatch.setattr(cmd, "build_execution", refused)
        with pytest.raises(StartRefusedError, match="the instrument master is empty"):
            asyncio.run(cmd._serve(_config()))
        assert sorted(released.released) == ["engine", "quotes", "redis"]
