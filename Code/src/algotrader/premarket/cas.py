"""NSE's closing-auction scope: ``is_cas_stock`` per symbol per day (E04-S05).

Since 3 Aug 2026 the closing price of a stock "on which derivative contracts
are available" is set by a closing auction (NSE/CMTR/73362, 18 Mar 2026, 1.1),
and until 4 Dec 2026 continuous trading in those stocks alone ended at 15:15
(``common.calendar.CAS_SCHEDULE``). Zerodha squares off intraday positions in
them earlier than in other stocks - 15:12 against 15:25 (its support FAQ, read
20 Nov and 1 Dec 2026) - so a position's own deadline depends on its stock's
class (``MarketCalendar.deadline_for``), pinned when it opens (E15-S06). This
module says which class each stock is in.

## The design record

**The decision.** ``is_cas_stock`` for trade date T is the flag NSE itself
publishes: the ``ElgbltyClsgAuctnSsn`` column ("Eligibility for Closing Auction
Session", 0 or 1) of NSE's capital-market security master,
``NSE_CM_security_<DDMMYYYY>.csv.gz`` under ``nsearchives.nseindia.com/content/cm/``
- "CM - MII - Security File" in NSE's daily-reports index. NSE added the column
for this (NSE/CMTR/73845, 22 Apr 2026, in force 3 Aug 2026: field 24, until then
RETDEBT-market eligibility), and its FAQ on the closing auction (annexure to
NSE/CMTR/74466, 29 May 2026) names it as the identifier of CAS securities (Q5,
Q27). Scope follows derivatives: a stock stays in it while it is in the equity
derivatives segment of ANY exchange (Q8), and becomes eligible on all at once
(Q6). The column says so per security; nothing here derives it.

**Which file governs T: the last master NSE wrote before T opened.** A master
is named for the session whose end of day produced it (6 Nov 2026 at 19:17 IST,
30 Nov at 20:12) and is what members load for the next session (NSE/CMTR/75097:
live trading on 13 Jul 2026 used the "master files which were generated ... post
completion of end of trading day activities on July 10, 2026"). NSE writes one
after sessions the calendar does not trade - 8 Nov 2026, Muhurat, at 19:29 - so
T is read E04-S02's way: each closed day since the calendar's previous session,
newest first, then that session's own. Every closed day from 1 Jul to 30 Nov 2026
was probed (1 Dec 2026): two had a master - 8 Nov, and Saturday 1 Aug, the day of
NSE's go-live mock, byte-identical to 31 Jul's (NSE rewrote both at 00:00 IST on
3 Aug, with the new column). The July mock Saturdays have none. By 11:30 IST the
same day NSE served a 404 for 1 Aug's: its archive is not fixed history - this
module's is, so a re-run reads what the first run accepted.

**Every instrument the master lists gets its own answer; none is inferred.**
The master has one row per security and series - ``DelFlg`` N for the live ones
- and each row states 0 or 1. Every active instrument whose Kite name
(``kite_tradingsymbol``) has a live row is written ``True`` or ``False`` from
that row. One the master does not list (an index, a name it no longer uses) is
not written: NULL, which ``deadline_for`` takes as CAS - the EARLIER deadline -
and execution refuses at entry. So, unlike the ban list, a row the file lacks
never reads as the clean answer, and a cut-off file cannot write ``False``.

**What is checked. Any failure refuses the whole file.**

* The gzip stream is whole: its trailer (CRC-32 and length) is reached and
  matches, nothing follows it, and it inflates to at most ``MAX_TEXT_BYTES``.
* The header's names are distinct and non-empty, and the four read are found BY
  NAME. Field 24 changed meaning on 3 Aug 2026; a master from before has no
  ``ElgbltyClsgAuctnSsn`` and is refused, never read by position.
* Every row is exactly as wide as the header; every flag is 0 or 1 and every
  ``DelFlg`` N or Y; every live row has a valid symbol and a two-character
  series, and no two live rows share a Kite name.
* At least ``MIN_ELIGIBLE`` live securities are flagged: 208 on 3 Aug 2026,
  218 on 30 Nov. A zeroed column would otherwise give every stock the later
  deadline.
* ``Last-Modified`` falls after the session it is named for ended (its closing
  auction, dated) and before T opens.
* At least ``MIN_RESOLVED_SHARE`` of the flagged securities are in the
  instrument master - or the master read is not the one the system trades from.

**The alternatives rejected.**

* *Derive scope from the F&O contracts* - Kite's NFO list, ``fo_mktlots``, NSE's
  F&O contract file. The rule spans BSE's derivatives too (Q8), and a derived
  set must also get each change's day right - and it would not have: NSE kept
  DALBHARAT, BAJAJHLDNG, IEX and IREDA in the auction for two sessions after
  their last NSE contract expired, until BSE's monthly expiry (the last Thursday:
  27 Aug, 29 Oct, 26 Nov 2026). A set derived from NSE's contracts gives each the
  later deadline on two days NSE still auctions it. NSE's F&O contract file is
  the SIT's independent check instead, with BSE's expiry allowed for.
* *The calendar's previous session* - misses the Muhurat master (QA-E04-07).
* *``False`` for an instrument the master does not list* - an unlisted CAS stock
  would get the later deadline.
* *Columns by position* - field 24 was RETDEBT eligibility until 3 Aug 2026.

**The failure it prevents.** A CAS stock given the non-CAS deadline: the system
plans its exit for 15:15 and Zerodha force-closes it at 15:12, at whatever price
is there, every day, silently. And every symbol refused at entry for want of the
flag - the last one nothing wrote.

**What would make this wrong.** NSE extending the auction beyond stocks with
derivatives (the flag follows; the SIT's oracle would then disagree), renaming
the column (refused), publishing a mock-session master that differs from the
session before it (it would govern the next day), or Zerodha moving its CAS
square-off before 15:10 (``SQUAREOFF_CAS_STOCKS``). NSE moved the auction on
7 Dec 2026 and left its scope alone; Zerodha's CAS square-off after that date was
unpublished on 1 Dec 2026 - re-read it.

## What is deliberately not here

* **Trade dates before 3 Aug 2026.** There was no auction and the master has no
  column for one: refused.
* **The deadline.** ``MarketCalendar.deadline_for`` and the dated schedule
  (E04-S08); stored with the position at open (E15-S06).
* **Telling a person.** A change of scope is logged as a warning and returned in
  the result; delivering it is the notifier's (E19).
* **Scheduling** - the 05:30 data sync runs it (``premarket/data_sync.py``,
  E11-S02); what starts the pipeline each morning is E23-S09.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import email.utils
import http.client
import logging
import re
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Protocol

from algotrader.common.calendar import (
    CAS_SCHEDULE,
    IST,
    MARKET_CLOSE,
    MARKET_OPEN,
    MarketCalendar,
    cas_session_on,
)
from algotrader.common.models.trading import _validate_symbol
from algotrader.common.text import MalformedCsvError, csv_rows, one_safe_line
from algotrader.premarket.surveillance import Fetched, RosterArchive, SyncOutcome
from algotrader.premarket.universe import kite_tradingsymbol

log = logging.getLogger(__name__)

__all__ = [
    "CAS_FLAG",
    "FIRST_CAS_DAY",
    "MIN_ELIGIBLE",
    "SOURCE",
    "CasReport",
    "CasResult",
    "CasStore",
    "CasSync",
    "MasterArchive",
    "MasterError",
    "MasterMissingError",
    "RepositoryCasStore",
    "Resolved",
    "SecurityMaster",
    "check_written",
    "fetch_master",
    "parse_master",
    "resolve_master",
]

#: One master per session, named for the session whose end of day wrote it.
SOURCE: Final = "https://nsearchives.nseindia.com/content/cm/NSE_CM_security_{date}.csv.gz"
_ORIGIN: Final = "https://nsearchives.nseindia.com/"

#: The columns read, by name (NSE/CMTR/73845, Annexure A).
SYMBOL: Final = "TckrSymb"
SERIES: Final = "SctySrs"
CAS_FLAG: Final = "ElgbltyClsgAuctnSsn"
DELETED: Final = "DelFlg"
REQUIRED: Final = (SYMBOL, SERIES, CAS_FLAG, DELETED)

#: NSE's closing auction began here; there is nothing to classify before it.
FIRST_CAS_DAY: Final = CAS_SCHEDULE[0].effective

#: 208 live securities flagged on 3 Aug 2026, 218 on 30 Nov - the stocks with
#: derivatives. A file flagging fewer has lost the column, not the stocks.
MIN_ELIGIBLE: Final = 150
#: Of the securities flagged, the share the instrument master must know: 218 of
#: 218 on 30 Nov 2026. Fewer means the instrument master is not the one the
#: system trades from (stale, or another exchange's). Exact, so "at least 90%"
#: never turns on how a float rounds.
MIN_RESOLVED_SHARE: Final = Fraction(9, 10)
#: 1.29 MB compressed and 11.6 MB of text on 30 Nov 2026 (38,621 rows; 26,814 on
#: 3 Aug), which ``csv_rows`` holds as ~121 MB of strings. The bounds are for a
#: response that is not a master, or one built to inflate: a 96 MB text would
#: have cost a pre-market host about a gigabyte. 32 MB is nearly three times
#: today's file.
MAX_FILE_BYTES: Final = 8 * 1024 * 1024
MAX_TEXT_BYTES: Final = 32 * 1024 * 1024
#: Changes named in one log line; the result carries them all.
MAX_NAMED: Final = 20
#: NSE's archive is a public courtesy: at most one request a second.
FETCH_INTERVAL_SECONDS: Final = 1.0

_SERIES_CODE: Final = re.compile(r"[A-Z0-9]{2}")


class MasterError(ValueError):
    """A security master this system will not use; the message says why."""


class MasterMissingError(MasterError):
    """NSE has no security master for that session (HTTP 404) - yet, or at all."""


def _refuse(why: str) -> MasterError:
    """One line, escaped and bounded: the detail reaches the log and stdout,
    and parts of it come from the file (QA-SEC-30's rule)."""
    return MasterError(one_safe_line(f"security master refused: {why}"))


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SecurityMaster:
    """The CAS flag of every live security in one master, by Kite name."""

    session: dt.date
    flags: Mapping[str, bool]

    @property
    def eligible(self) -> tuple[str, ...]:
        """The Kite names NSE flags for the closing auction, sorted."""
        return tuple(sorted(name for name, flag in self.flags.items() if flag))


def _gunzip(raw: bytes, session: dt.date) -> bytes:
    """The whole stream inflated, or a refusal: a gzip trailer carries the
    CRC-32 and length of what it wraps, so a cut-off download cannot pass."""
    inflater = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)  # gzip framing only
    try:
        text = inflater.decompress(raw, MAX_TEXT_BYTES + 1)
    except zlib.error as exc:
        raise _refuse(f"the {session} master is not an intact gzip file ({exc})") from None
    if len(text) > MAX_TEXT_BYTES or inflater.unconsumed_tail:
        raise _refuse(f"the {session} master inflates to more than {MAX_TEXT_BYTES} bytes")
    if not inflater.eof:
        raise _refuse(f"the {session} master ends before its gzip trailer: a cut-off download")
    if inflater.unused_data:
        raise _refuse(f"the {session} master carries data after its gzip stream")
    return text


