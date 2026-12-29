"""The record of an act, on disk before the act is done (E17-S01). **Safety-critical.**

``AuditWriter.write`` is for a service that decides something, records it, and goes on
when that is over. The dashboard answers someone: it stops waiting at a limit, and it
may be ended at any moment. Two things were lost that way. An act whose COMMIT was
answered after the limit - a disk slow to sync, a connection that died between the two
- was done, refused to the browser, and nowhere to be found (review of 28 Dec 2026: a
passkey registered, another revoked, a login). And a process that ended while it waited
for the chain took the entry with it.

**The decision.** :meth:`AheadWriter.intend` puts the entries on disk, fsynced, just
before the COMMIT they tell of. Once that is answered, :meth:`~AheadWriter.settle`
says so, with a rename, and :meth:`~AheadWriter.land` takes them into the chain. When it
was not answered in time, or the process ended in between, nobody can say whether the
act was done, and that is what the chain says: the outcome :data:`NOT_KNOWN`, with what
was meant beside it. So no act is done and has no trace, wherever it stops.

**The alternatives rejected.** Writing only after the COMMIT, and an entry when it
fails: as good while the process lives, and it costs the same one fsync. The entry in
the act's own transaction: exact, but the chain has one lock for nine services, and
a login would wait for whichever of them is stuck with it.

**A file for each entry.** So there is no count of the lines already done, which a full
disk refuses to take, and a file that cannot be read keeps up no other.

**Once, and not never.** The chain's own COMMIT can be carried out and answered too
late as well, or the process can end before the file is gone. So only an entry that this
process has never tried goes in unseen: any other is looked for first, under the chain's
lock, which an earlier try holds until it is over (:meth:`~AheadWriter._there`). Until
the third look, on 29 Dec 2026, each try on a slow disk added the same row again.

A disk that takes nothing does not stop the act, because the owner may need the page
most when the machine is in trouble: the entry is then in this process's memory until
the chain has it, and whole in the log. It misses from the chain only if the process
ends before that.

**What would make this wrong.** Two processes at work in one directory: each would
land the other's, both at once, and take an act in hand for one that a dead process left. So a
directory that more than one can use is used under :func:`sole_user`: the host's
command does, and the service that lands what a cut-off one left (``land_left``).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
import os
import sys
import time
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from algotrader.common.audit import (
    _CHAIN_LOCK_SQL,
    AuditEntry,
    AuditError,
    AuditWriter,
    _append_durably,
    _is_outage,
    _prepared,
    _with_now,
    canonical_json,
)
from algotrader.common.db.engine import unit_of_work
from algotrader.common.db.limits import within
from algotrader.common.text import escape_controls

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

__all__ = ["NOT_KNOWN", "AheadWriter", "Intent", "in_doubt", "sole_user"]

log = logging.getLogger(__name__)

#: The outcome of an act that may have been done.
NOT_KNOWN: Final = "NOT_KNOWN"

#: A file whose act is about to be done, and one whose act was.
_INTENT: Final = ".intent"
_DONE: Final = ".done"


@dataclass(frozen=True)
class Intent:
    """The entries for one act, each with its file, or ``None`` if the disk took none."""

    kept: tuple[tuple[AuditEntry, Path | None], ...]


def in_doubt(entry: AuditEntry) -> AuditEntry:
    """The same entry, saying that nobody knows whether it came to that."""
    return replace(entry, outcome=NOT_KNOWN, payload={**entry.payload, "meant": entry.outcome})


class AheadWriter(AuditWriter):
    """An :class:`AuditWriter` for a service that answers someone. The directory is its own."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        directory: Path | str,
        insert_seconds: float,
    ) -> None:
        """``insert_seconds``: how long one entry may wait for the database, the chain's
        lock included, before it is left for later."""
        super().__init__(session_factory, buffer_dir=directory)
        self._insert_seconds = insert_seconds
        self._count = 0
        #: Files of acts that are being done now.
        self._open: set[Path] = set()
        #: Files there is no more use for, and that could not be removed.
        self._spent: set[Path] = set()
        #: What the disk did not take, or has only as an intent.
        self._unkept: list[AuditEntry] = []
        #: What this process has written and not tried to land: no chain has it.
        self._new: set[tuple[uuid.UUID, dt.datetime | None]] = set()
        self._trouble: type[Exception] | None = None

    def intend(self, entries: Sequence[AuditEntry]) -> Intent:
        """Keep the entries for an act that is done next. :meth:`settle` must follow.

        Raises ``AuditError`` for an entry that is wrong, and the act is then not to be
        done: it would be missing from the record without a word. None is written before
        all are seen to be right, or the first would tell of an act that was refused.
        """
        right = [_prepared(one if one.ts is not None else _with_now(one)) for one in entries]
        self._new.update((entry.correlation_id, entry.ts) for entry in right)
        return Intent(tuple((entry, self._keep(entry)) for entry in right))

    def _keep(self, entry: AuditEntry) -> Path | None:
        when = (entry.ts or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
        self._count += 1
        path = self._buffer_dir / f"{when:%Y%m%dT%H%M%S%f}-{os.getpid()}-{self._count:06d}{_INTENT}"
        try:
            self._buffer_dir.mkdir(parents=True, exist_ok=True)
            _append_durably(path, entry.as_buffer_line())
        except OSError as exc:
            self._not_kept(entry, exc)
            self._remove(path)  # half of it may be there
            return None
        self._open.add(path)
        return path

    @staticmethod
    def _not_kept(entry: AuditEntry, exc: OSError) -> None:
        log.critical(
            "AUDIT DISK UNUSABLE (%s). Until the chain has this entry, only this line and "
            "this process do: %s",
            type(exc).__name__,
            escape_controls(entry.as_buffer_line()),
        )

    def settle(self, intent: Intent, *, done: bool) -> None:
        """Say what became of the act: it was done, or nobody knows. Never raises."""
        for entry, path in intent.kept:
            if path is None:
                self._unkept.append(entry if done else in_doubt(entry))
                continue
            self._open.discard(path)
            if not done:
                continue  # as a process that ends here leaves it
            try:
                path.rename(path.with_suffix(_DONE))
            except OSError as exc:
                # The intent stays until the chain has the entry (:meth:`_land`): should
                # the process end first, that is all there is to say that it was done.
                self._not_kept(entry, exc)
                self._unkept.append(entry)
                self._spent.add(path)

    def waiting(self) -> int:
        """How many entries are not in the chain yet, as far as the disk can be read."""
        on_disk = 0
        with contextlib.suppress(OSError):  # it is asked at the end, for the log
            on_disk = len(self._files())
        return on_disk + len(self._open) + len(self._unkept)

    def not_on_disk(self) -> int:
        """How many of those only this process has, and the log."""
        return len(self._unkept)

    async def land(self) -> bool:
        """Put what waits into the chain, oldest first. True when nothing is left.

        For the service to call when an act is done, and while it runs: the next act can
        be days away. **Never raises**: whatever is wrong with the disk or the database,
        a service that answers someone goes on doing so, says that it is degraded, and
        tries again. The log says what is wrong when that changes, not at every try.
        """
        async with self._local_lock:
            try:
                await self._land()
            except Exception as exc:
                self._say(exc)
                return False
            if self._trouble is not None:
                log.warning("audit entries reach the chain again")
            self._trouble = None
            return True

    def _say(self, exc: Exception) -> None:
        if type(exc) is not self._trouble:
            log.error(
                "AUDIT ENTRIES DO NOT REACH THE CHAIN and are tried again. %s has them, "
                "but for %d that only this process has",
                self._buffer_dir,
                len(self._unkept),
                exc_info=exc,
            )
        self._trouble = type(exc)

    async def land_left(self) -> bool:
        """:meth:`land`, for a directory that is another program's: what one of its runs
        left there. While one is at work there is nothing to do: it lands its own. So it is
        when the lock cannot be had, because then nobody can say whether one is; but what
        waits there is not in the chain, and that is not well."""
        if not self._buffer_dir.exists():
            return True
        try:
            with sole_user(self._buffer_dir, or_raise=True) as nobody_there:
                return await self.land() if nobody_there else True
        except OSError as exc:
            with contextlib.suppress(OSError):  # one that cannot be listed may hold some
                if not self._files():
                    return True
            self._say(exc)
            return False

    def _files(self) -> list[Path]:
        """What waits on disk, by name and so by time. An intent that nobody is about to
        settle was left by a process that ended."""
        if not self._buffer_dir.exists():
            return []
        return sorted(
            path
            for path in self._buffer_dir.iterdir()
            if path.suffix in {_INTENT, _DONE} and path not in self._open | self._spent
        )

    async def _land(self) -> None:
        stuck: OSError | None = None
        files: list[Path] = []
        try:
            files = self._files()
        except OSError as exc:
            stuck = exc  # what only this process has can land all the same
        for path in files:
            try:
                entry = self._read(path)
            except OSError as exc:
                stuck = exc  # it stays, and the others need not wait for it
                continue
            if entry is not None:
                await self._put(in_doubt(entry) if path.suffix == _INTENT else entry)
            self._remove(path)
        while self._unkept:
            await self._put(self._unkept[0])
            del self._unkept[0]
        for path in tuple(self._spent):  # last: one can be the intent of an entry above
            self._remove(path)
        if stuck is not None:
            raise stuck

    def _read(self, path: Path) -> AuditEntry | None:
        """The entry in this file. ``None``: it holds none, and what it holds is in
        quarantine, where somebody can look at it."""
        # What is not UTF-8 is no JSON either once it is escaped.
        line = path.read_text(encoding="utf-8", errors="backslashreplace").strip()
        try:
            return _prepared(AuditEntry.from_buffer_line(line))
        except (ValueError, KeyError, TypeError, AuditError) as exc:
            self._quarantine(line, exc)
            return None

    async def _put(self, entry: AuditEntry) -> None:
        """Into the chain, or into quarantine if the database refuses it on its merits."""
        key = (entry.correlation_id, entry.ts)
        never_tried = key in self._new
        self._new.discard(key)
        try:
            await within(self._insert_seconds, self._once(entry, look=not never_tried))
        except Exception as exc:
            if _is_outage(exc):
                raise
            self._quarantine(entry.as_buffer_line(), exc)

    async def _once(self, entry: AuditEntry, *, look: bool) -> None:
        if not (look and await self._there(entry)):
            await self._insert(entry)

    async def _there(self, entry: AuditEntry) -> bool:
        """Whether the chain has this entry: an earlier try was carried out, and its answer
        did not arrive. For one in doubt, the entry that is sure says it too, and better.

        The lock comes first. An earlier try that is not over yet holds it.
        """
        facts = (entry.symbol_id, entry.reason_code, entry.latency_ms, entry.service)
        same = {(entry.outcome, canonical_json(entry.payload))}
        if entry.outcome == NOT_KNOWN and "meant" in entry.payload:
            sure = {name: value for name, value in entry.payload.items() if name != "meant"}
            same.add((entry.payload["meant"], canonical_json(sure)))
        async with unit_of_work(self._factory) as db:
            await db.execute(text(_CHAIN_LOCK_SQL))
            rows = await db.execute(
                text(
                    "SELECT outcome, payload, symbol_id, reason_code, latency_ms, service "
                    "FROM decision_log WHERE correlation_id = :id AND ts = :ts AND stage = :stage"
                ),
                {"id": str(entry.correlation_id), "ts": entry.ts, "stage": entry.stage},
            )
            return any(
                (outcome, canonical_json(payload)) in same and tuple(others) == facts
                for outcome, payload, *others in rows
            )

    def _remove(self, path: Path) -> None:
        """A file that will not go is not landed again while this process lives."""
        try:
            path.unlink(missing_ok=True)
        except OSError:
            self._spent.add(path)
        else:
            self._spent.discard(path)


def _take(lock: int) -> bool:
    try:
        if sys.platform == "win32":
            msvcrt.locking(lock, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@contextlib.contextmanager
def sole_user(directory: Path, *, wait: float = 0.0, or_raise: bool = False) -> Iterator[bool]:
    """Whether ``directory`` is this process's alone, until the block ends.

    Asked for ``wait`` seconds. The kernel holds the lock, so it is given back however
    the process ends. Where the disk will not have the lock's file, the answer is yes:
    without the lock an entry can be there twice, and a refusal would stop the owner
    from revoking a passkey because a disk is full. Or it is the ``OSError``, for one
    that has something better to do than to go on (``or_raise``).
    """
    try:
        directory.mkdir(parents=True, exist_ok=True)
        lock = os.open(directory / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        if or_raise:
            raise
        log.warning("nobody can say who else uses %s (%s)", directory, type(exc).__name__)
        yield True
        return
    try:
        until = time.monotonic() + wait
        while not (taken := _take(lock)) and time.monotonic() < until:
            time.sleep(0.1)
        yield taken
    finally:
        os.close(lock)
