"""Who may sign in, how often they may try, and for how long (E17-S01). **Safety-critical.**

The dashboard will carry the kill switch and the approvals. This module is the
only code that creates a session.

## The design record

**One row decides.** Every attempt - TOTP or passkey, from any browser, in any
process - first locks ``dashboard_login_guard``'s one row, then reads the clock,
then judges, then records the result in the same transaction. So the count
cannot be split between methods, raced by parallel requests, escaped with a new
cookie or cleared by a restart. The alternative, a counter per client address or
in memory, fails each of those.

**Five refusals in a row lock login for fifteen minutes**, for both methods, and a
successful login starts the count again. While locked nothing is judged: a right
code and a wrong one get the same answer, and neither extends the lock. After it
the count starts from zero. Whatever is wrong with an attempt - a wrong code, a
used one, a passkey nobody registered, a signature cut in half - it counts, and
the answer to the browser is the same; the reason is in the log.

**One thing is not an attempt:** an answer in which there is no live challenge to be
read. This process did not make it for this browser within the last two minutes, or it
was answered before, or the answer is too damaged to say. No passkey can make it
right, so nothing is guessed with it, and counting it would let a stranger lock login
with five empty requests. It gets the same answer, and a line in the log.

**A session is a random token the browser holds and an HMAC the database holds**
(``keyring.py``). A login always makes a new one and ends the one the browser
arrived with. It ends twelve hours after it began. The row says when that is, and
a seal over the row says that this service wrote it so: whoever else has the
services' database login can delete it and put it back as it was, and cannot
prolong it. ADR-0002 lists what else that login can do here - clear the lock,
above all - and why it is accepted for now. The guideline behind the twelve hours
(NIST SP 800-63B rev. 3) also ends a session after thirty idle minutes; the approved
criterion does not, and whether it should is an open question for the owner.

**A clock that was ahead and is put right** leaves things behind that lie in the
future. A session that has not begun is not one, and is removed; a lock cannot end
later than fifteen minutes from now. Both at the next heartbeat, so that neither
comes back when its time does. The last time step stays: until its time is
reached no code is accepted, and a passkey is (DEPLOYMENT section 6).

**A passkey is added only by someone who can run a command on the host.** The
page asks for a one-time code that ``python -m algotrader.api.manage enrol``
prints, and only a signed-in browser sees the page. So the first passkey is not
an open door, and a stolen TOTP code or an unlocked laptop cannot plant a
permanent way in. The alternative, trusting the first browser to arrive, is a
race on the day the system is installed and again every time the table is empty.

**A database that does not answer raises.** Nothing here has a fallback: the gate
turns the exception into a refusal (``gate.py``), and every wait is bounded, also
on a connection whose other end is gone (``common/db/limits.py``).

**Every act leaves an audit entry, and a stuck chain does not keep the owner out.**
The entry is on disk before the act's COMMIT, and goes into the chain after it
(``common/audit_ahead.py``). The chain has one lock for nine services, and one of them
can stop while holding it: past the limit the answer goes, and the entry lands when
the chain is free again. A COMMIT that is not answered in time may have gone through:
the browser gets its refusal, and the chain and the log say that the outcome is not
known, and of what. So they do when the process ends in between. An entry is lost
only if the disk takes nothing and the process then ends before the chain has it, and
the log has it all the same.

**What a stranger can repeat is counted, not repeated.** Judged attempts are five
to a lock. Those made while it is locked are one entry for the first, the tenth,
the hundredth and so on, with the count; so are guesses at an enrolment code when
there is none. Nobody judges them, so nobody can say whether one was right.

**What would make this wrong.** A second user (the guard's one row would let one
lock out the other), or a second key: see ``keyring.py``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Final, TypeVar

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from algotrader.api import totp
from algotrader.api.keyring import Keyring
from algotrader.api.passkeys import (
    Challenges,
    PasskeyRefusedError,
    Purpose,
    RelyingParty,
    credential_id_of,
)
from algotrader.common.audit import AuditEntry
from algotrader.common.audit_ahead import AheadWriter, Intent
from algotrader.common.db.engine import unit_of_work
from algotrader.common.db.limits import within
from algotrader.common.db.models import (
    DashboardEnrolment,
    DashboardLoginGuard,
    DashboardPasskey,
    DashboardSession,
    DecisionLog,
)
from algotrader.common.logbudget import LogBudget
from algotrader.common.logging import redact
from algotrader.common.secrets import SecretString
from algotrader.common.text import one_safe_line

__all__ = [
    "DATABASE_SECONDS",
    "ENROLMENT_LIFETIME",
    "LOCK_FOR",
    "MAX_FAILURES",
    "MAX_PASSKEYS",
    "SERVICE",
    "SESSION_LIFETIME",
    "EnrolmentRefusedError",
    "Login",
    "LoginStoreError",
    "PasskeyFacts",
    "Refused",
    "Revoked",
    "Session",
    "SignedIn",
    "fingerprint",
]

log = logging.getLogger(__name__)

T = TypeVar("T")

SERVICE: Final = "api-server"
STAGE: Final = "DASHBOARD_LOGIN"

#: AC2. Bounds in code, like every other hard bound (invariant 2).
MAX_FAILURES: Final = 5
LOCK_FOR: Final = dt.timedelta(minutes=15)
#: AC3, NIST SP 800-63B rev. 3 section 4.2.3.
SESSION_LIFETIME: Final = dt.timedelta(hours=12)
ENROLMENT_LIFETIME: Final = dt.timedelta(minutes=10)
MAX_ENROLMENT_ATTEMPTS: Final = 5
MAX_PASSKEYS: Final = 10

#: How long any one visit to the database may take before it is a refusal, an
#: attempt's wait for its turn included, and then how long the answer waits for the
#: audit entry.
DATABASE_SECONDS: Final = 5.0

_TOKEN: Final = re.compile(r"[A-Za-z0-9_-]{43}")  # secrets.token_urlsafe(32)
_LABEL: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}")
#: No 0/O, 1/I/L or U: it is read off a terminal and typed into a phone.
_CODE_ALPHABET: Final = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
_CODE_LENGTH: Final = 10
#: See :func:`_about`.
_PASSKEYS: Final = uuid.UUID("6f1d3c0e-52a7-4f0b-9a55-1b1f0f7c2d17")
_TOO_MANY: Final = "Too many passkeys are registered: revoke one first."
_BAD_CODE: Final = (
    "That code is not accepted. Run `python -m algotrader.api.manage enrol` on the host for a "
    "new one."
)


class LoginStoreError(RuntimeError):
    """The login tables do not hold what the migration put there."""


class EnrolmentRefusedError(Exception):
    """A passkey was not added. The message is for the signed-in owner."""


@dataclass(frozen=True)
class Session:
    method: str
    created_at: dt.datetime
    expires_at: dt.datetime


@dataclass(frozen=True)
class SignedIn:
    token: SecretString
    expires_at: dt.datetime


@dataclass(frozen=True)
class Refused:
    """``locked_until`` is set when login is locked, before or by this attempt."""

    locked_until: dt.datetime | None = None


@dataclass(frozen=True)
class PasskeyFacts:
    fingerprint: str
    label: str
    created_at: dt.datetime
    last_used_at: dt.datetime | None
    #: False when this service did not write the row. It cannot sign in.
    genuine: bool


class Revoked(Enum):
    """What ``revoke_passkey`` found."""

    REMOVED = "removed"
    #: No passkey has that id, and the audit chain knows it.
    GONE = "gone"
    #: Nor does the chain.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class _No:
    """Why an attempt failed: a fixed code for the record, a detail for the log."""

    code: str
    detail: str = ""
    #: The how-manieth guess it was, where that is counted.
    attempts: int = 1


#: Refused without being judged.
_LOCKED: Final = _No("WHILE_LOCKED")
#: Refused, and not a guess: no answer to it could have been right.
_STALE: Final = _No("NO_CHALLENGE")
_NO_CODE: Final = _No("NO_ENROLMENT_CODE", "none is outstanding")

#: What a work in turn is given: its transaction, the locked row, and the time.
_Work = Callable[[AsyncSession, DashboardLoginGuard, dt.datetime], Awaitable[T]]

#: Why not, or what the record should say of the credential that was right.
_Judge = Callable[
    [AsyncSession, DashboardLoginGuard, dt.datetime], Awaitable[_No | Mapping[str, str]]
]


@dataclass(frozen=True)
class _Judged:
    """What became of an attempt, for the browser and for the record."""

    result: SignedIn | Refused
    no: _No | None = None
    facts: Mapping[str, str] = field(default_factory=dict)
    replaced: Session | None = None


@dataclass(frozen=True)
class _NotEnrolled:
    said: str
    code: _No | None = None


class _Tally:
    """Counts what may come without end. Tells which to record: 1, 10, 100, ..."""

    def __init__(self) -> None:
        self._during: object = None
        self._count = 0

    def add(self, during: object) -> int | None:
        """The count, if this is one to record. It begins again with each ``during``."""
        if during != self._during:
            self._during, self._count = during, 0
        self._count += 1
        return self._count if self._count == 10 ** (len(str(self._count)) - 1) else None


def fingerprint(credential_id: bytes) -> str:
    """A short name for a passkey, for the owner to type."""
    return hashlib.sha256(credential_id).hexdigest()[:12]


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _at_most(locked_until: dt.datetime | None, now: dt.datetime) -> dt.datetime | None:
    """A lock ends within fifteen minutes. One that says more was set by a clock
    that was ahead: still a lock, but not until that time comes round."""
    return None if locked_until is None else min(locked_until, now + LOCK_FOR)


def _about(passkey: str) -> uuid.UUID:
    """One id for all that the chain says of a passkey's coming and going, by which it
    is found there (``ix_audit_correlation``)."""
    return uuid.uuid5(_PASSKEYS, passkey)


def _of_passkey(outcome: str, reason: str | None, passkey: str, **payload: str) -> AuditEntry:
    entry = _entry(outcome, reason, passkey=passkey, **payload)
    return replace(entry, correlation_id=_about(passkey))


def _nothing(_done: object) -> Sequence[AuditEntry]:
    return ()


def _entry(outcome: str, reason: str | None, **payload: str) -> AuditEntry:
    return AuditEntry(
        correlation_id=uuid.uuid4(),
        stage=STAGE,
        outcome=outcome,
        service=SERVICE,
        payload=dict(payload),
        reason_code=reason,
    )


def _ended(session: Session, how: str, client: str) -> AuditEntry:
    """``signed_in_at`` finds the GRANTED entry. Neither the token nor its MAC does."""
    return _entry(
        "ENDED",
        how,
        method=session.method,
        signed_in_at=session.created_at.astimezone(dt.UTC).isoformat(),
        client=client,
    )


class Login:
    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        *,
        keyring: Keyring,
        totp_secret: SecretString,
        relying_party: RelyingParty,
        audit: AheadWriter,
        clock: Callable[[], dt.datetime] = _utc_now,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        totp.check_secret(totp_secret)
        self._factory = factory
        self._keyring = keyring
        self._totp_secret = totp_secret
        self._rp = relying_party
        self._audit = audit
        self._clock = clock
        self._challenges = Challenges(monotonic)
        self._locked_lines = LogBudget()
        self._odd_lines = LogBudget()
        self._stale_lines = LogBudget()
        self._while_locked = _Tally()
        self._without_code = _Tally()
        # The row lock is what serialises attempts, here and in any other
        # process. This one only keeps a crowd of them from each holding a
        # pooled connection while it waits for that row.
        self._turn = asyncio.Lock()
        self._landing: set[asyncio.Future[bool]] = set()

    async def _visit(
        self,
        work: Callable[[AsyncSession], Awaitable[T]],
        record: Callable[[T], Sequence[AuditEntry]] = _nothing,
        *,
        in_turn: bool = False,
    ) -> T:
        """``work`` in one transaction, or ``TimeoutError`` at its limit.

        What ``record`` says of the outcome is on disk before the COMMIT.

        ``in_turn``: one at a time. The limit covers the wait for a turn as well:
        behind a database that hangs, the tenth in the queue would otherwise wait ten
        times as long. And the turn is held here, not by the work, so it ends with the
        limit whatever has become of the connection.
        """
        limit = asyncio.get_running_loop().time() + DATABASE_SECONDS
        kept: list[Intent] = []
        given_up = False

        async def visit() -> T:
            async with unit_of_work(self._factory) as db:
                done = await work(db)
                await db.flush()  # what the database refuses here was not done
                if given_up:
                    # The driver can lose the word to stop. The caller has been
                    # refused, and its code must not have been used up.
                    raise TimeoutError
                if entries := record(done):
                    kept.append(self._audit.intend(entries))
                return done

        try:
            if in_turn:
                async with asyncio.timeout_at(limit):
                    await self._turn.acquire()
            try:
                done = await within(limit - asyncio.get_running_loop().time(), visit())
            finally:
                if in_turn:
                    self._turn.release()
        except BaseException as exc:
            given_up = True
            for intent in kept:
                self._doubt(intent, exc)
            raise
        for intent in kept:
            self._audit.settle(intent, done=True)
        if kept:
            await self._land()
        return done

    def _doubt(self, intent: Intent, exc: BaseException) -> None:
        """The COMMIT went out and was not answered. No limit on these lines: each took
        a visit's whole time, or was a service that stops."""
        self._audit.settle(intent, done=False)
        for entry, _ in intent.kept:
            log.error(
                "it is not known whether this was done (%s): %s %s %s",
                type(exc).__name__,
                entry.outcome,
                entry.reason_code or "",
                one_safe_line(json.dumps(entry.payload)),
            )

    async def _land(self) -> None:
        """Wait for the entries as long as a visitor may wait. They go on without."""
        landing = asyncio.ensure_future(self._audit.land())
        self._landing.add(landing)
        landing.add_done_callback(self._landing.discard)
        await asyncio.wait({landing}, timeout=DATABASE_SECONDS)

    async def recorded(self) -> None:
        """Let the entries that are on their way land. For the end of the process.

        Within a limit, or Docker ends the process instead (``stop_grace_period``
        in the compose file is longer than this and what comes before it). What
        has not landed by then is on disk, and lands when the service is back.
        """
        if self._landing:
            await asyncio.wait(self._landing, timeout=DATABASE_SECONDS)

    def _guarded(self, work: _Work[T]) -> Callable[[AsyncSession], Awaitable[T]]:
        """``work`` with the guard's row locked: any other that needs it waits."""

        async def guarded(db: AsyncSession) -> T:
            guard = await self._guard(db, lock=True)
            # Judged by the time it runs at, however long it waited for the row.
            now = self._clock()
            guard.locked_until = _at_most(guard.locked_until, now)
            return await work(db, guard, now)

        return guarded

    @staticmethod
    async def _guard(db: AsyncSession, *, lock: bool) -> DashboardLoginGuard:
        query = select(DashboardLoginGuard).where(DashboardLoginGuard.id == 1)
        guard = await db.scalar(query.with_for_update() if lock else query)
        if guard is None:
            # Unknown, not zero: without the row nobody can say how many
            # attempts have failed, so there is no attempt.
            raise LoginStoreError("dashboard_login_guard holds no row; run the migrations")
        return guard

    # -- signing in ---------------------------------------------------------

    async def locked_until(self) -> dt.datetime | None:
        """Until when login is locked, or ``None``. Raises if it cannot be read."""

        async def read(db: AsyncSession) -> dt.datetime | None:
            return (await self._guard(db, lock=False)).locked_until

        now = self._clock()
        until = _at_most(await self._visit(read), now)
        return until if until is not None and now < until else None

    async def check(self) -> None:
        """Raise unless an attempt made now would be judged.

        It takes an attempt's own way there: the same row, locked, and the same
        limit. A plain read does not prove it: a page is served while the row is held
        by something that hangs. It does not wait in turn: the row is free as soon as
        the attempt in hand is over, and behind a crowd of 256 a turn came after 4 s
        of the 5 (28 Dec 2026), so that a stranger could have the service say it is
        degraded, which refuses new entries. All it changes is what a clock that was
        ahead has left behind.
        """

        async def sweep(db: AsyncSession, _guard: DashboardLoginGuard, now: dt.datetime) -> int:
            early = delete(DashboardSession).where(DashboardSession.created_at > now)
            return len((await db.scalars(early.returning(DashboardSession.token_mac))).all())

        def record(swept: int) -> Sequence[AuditEntry]:
            return [_entry("ENDED", "CLOCK_WAS_AHEAD", sessions=str(swept))] if swept else ()

        if swept := await self._visit(self._guarded(sweep), record):
            log.warning("%d session(s) from the future ended: the clock was ahead", swept)

    async def with_totp(
        self, code: str, *, previous: str | None, client: str
    ) -> SignedIn | Refused:
        async def judge(
            _db: AsyncSession, guard: DashboardLoginGuard, now: dt.datetime
        ) -> _No | Mapping[str, str]:
            step = totp.matching_step(
                self._totp_secret, code, now=now, last_step=guard.last_totp_step
            )
            if step is None:
                return _No("WRONG_CODE")
            guard.last_totp_step = step
            return {}

        return await self._attempt("totp", judge, previous=previous, client=client)

    def passkey_options(self, browser: str) -> dict[str, Any]:
        return self._rp.login_options(self._challenges.issue(Purpose.LOGIN, browser))

    async def with_passkey(
        self, credential: Mapping[str, Any], *, browser: str, previous: str | None, client: str
    ) -> SignedIn | Refused:
        async def judge(
            db: AsyncSession, _guard: DashboardLoginGuard, now: dt.datetime
        ) -> _No | Mapping[str, str]:
            challenge = self._challenges.take(Purpose.LOGIN, browser, credential)
            if challenge is None:
                return _STALE
            credential_id = credential_id_of(credential)
            row = await db.get(DashboardPasskey, credential_id) if credential_id else None
            if row is None:
                return _No("UNKNOWN_PASSKEY")
            if not self._genuine(row):
                log.critical(
                    "the passkey row %s was not written by %s: something else with the "
                    "services' database login wrote it, or DASHBOARD_SESSION_SECRET changed",
                    fingerprint(row.credential_id),
                    SERVICE,
                )
                return _No("FORGED_PASSKEY")
            try:
                count = self._rp.verify_login(
                    credential,
                    challenge=challenge,
                    public_key=row.public_key,
                    sign_count=row.sign_count,
                )
            except PasskeyRefusedError as exc:
                return _No("BAD_ASSERTION", str(exc))
            row.sign_count = count
            row.last_used_at = now
            return {"passkey": fingerprint(row.credential_id)}

        return await self._attempt("passkey", judge, previous=previous, client=client)

    async def _attempt(
        self, method: str, judge: _Judge, *, previous: str | None, client: str
    ) -> SignedIn | Refused:
        """The one path to a session. See the module docstring."""

        async def decide(db: AsyncSession, guard: DashboardLoginGuard, now: dt.datetime) -> _Judged:
            if guard.locked_until is not None and now < guard.locked_until:
                if (unsaid := self._locked_lines.spend()) is not None:
                    log.warning(
                        "dashboard login refused: locked (%s from %s; %d more not logged)",
                        method,
                        client,
                        unsaid,
                    )
                return _Judged(Refused(guard.locked_until), _LOCKED)
            guard.locked_until = None
            found = await judge(db, guard, now)
            if not isinstance(found, _No):
                guard.failures = 0
                signed_in, replaced = await self._open_session(db, method, now, previous)
                return _Judged(signed_in, None, found, replaced)
            if found is _STALE:
                return _Judged(Refused(), found)
            if guard.failures + 1 >= MAX_FAILURES:
                guard.failures = 0
                guard.locked_until = now + LOCK_FOR
                return _Judged(Refused(guard.locked_until), found)
            guard.failures += 1
            return _Judged(Refused(), found)

        def record(judged: _Judged) -> Sequence[AuditEntry]:
            return self._entries(method, judged, client)

        judged = await self._visit(self._guarded(decide), record, in_turn=True)
        self._say(method, judged, client)
        return judged.result

    async def _open_session(
        self, db: AsyncSession, method: str, now: dt.datetime, previous: str | None
    ) -> tuple[SignedIn, Session | None]:
        """The new session, and the one it ends if the browser came with one."""
        token = SecretString(secrets.token_urlsafe(32), name="dashboard session")
        old = None if previous is None else self._keyring.session_mac(previous)
        # With ``old`` None this compares with NULL, which is no row.
        gone = delete(DashboardSession).where(
            (DashboardSession.expires_at <= now)
            | (DashboardSession.created_at > now)
            | (DashboardSession.token_mac == old)
        )
        ended = (await db.scalars(gone.returning(DashboardSession))).all()
        replaced = next((self._as_session(r, now) for r in ended if r.token_mac == old), None)
        expires_at = now + SESSION_LIFETIME
        mac = self._keyring.session_mac(token.reveal())
        db.add(
            DashboardSession(
                token_mac=mac,
                method=method,
                created_at=now,
                expires_at=expires_at,
                seal=self._keyring.session_seal(
                    token_mac=mac, method=method, created_at=now, expires_at=expires_at
                ),
            )
        )
        return SignedIn(token, expires_at), replaced

    def _entries(self, method: str, judged: _Judged, client: str) -> Sequence[AuditEntry]:
        """One audit row per judged attempt: at most five between locks.

        ``DENIED``, not ``REFUSED``: that word is a signal that did not trade
        (``models.REJECTION_OUTCOMES``), and a mistyped code is not one.
        """
        no, result = judged.no, judged.result
        if no is _STALE:
            return ()
        until = result.locked_until if isinstance(result, Refused) else None
        if no is _LOCKED:
            if (count := self._while_locked.add(until)) is None:
                return ()
            return [_entry("DENIED", no.code, method=method, client=client, attempts=str(count))]
        outcome = "GRANTED" if no is None else "DENIED" if until is None else "LOCKED"
        entries = [
            _entry(outcome, no.code if no else None, method=method, client=client, **judged.facts)
        ]
        if judged.replaced is not None:
            entries.append(_ended(judged.replaced, "REPLACED", client))
        return entries

    def _say(self, method: str, judged: _Judged, client: str) -> None:
        """The same for the log. One made while locked has had its line."""
        no, result = judged.no, judged.result
        if no is None:
            log.info("dashboard login granted by %s from %s", method, client)
        elif no is _STALE:
            if (unsaid := self._stale_lines.spend()) is not None:
                log.warning(
                    "a passkey's answer from %s to no challenge that is live; refused and not "
                    "counted (%d more not logged)",
                    client,
                    unsaid,
                )
        elif no is not _LOCKED:
            # The detail can quote what a stranger sent.
            log.warning(
                "dashboard login denied by %s from %s: %s%s%s",
                method,
                client,
                no.code,
                f" ({one_safe_line(redact(no.detail))})" if no.detail else "",
                f"; LOCKED for {LOCK_FOR}"
                if isinstance(result, Refused) and result.locked_until
                else "",
            )

    # -- being signed in ----------------------------------------------------

    async def session(self, token: str | None) -> Session | None:
        """The session a cookie names, if it is one and has not ended."""
        if token is None or _TOKEN.fullmatch(token) is None:
            return None
        mac = self._keyring.session_mac(token)

        async def read(db: AsyncSession) -> DashboardSession | None:
            return await db.get(DashboardSession, mac)

        row = await self._visit(read)
        return None if row is None else self._as_session(row, self._clock())

    def _as_session(self, row: DashboardSession, now: dt.datetime) -> Session | None:
        """The session this row is, or ``None``: it has ended, or not begun, or this
        service did not write it so."""
        seal = self._keyring.session_seal(
            token_mac=row.token_mac,
            method=row.method,
            created_at=row.created_at,
            expires_at=row.expires_at,
        )
        if not hmac.compare_digest(seal, row.seal):
            if (unsaid := self._odd_lines.spend()) is not None:
                log.critical(
                    "a session's row was not written by %s as it stands: something else with "
                    "the services' database login wrote it (%d more not logged)",
                    SERVICE,
                    unsaid,
                )
            return None
        if not row.created_at <= now < row.expires_at:
            return None
        return Session(row.method, row.created_at, row.expires_at)

    async def sign_out(self, token: str, *, client: str) -> None:
        mac = self._keyring.session_mac(token)

        async def end(db: AsyncSession) -> Session | None:
            gone = delete(DashboardSession).where(DashboardSession.token_mac == mac)
            row = await db.scalar(gone.returning(DashboardSession))
            return None if row is None else self._as_session(row, self._clock())

        def record(session: Session | None) -> Sequence[AuditEntry]:
            return () if session is None else [_ended(session, "SIGNED_OUT", client)]

        await self._visit(end, record)

    async def end_all_sessions(self) -> int:

        async def end(db: AsyncSession) -> int:
            gone = delete(DashboardSession).returning(DashboardSession.token_mac)
            return len((await db.scalars(gone)).all())

        return await self._visit(
            end, lambda ended: [_entry("ENDED", "ALL_SESSIONS", sessions=str(ended))]
        )

    # -- passkeys -----------------------------------------------------------

    def _genuine(self, row: DashboardPasskey) -> bool:
        seal = self._keyring.passkey_seal(
            credential_id=row.credential_id, public_key=row.public_key, label=row.label
        )
        return hmac.compare_digest(seal, row.seal)

    async def passkeys(self) -> list[PasskeyFacts]:

        async def read(db: AsyncSession) -> Sequence[DashboardPasskey]:
            query = select(DashboardPasskey).order_by(DashboardPasskey.created_at)
            return (await db.scalars(query)).all()

        return [
            PasskeyFacts(
                fingerprint=fingerprint(r.credential_id),
                label=r.label,
                created_at=r.created_at,
                last_used_at=r.last_used_at,
                genuine=self._genuine(r),
            )
            for r in await self._visit(read)
        ]

    async def revoke_passkey(self, wanted: str) -> Revoked:
        """Remove a passkey and end every session: the phone may be signed in.

        Or be signing in at this moment. Every login needs the guard's row, which
        this holds until it is over: one that came first has its session ended
        here, and one that comes after finds no passkey. The passkey goes first
        all the same, so that the order is right by itself.

        Asked again, because nobody could say whether it was done, it looks for the
        id in the audit chain: a passkey that was here and is not is gone, and one
        that never was is a typing error.
        """

        async def remove(
            db: AsyncSession, _guard: DashboardLoginGuard, _now: dt.datetime
        ) -> Revoked:
            held = (await db.scalars(select(DashboardPasskey.credential_id))).all()
            matching = [one for one in held if fingerprint(one) == wanted]
            if not matching:
                known = select(DecisionLog.seq).where(DecisionLog.correlation_id == _about(wanted))
                if await db.scalar(known.limit(1)) is None:
                    return Revoked.UNKNOWN
            await db.execute(
                delete(DashboardPasskey).where(DashboardPasskey.credential_id.in_(matching))
            )
            await db.execute(delete(DashboardSession))
            return Revoked.REMOVED if matching else Revoked.GONE

        def record(found: Revoked) -> Sequence[AuditEntry]:
            if found is Revoked.UNKNOWN:
                return ()
            reason = "PASSKEY_REVOKED" if found is Revoked.REMOVED else "PASSKEY_GONE"
            return [_of_passkey("ENDED", reason, wanted)]

        return await self._visit(self._guarded(remove), record, in_turn=True)

    async def mint_enrolment_code(self) -> SecretString:
        """A new code, replacing any other. For ``manage.py``, on the host."""
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))

        async def replace(db: AsyncSession) -> None:
            now = self._clock()
            ends = now + ENROLMENT_LIFETIME
            await db.execute(delete(DashboardEnrolment))
            db.add(
                DashboardEnrolment(
                    id=1,
                    code_mac=self._keyring.enrolment_mac(code, created_at=now, expires_at=ends),
                    created_at=now,
                    expires_at=ends,
                    attempts=0,
                )
            )

        await self._visit(replace, lambda _none: [_entry("MINTED", None)])
        return SecretString(f"{code[:5]}-{code[5:]}", name="enrolment code")

    async def _wrong_code(self, db: AsyncSession, code: str) -> _No | None:
        """Why ``code`` is not the outstanding one, or ``None``. A guess is counted."""
        row = await db.scalar(
            select(DashboardEnrolment).where(DashboardEnrolment.id == 1).with_for_update()
        )
        if row is None:
            return _NO_CODE
        if not row.created_at <= self._clock() < row.expires_at:
            await db.delete(row)
            return _NO_CODE
        given = self._keyring.enrolment_mac(
            code.replace("-", "").replace(" ", "").upper(),
            created_at=row.created_at,
            expires_at=row.expires_at,
        )
        if hmac.compare_digest(given, row.code_mac):
            return None
        if row.attempts + 1 >= MAX_ENROLMENT_ATTEMPTS:
            await db.delete(row)
            return _No(
                "ENROLMENT_CODE_USED_UP",
                f"{MAX_ENROLMENT_ATTEMPTS} wrong answers; the right one no longer works either",
                MAX_ENROLMENT_ATTEMPTS,
            )
        row.attempts += 1
        said = f"{row.attempts} of {MAX_ENROLMENT_ATTEMPTS}"
        return _No("WRONG_ENROLMENT_CODE", said, row.attempts)

    def _refused_code(self, no: _No, client: str) -> Sequence[AuditEntry]:
        """Someone who is signed in tried to add a passkey without the right code."""
        count: int | None = no.attempts
        if no is _NO_CODE:  # nothing ends these, so they are counted
            count = self._without_code.add(self._clock().date())
        if count is None:
            return ()
        log.warning("enrolment code refused from %s: %s (%s)", client, no.code, no.detail)
        return [_entry("DENIED", no.code, client=client, attempts=str(count))]

    async def enrolment_options(
        self, *, code: str, label: str, browser: str, client: str
    ) -> dict[str, Any]:
        """What the browser needs to make a passkey - once the code is right.

        The code is checked here so that a wrong one stops before the phone has
        stored a passkey that will never work, and spent in :meth:`enrol`.
        """
        if _LABEL.fullmatch(label) is None:
            raise EnrolmentRefusedError(
                "Name the device with letters, digits, spaces, dots, hyphens or underscores."
            )

        async def read(db: AsyncSession) -> tuple[_No | None, Sequence[bytes]]:
            no = await self._wrong_code(db, code)
            return no, (await db.scalars(select(DashboardPasskey.credential_id))).all()

        def record(found: tuple[_No | None, Sequence[bytes]]) -> Sequence[AuditEntry]:
            return () if found[0] is None else self._refused_code(found[0], client)

        no, existing = await self._visit(read, record)
        if no is not None:
            raise EnrolmentRefusedError(_BAD_CODE)
        if len(existing) >= MAX_PASSKEYS:
            raise EnrolmentRefusedError(_TOO_MANY)
        challenge = self._challenges.issue(Purpose.ENROL, browser)
        return self._rp.enrolment_options(challenge, existing)

    async def enrol(
        self, credential: Mapping[str, Any], *, code: str, label: str, browser: str, client: str
    ) -> str:
        """Register the passkey and spend the code, or raise. Returns its fingerprint."""

        async def register(db: AsyncSession) -> str | _NotEnrolled:
            """The new passkey's name, or why there is none: a refusal is
            returned, not raised, so that the guess it was is counted."""
            if _LABEL.fullmatch(label) is None:
                return _NotEnrolled(_BAD_CODE)
            if (no := await self._wrong_code(db, code)) is not None:
                return _NotEnrolled(_BAD_CODE, no)
            challenge = self._challenges.take(Purpose.ENROL, browser, credential)
            if challenge is None:
                return _NotEnrolled("The request timed out. Try again with the same code.")
            held = await db.scalar(select(func.count()).select_from(DashboardPasskey)) or 0
            if held >= MAX_PASSKEYS:
                return _NotEnrolled(_TOO_MANY)
            try:
                new = self._rp.verify_enrolment(credential, challenge=challenge)
            except PasskeyRefusedError as exc:
                log.warning("passkey not registered: %s", one_safe_line(redact(str(exc))))
                return _NotEnrolled("The browser's answer did not verify. Nothing was registered.")
            if await db.get(DashboardPasskey, new.credential_id) is not None:
                return _NotEnrolled("That passkey is registered already.")
            db.add(
                DashboardPasskey(
                    credential_id=new.credential_id,
                    public_key=new.public_key,
                    sign_count=new.sign_count,
                    label=label,
                    seal=self._keyring.passkey_seal(
                        credential_id=new.credential_id, public_key=new.public_key, label=label
                    ),
                    created_at=self._clock(),
                )
            )
            await db.execute(delete(DashboardEnrolment))
            return fingerprint(new.credential_id)

        def record(name: str | _NotEnrolled) -> Sequence[AuditEntry]:
            if isinstance(name, _NotEnrolled):
                return () if name.code is None else self._refused_code(name.code, client)
            return [_of_passkey("ENROLLED", None, name, label=label, client=client)]

        name = await self._visit(register, record)
        if isinstance(name, _NotEnrolled):
            raise EnrolmentRefusedError(name.said)
        log.warning("dashboard passkey %s (%s) registered from %s", name, label, client)
        return name