def parse_master(raw: bytes, *, session: dt.date) -> SecurityMaster:
    """The master NSE wrote after ``session``, checked whole, or
    :class:`MasterError` for the whole file."""
    if len(raw) > MAX_FILE_BYTES:
        raise _refuse(f"the {session} master exceeds {MAX_FILE_BYTES} bytes")
    try:
        text = _gunzip(raw, session).decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _refuse(f"the {session} master is not UTF-8 text") from None
    try:
        table = csv_rows(text)
    except MalformedCsvError as exc:
        raise _refuse(f"the {session} master is {exc}") from None
    while table and not table[-1]:
        table.pop()
    if not table:
        raise _refuse(f"the {session} master is empty")
    header = table[0]
    if any(not name for name in header) or len(set(header)) != len(header):
        raise _refuse(f"the {session} master's header has a blank or repeated column name")
    missing = [name for name in REQUIRED if name not in header]
    if missing:
        before = (
            f" - a master from before NSE's closing auction ({FIRST_CAS_DAY}), whose "
            f"field 24 was RETDEBT eligibility"
            if CAS_FLAG in missing
            else ""
        )
        raise _refuse(f"the {session} master has no {', '.join(missing)} column{before}")
    at = {name: index for index, name in enumerate(header)}
    symbol_at, series_at, flag_at, deleted_at = (at[name] for name in REQUIRED)
    width = len(header)
    flags: dict[str, bool] = {}
    for line, row in enumerate(table[1:], start=2):
        if len(row) != width:
            raise _refuse(f"line {line} has {len(row)} fields, not the header's {width}")
        flag, deleted = row[flag_at], row[deleted_at]
        if flag not in ("0", "1"):
            raise _refuse(f"line {line}: {CAS_FLAG} is {flag[:8]!r}, not 0 or 1")
        if deleted not in ("N", "Y"):
            raise _refuse(f"line {line}: {DELETED} is {deleted[:8]!r}, not N or Y")
        if deleted == "Y":
            continue  # a security NSE no longer lists; its flag says nothing
        symbol, series = row[symbol_at], row[series_at]
        try:
            _validate_symbol(symbol)
        except ValueError:
            raise _refuse(f"line {line}: {symbol[:24]!r} is not a symbol") from None
        if _SERIES_CODE.fullmatch(series) is None:
            raise _refuse(f"line {line}: {series[:8]!r} is not a series")
        name = kite_tradingsymbol(symbol, series)
        if name in flags:
            raise _refuse(f"line {line}: a second live row for {name}")
        flags[name] = flag == "1"
    eligible = sum(flags.values())
    if eligible < MIN_ELIGIBLE:
        raise _refuse(
            f"the {session} master flags {eligible} live securities for the closing "
            f"auction, fewer than {MIN_ELIGIBLE}: a lost column reads as every stock "
            f"outside it"
        )
    return SecurityMaster(session=session, flags=MappingProxyType(flags))


