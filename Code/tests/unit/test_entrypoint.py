"""E23-S08: a service that cannot run says why, with a code that says which."""

from __future__ import annotations

import asyncio
import logging
import signal

import pytest

from algotrader.common import entrypoint
from algotrader.common.entrypoint import (
    EXIT_NOT_BUILT,
    EXIT_REFUSED,
    EXIT_WIRING,
    not_built,
    refuse,
    stop_on_signals,
    wiring_failed,
)
from algotrader.common.text import MAX_DETAIL

#: A connection string with a password in it, assembled so the secret scanner
#: does not read the literal as a credential.
DSN = "postgresql://svc:" + "hunter2-not-real" + "@timescaledb:5432/algotrader"


class TestTheExitCodes:
    def test_three_distinct_codes_none_of_them_zero_or_one(self) -> None:
        """0 is success and 1 is any unhandled Python error: neither may mean
        "refused", or a refusal could not be told from a crash or a stop."""
        codes = {EXIT_NOT_BUILT, EXIT_REFUSED, EXIT_WIRING}
        assert len(codes) == 3 and not codes & {0, 1, 2}

    def test_not_built(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exited:
            not_built("api-server", "the dashboard is E17-S01's")
        assert exited.value.code == EXIT_NOT_BUILT
        assert caplog.messages == ["api-server is not built: the dashboard is E17-S01's"]

    def test_refuse_names_every_reason(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exited:
            refuse("execution-svc", ["no Kite credential in KITE_API_KEY", "no session"])
        assert exited.value.code == EXIT_REFUSED
        assert caplog.messages == [
            "execution-svc refused to start: no Kite credential in KITE_API_KEY; no session"
        ]

    def test_a_wiring_failure_names_the_exception_and_keeps_its_traceback(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        try:
            raise ConnectionRefusedError("timescaledb:5432 refused")
        except ConnectionRefusedError as exc:
            error = exc
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exited:
            wiring_failed("execution-svc", error)
        assert exited.value.code == EXIT_WIRING
        (record,) = caplog.records
        assert record.getMessage() == (
            "execution-svc failed to start: ConnectionRefusedError: timescaledb:5432 refused"
        )
        assert record.exc_info is not None and record.exc_info[1] is error


class TestTheLineIsSafe:
    def test_a_refusal_must_name_its_reason(self) -> None:
        with pytest.raises(ValueError, match="names its reason"):
            refuse("x", ["", "   "])

    def test_a_credential_in_a_reason_is_scrubbed(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit, match=r"^78$"):
            refuse("execution-svc", [f"could not connect to {DSN}"])
        assert "hunter2" not in caplog.text

    def test_scrubbed_before_it_is_cut(self, caplog: pytest.LogCaptureFixture) -> None:
        """A DSN cut before its '@' no longer matches the pattern that scrubs
        it (E20-S05): redact first, then bound the length."""
        # The cut (MAX_DETAIL - 24 kept) falls between the password and its '@':
        # the password is kept and the '@' that makes it a URI is not.
        keep = MAX_DETAIL - 24
        reason = "x" * (keep - DSN.index("@") - 1) + " " + DSN
        assert "hunter2" in reason[:keep] and "@" not in reason[:keep]  # control
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit, match=r"^78$"):
            refuse("execution-svc", [reason])
        assert "hunter2" not in caplog.text

    def test_a_newline_cannot_forge_a_second_line(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit, match=r"^69$"):
            not_built("x", "reason\nCRITICAL kill switch disarmed by operator")
        (message,) = caplog.messages
        assert "\n" not in message and "\\n" in message

    def test_a_long_reason_is_bounded(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit, match=r"^78$"):
            refuse("x", ["y" * 100_000])
        (message,) = caplog.messages
        assert len(message) < MAX_DETAIL + 100


class TestStopOnSignals:
    def test_sigterm_and_sigint_set_the_event(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Captured rather than raised: Windows' loops have no handlers, and a
        skip here would be a skip in the gate."""

        async def go() -> tuple[dict[int, object], asyncio.Event]:
            loop = asyncio.get_running_loop()
            registered: dict[int, object] = {}
            monkeypatch.setattr(
                loop, "add_signal_handler", lambda sig, cb: registered.__setitem__(sig, cb)
            )
            stop = asyncio.Event()
            stop_on_signals(stop)
            return registered, stop

        registered, stop = asyncio.run(go())
        assert set(registered) == {signal.SIGTERM, signal.SIGINT}
        handler = registered[signal.SIGTERM]
        assert callable(handler)
        handler()
        assert stop.is_set()

    def test_a_loop_without_signal_handlers_is_not_an_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def go() -> None:
            loop = asyncio.get_running_loop()

            def unsupported(*_args: object) -> None:
                raise NotImplementedError

            monkeypatch.setattr(loop, "add_signal_handler", unsupported)
            stop_on_signals(asyncio.Event())

        asyncio.run(go())


def test_logging_is_installed_when_nothing_has_installed_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal before ``start_process`` still reaches the log pipeline."""
    installed: list[str] = []
    monkeypatch.setattr(entrypoint, "start_process", lambda service, **_: installed.append(service))
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    with pytest.raises(SystemExit, match=r"^69$"):
        not_built("orchestrator", "E23-S09")
    assert installed == ["orchestrator"]
