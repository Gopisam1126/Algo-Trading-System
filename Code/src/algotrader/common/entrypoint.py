"""How a service process starts, refuses, and stops (E23-S08).

Every ``python -m`` command compose runs is one of two things:

* a **composition root** - it builds its service from validated config, says
  ``READY`` in its heartbeat only when it is (E20-S05), and exits non-zero on
  a wiring error; or
* a **refusal** - a service whose package is not built yet, or one missing a
  dependency it needs to run safely, logs WHY and exits with a code that
  says which.

## The design record

**The decision.** No command exits silently and none idles: a service that
cannot run says so in one log line naming the reason (and, for one not built,
the story that builds it), then exits with :data:`EXIT_NOT_BUILT`,
:data:`EXIT_REFUSED` or :data:`EXIT_WIRING`. ``docker compose ps`` shows the
code without anyone opening a log.

**The alternative rejected.** A placeholder that stays up and idles. It reads
as ``running`` in ``docker compose ps`` while doing nothing - the state audit
ARC-001 found (every container "up", nothing working). An idle process beats
no heartbeat either, so the health gate refuses entries both ways; exiting
just stops it looking alive. Compose restarts it with Docker's growing
back-off, so a refused service costs a log line every so often, not a loop.

**The failure it prevents.** A stack that looks started and is not; a LIVE
process that starts without a dependency it needs to trade safely and fails
at its first order instead of at its start.

**What would make this wrong.** A supervisor that pages on any exit - then a
refusal would need to idle instead, and say so in its heartbeat.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from collections.abc import Iterable
from typing import Final, NoReturn

from algotrader.common.logging import configure_logging, redact
from algotrader.common.text import one_safe_line

__all__ = [
    "EXIT_NOT_BUILT",
    "EXIT_REFUSED",
    "EXIT_WIRING",
    "not_built",
    "refuse",
    "start_process",
    "stop_on_signals",
    "wiring_failed",
]

#: The package behind this command has no service yet (sysexits EX_UNAVAILABLE).
EXIT_NOT_BUILT: Final = 69
#: A dependency the service needs to run safely is missing, or its config is
#: refused (sysexits EX_CONFIG) - LIVE without a broker session, for one.
EXIT_REFUSED: Final = 78
#: Building the service failed: a defect or an unreachable store, not a
#: missing dependency (sysexits EX_SOFTWARE).
EXIT_WIRING: Final = 70

log = logging.getLogger(__name__)


def start_process(service: str, *, level: str = "INFO") -> None:
    """Install the redacting log pipeline for a service process, first thing."""
    configure_logging(level=level, service=service)


def _ensure_logging(service: str) -> None:
    if not logging.getLogger().handlers:
        start_process(service)


def _say(service: str, kind: str, reasons: Iterable[str]) -> str:
    # Redacted BEFORE it is cut: a connection string cut before its '@' no
    # longer matches the pattern that would scrub it (E20-S05's lesson).
    named = [one_safe_line(redact(r)) for r in reasons if r.strip()]
    if not named:
        raise ValueError(f"{service}: a refusal names its reason")
    return f"{service} {kind}: " + "; ".join(named)


def not_built(service: str, reason: str) -> NoReturn:
    """Refuse to start a service whose package is not built yet."""
    _ensure_logging(service)
    log.error(_say(service, "is not built", [reason]))
    raise SystemExit(EXIT_NOT_BUILT)


def refuse(service: str, reasons: Iterable[str]) -> NoReturn:
    """Refuse to start a built service: a dependency it needs is missing."""
    _ensure_logging(service)
    log.error(_say(service, "refused to start", reasons))
    raise SystemExit(EXIT_REFUSED)


def wiring_failed(service: str, error: BaseException) -> NoReturn:
    """Exit non-zero on a failure to build or run: never a silent zero.

    The traceback goes to the log (the redacting filter scrubs it); the one
    line names the exception's type and its message.
    """
    _ensure_logging(service)
    log.error(
        _say(service, "failed to start", [f"{type(error).__name__}: {error}"]),
        exc_info=(type(error), error, error.__traceback__),
    )
    raise SystemExit(EXIT_WIRING)


def stop_on_signals(stop: asyncio.Event) -> None:
    """Set ``stop`` on SIGTERM (``docker compose stop``) and SIGINT.

    The service's loops finish the iteration they are in - a reconciliation
    loop sleeps thirty seconds between cycles, so compose gives execution-svc
    a longer stop grace than Docker's ten - and return. The sleep is not cut
    short: the square-off timer shares it to wait for a cancelled stop to
    settle before it exits, and a stop that never settled is a position with
    no exit sent. A SIGKILL anyway is what the record-before-send rule
    recovers from (E15-S02). Windows' event loops have no
    ``add_signal_handler``; there Ctrl-C raises KeyboardInterrupt as usual.
    """
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)