@dataclass(frozen=True)
class Resolved:
    """What to write: each instrument the master lists, and its flag."""

    flags: Mapping[str, bool]
    #: Securities NSE flags whose Kite name the instrument master lacks.
    unresolved: tuple[str, ...]


def resolve_master(master: SecurityMaster, *, instruments: frozenset[str]) -> Resolved:
    """Each active instrument the master lists, with its flag - or
    :class:`MasterError` when the instrument master cannot be the right one."""
    if not instruments:
        raise _refuse("the instrument master is empty, so there is nothing to classify")
    eligible = master.eligible
    unresolved = tuple(name for name in eligible if name not in instruments)
    known = len(eligible) - len(unresolved)
    if known < MIN_RESOLVED_SHARE * len(eligible):
        raise _refuse(
            f"the instrument master has only {known} of the {len(eligible)} securities "
            f"the {master.session} master flags ({', '.join(unresolved[:8])} ...): it is "
            f"stale, or not the master this system trades from"
        )
    flags = {name: flag for name, flag in master.flags.items() if name in instruments}
    return Resolved(flags=MappingProxyType(flags), unresolved=unresolved)


# ---------------------------------------------------------------------------
# Fetching and archiving
# ---------------------------------------------------------------------------

Opener = Callable[[urllib.request.Request, float], Any]


