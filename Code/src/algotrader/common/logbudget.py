"""How many log lines a stranger may cause (E17-S01).

Requests are free, and many kinds reach the log before anyone has signed in: a CSP
report, an attempt while login is locked, a refusal of the gate's, a request that
fails (with its whole traceback, for as long as the database is down), one that
uvicorn cannot read. So does a message to the Telegram bot, which anyone may write
to (E19-S01). Without a bound, whoever can open the port can fill the disk and bury
the line that matters. Each kind has its own: ten at once, then one every six
seconds, and the next line written says how many were not.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable, Iterator
from typing import Final

__all__ = ["LogBudget", "budgeted"]

BURST: Final = 10
SECONDS_PER_LINE: Final = 6.0


class LogBudget:
    def __init__(self, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._monotonic = monotonic
        self._lines = float(BURST)
        self._at = monotonic()
        self._unsaid = 0

    def spend(self) -> int | None:
        """How many lines were dropped since the last, or ``None``: drop this one."""
        now = self._monotonic()
        self._lines = min(float(BURST), self._lines + (now - self._at) / SECONDS_PER_LINE)
        self._at = now
        if self._lines < 1:
            self._unsaid += 1
            return None
        self._lines -= 1
        unsaid, self._unsaid = self._unsaid, 0
        return unsaid


@contextlib.contextmanager
def budgeted(logger: logging.Logger, budget: LogBudget) -> Iterator[None]:
    """The same bound on a logger that somebody else's code writes to."""

    def within(record: logging.LogRecord) -> bool:
        unsaid = budget.spend()
        if unsaid:
            record.msg = f"{record.msg} ({unsaid} more not logged)"
        return unsaid is not None

    logger.addFilter(within)
    try:
        yield
    finally:
        logger.removeFilter(within)