def _open(request: urllib.request.Request, timeout: float) -> Any:
    """``urlopen`` for NSE's archive origin and nothing else (bandit B310)."""
    if not request.full_url.startswith(_ORIGIN):
        raise _refuse(f"refusing to open {request.full_url[:48]!r}: not {_ORIGIN}")
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310  # nosec B310 - origin checked above


def _http_date(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else None


def fetch_master(session: dt.date, *, opener: Opener = _open, timeout: float = 60.0) -> Fetched:
    """The master NSE wrote after ``session``. A 404 is :class:`MasterMissingError`."""
    url = SOURCE.format(date=session.strftime("%d%m%Y"))
    request = urllib.request.Request(  # noqa: S310 - fixed https URL
        url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept": "*/*"}
    )
    try:
        with opener(request, timeout) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                raise _refuse(f"NSE answered HTTP {status} for the {session} master")
            body: bytes = response.read(MAX_FILE_BYTES + 1)
            if len(body) > MAX_FILE_BYTES:
                raise _refuse(f"the response for {session} exceeds {MAX_FILE_BYTES} bytes")
            modified = _http_date(response.headers.get("Last-Modified"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise MasterMissingError(
                f"NSE has no security master for {session} (HTTP 404)"
            ) from None
        raise _refuse(f"NSE answered HTTP {exc.code} for the {session} master") from None
    except (OSError, http.client.HTTPException) as exc:
        # URLError is an OSError, raised by the open; a failure while READING the
        # body is a bare OSError or HTTPException that urllib does not wrap
        # (QA-E04-12).
        raise _refuse(f"the {session} master could not be fetched ({type(exc).__name__})") from exc
    return Fetched(body=body, last_modified=modified)


def _session_end(day: dt.date) -> dt.datetime:
    """The last moment anything executes on ``day``: the close, or that day's
    closing-auction end if later (15:35 from 3 Aug 2026, 15:40 from 7 Dec)."""
    cas = cas_session_on(day)
    end = MARKET_CLOSE if cas is None else max(MARKET_CLOSE, cas.auction_end)
    return dt.datetime.combine(day, end, tzinfo=IST)


def check_written(last_modified: dt.datetime | None, *, session: dt.date, governs: dt.date) -> None:
    """The master named for ``session`` must have been written after that
    session ended - its end of day is what writes it - and before ``governs``
    opened."""
    if last_modified is None:
        raise _refuse(f"NSE gave no Last-Modified for the {session} master, so its age is unknown")
    ended = _session_end(session)
    opens = dt.datetime.combine(governs, MARKET_OPEN, tzinfo=IST)
    if not ended < last_modified < opens:
        written = last_modified.astimezone(IST).strftime("%Y-%m-%d %H:%M IST")
        raise _refuse(
            f"the {session} master was written {written}, outside {ended:%Y-%m-%d %H:%M} - "
            f"{opens:%Y-%m-%d %H:%M} IST: it is not the end-of-day file for {governs}"
        )


class MasterArchive(RosterArchive):
    """The raw masters under ``root/YYYY/`` as NSE served them - written,
    atomically, only once one has been accepted - and the closed days NSE had
    none for (``.absent``), so an offline re-run can tell the two apart."""

    def path(self, day: dt.date) -> Path:
        return self._root / f"{day.year:04d}" / f"NSE_CM_security_{day:%d%m%Y}.csv.gz"

    def absent_path(self, day: dt.date) -> Path:
        return self._root / f"{day.year:04d}" / f"NSE_CM_security_{day:%d%m%Y}.absent"


# ---------------------------------------------------------------------------
# One trade date, or a range of them
# ---------------------------------------------------------------------------


class CasStore(Protocol):
    """Where the day's flags go (``RepositoryCasStore`` over the real tables)."""

    async def active_symbols(self) -> frozenset[str]: ...

    async def classification(self, trade_date: dt.date) -> Mapping[str, bool]: ...

    async def write(self, trade_date: dt.date, flags: Mapping[str, bool]) -> int: ...


@dataclass(frozen=True)
class CasResult:
    trade_date: dt.date
    outcome: SyncOutcome
    detail: str = ""
    #: The session whose master governs ``trade_date`` - the day in its name.
    master_session: dt.date | None = None
    #: ``archive`` or ``network``.
    source: str = ""
    written: int = 0
    #: Instruments written ``True`` and ``False``.
    cas: int = 0
    non_cas: int = 0
    #: Securities NSE flags whose Kite name the instrument master lacks.
    unresolved: tuple[str, ...] = ()
    #: CAS on ``trade_date`` and not on the previous trade date, and the reverse;
    #: empty when that day has no classification to compare with.
    entered: tuple[str, ...] = ()
    left: tuple[str, ...] = ()


@dataclass
class CasReport:
    results: list[CasResult] = field(default_factory=list)

    def of(self, outcome: SyncOutcome) -> list[CasResult]:
        return [r for r in self.results if r.outcome is outcome]

    @property
    def ok(self) -> bool:
        """Every session's flags written: nothing missing, nothing refused."""
        return not self.of(SyncOutcome.MISSING) and not self.of(SyncOutcome.REFUSED)


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@dataclass(frozen=True)
class _Found:
    """The master that governs a trade date, and where it came from."""

    session: dt.date
    raw: bytes
    source: str


def _named(names: tuple[str, ...]) -> str:
    shown = ", ".join(names[:MAX_NAMED])
    return shown if len(names) <= MAX_NAMED else f"{shown} and {len(names) - MAX_NAMED} more"


class CasSync:
    """Fetches (politely), checks, parses, archives and writes the CAS flags."""

    def __init__(
        self,
        *,
        calendar: MarketCalendar,
        archive: MasterArchive,
        store: CasStore,
        fetch: Callable[[dt.date], Fetched] = fetch_master,
        offline: bool = False,
        min_interval: float = FETCH_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        now: Callable[[], dt.datetime] = _utc_now,
    ) -> None:
        if min_interval < FETCH_INTERVAL_SECONDS:
            raise ValueError(
                f"min_interval {min_interval} is below {FETCH_INTERVAL_SECONDS}s: NSE's archive "
                f"is a public courtesy, and an impolite client is how a host gets refused"
            )
        self._calendar = calendar
        self._archive = archive
        self._store = store
        self._fetch = fetch
        #: Archive only: a re-run must not touch the network.
        self._offline = offline
        self._interval = min_interval
        self._clock = clock
        self._sleep = sleep
        #: The wall clock: whether a closed day is over yet.
        self._now = now
        self._last_fetch: float | None = None

    async def _polite_fetch(self, session: dt.date) -> Fetched:
        if self._last_fetch is not None:
            wait = self._interval - (self._clock() - self._last_fetch)
            if wait > 0:
                await self._sleep(wait)
        try:
            return await asyncio.to_thread(self._fetch, session)
        finally:
            self._last_fetch = self._clock()

    async def sync_day(
        self, trade_date: dt.date, *, instruments: frozenset[str] | None = None
    ) -> CasResult:
        """Trade date T's flags, from the last master NSE wrote before T opened.
        Never raises for a bad master - the result says what happened, and a
        result that is not STORED wrote nothing. Raises ``HolidayDataError``
        when the session before T is in a year the calendar does not cover."""
        if not self._calendar.is_trading_day(trade_date):
            return CasResult(trade_date, SyncOutcome.NOT_A_TRADING_DAY)
        if trade_date < FIRST_CAS_DAY:
            return CasResult(
                trade_date,
                SyncOutcome.REFUSED,
                f"NSE's closing auction began on {FIRST_CAS_DAY}: before it no stock was in "
                f"its scope, and the master has no column for one",
            )
        found = await self._find(trade_date)
        if isinstance(found, CasResult):
            return found
        session, raw, source = found.session, found.raw, found.source
        if not self._calendar.is_trading_day(session):
            log.warning(
                "NSE wrote a security master for %s, a day the calendar has no session on; "
                "it governs %s",
                session,
                trade_date,
            )
        try:
            master = parse_master(raw, session=session)
            names = instruments if instruments is not None else await self._store.active_symbols()
            resolved = resolve_master(master, instruments=names)
        except MasterError as exc:
            return CasResult(trade_date, SyncOutcome.REFUSED, str(exc), session, source)
        if source == "network":
            self._archive.write(session, raw)
        previous = await self._store.classification(self._calendar.previous_trading_day(trade_date))
        written = await self._store.write(trade_date, resolved.flags)
        entered, left = _changes(previous, resolved.flags)
        if resolved.unresolved:
            log.warning(
                "CAS %s: %d security(ies) the %s master flags have no instrument and stay "
                "unknown: %s",
                trade_date,
                len(resolved.unresolved),
                session,
                _named(resolved.unresolved),
            )
        if entered or left:
            log.warning(
                "CAS scope changes on %s (master of %s): %d enter (%s); %d leave (%s)",
                trade_date,
                session,
                len(entered),
                _named(entered) or "-",
                len(left),
                _named(left) or "-",
            )
        cas = sum(resolved.flags.values())
        return CasResult(
            trade_date,
            SyncOutcome.STORED,
            master_session=session,
            source=source,
            written=written,
            cas=cas,
            non_cas=len(resolved.flags) - cas,
            unresolved=resolved.unresolved,
            entered=entered,
            left=left,
        )

    async def _find(self, trade_date: dt.date) -> _Found | CasResult:
        """The master that governs ``trade_date``: the latest NSE wrote before
        it opened - E04-S02's rule for the roster, and for the same reason: NSE
        writes one after sessions the calendar does not trade (8 Nov 2026,
        Muhurat), so every closed day since the previous trading day is asked
        for, latest first, before that day's own. A result instead of a master
        says why there is none to use - and nothing is written for the day."""
        regular = self._calendar.previous_trading_day(trade_date)
        between = (trade_date - regular).days - 1
        closed = [regular + dt.timedelta(days=n) for n in range(between, 0, -1)]
        for day in (*closed, regular):
            is_closed = day != regular
            raw = self._archive.read(day)
            if raw is not None:
                return _Found(day, raw, "archive")
            if is_closed and self._archive.is_absent(day):
                continue
            if self._offline:
                return CasResult(
                    trade_date,
                    SyncOutcome.MISSING,
                    (
                        f"the archive does not record whether NSE wrote a master for {day} "
                        f"(offline run)"
                        if is_closed
                        else f"the {day} master is not in the archive (offline run)"
                    ),
                    master_session=day,
                )
            try:
                fetched = await self._polite_fetch(day)
                check_written(fetched.last_modified, session=day, governs=trade_date)
            except MasterMissingError as exc:
                if not is_closed:
                    return CasResult(trade_date, SyncOutcome.MISSING, str(exc), day, "network")
                ended = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0, 0), tzinfo=IST)
                asked = self._now()
                if asked < ended:
                    # NSE writes a session's master that evening: until the day is
                    # over, a 404 cannot say there was no session.
                    return CasResult(
                        trade_date,
                        SyncOutcome.MISSING,
                        f"NSE has no master for {day} yet and that day is not over, so whether "
                        f"it held a session - whose master would govern {trade_date} - is "
                        f"unknown",
                        day,
                        "network",
                    )
                self._archive.mark_absent(day, at=asked)
                continue
            except MasterError as exc:
                return CasResult(trade_date, SyncOutcome.REFUSED, str(exc), day, "network")
            return _Found(day, fetched.body, "network")
        # The loop's last day is the previous trading day, and it always returns.
        raise AssertionError("unreachable")  # pragma: no cover

    async def backfill(
        self,
        start: dt.date,
        end: dt.date,
        *,
        progress: Callable[[CasResult], object] | None = None,
    ) -> CasReport:
        """Every trading day in ``[start, end]``. Resumable: an archived master
        is read from disk, and a written day is rewritten to the same values.

        Raises before any request if the range is inverted or reaches a year
        the calendar does not cover.
        """
        days = self._calendar.trading_days_between(start, end)
        instruments = await self._store.active_symbols()
        report = CasReport()
        for day in days:
            result = await self.sync_day(day, instruments=instruments)
            report.results.append(result)
            if result.outcome not in (SyncOutcome.STORED, SyncOutcome.NOT_A_TRADING_DAY):
                log.error(
                    "CAS %s: %s - %s; its flags stay unknown and nothing trades on it",
                    day,
                    result.outcome.value,
                    result.detail,
                )
            if progress is not None:
                progress(result)
        return report


def _changes(
    previous: Mapping[str, bool], today: Mapping[str, bool]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(entered, left) against the previous trade date's classification: CAS
    today and not then, and CAS then and written non-CAS today. Nothing when
    that day was never classified - the first day has no change to report."""
    if not previous:
        return (), ()
    entered = tuple(sorted(n for n, flag in today.items() if flag and previous.get(n) is not True))
    left = tuple(sorted(n for n, flag in previous.items() if flag and today.get(n) is False))
    return entered, left


class RepositoryCasStore:
    """:class:`CasStore` over the real tables: one transaction per day."""

    def __init__(self, factory: Any) -> None:
        self._factory = factory

    async def active_symbols(self) -> frozenset[str]:
        from algotrader.common.db.engine import read_only
        from algotrader.common.db.repositories import InstrumentRepository

        async with read_only(self._factory) as session:
            return await InstrumentRepository(session).active_symbols()

    async def classification(self, trade_date: dt.date) -> Mapping[str, bool]:
        from algotrader.common.db.engine import read_only
        from algotrader.common.db.repositories import DailyStatusRepository, InstrumentRepository

        async with read_only(self._factory) as session:
            daily = DailyStatusRepository(session, InstrumentRepository(session))
            return await daily.cas_classification(trade_date)

    async def write(self, trade_date: dt.date, flags: Mapping[str, bool]) -> int:
        from algotrader.common.db.engine import unit_of_work
        from algotrader.common.db.repositories import DailyStatusRepository, InstrumentRepository

        if not flags:
            return 0
        async with unit_of_work(self._factory) as session:
            instruments = InstrumentRepository(session)
            await instruments.refresh_cache()
            records = [
                {
                    "symbol_id": await instruments.symbol_id(name),
                    "trade_date": trade_date,
                    "is_cas_stock": cas,
                }
                for name, cas in sorted(flags.items())
            ]
            return await DailyStatusRepository(session, instruments).upsert(records)
