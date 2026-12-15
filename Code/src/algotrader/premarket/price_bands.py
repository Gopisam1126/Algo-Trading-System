"""NSE's price bands: ``has_circuit_band`` and ``circuit_band_pct`` per symbol per day (E04-S04).

NSE limits how far most stocks may move in a session - a price band of 2, 5,
10, 20 or 40 per cent around the previous close. A stock with a narrow band
cannot move enough to be worth intraday risk, so the hard filters exclude it
(``universe.hard_filters.min_circuit_band_pct``, E07-S02). Stocks with
derivatives have no fixed band at all ("No Band"), and neither have ETFs since
the autumn of 2026 (banded on 31 Jul, not by 6 Nov: 346 of the 565 "No Band"
rows on 30 Nov): NSE gives them a +/-10% operating range and widens it during
the day. This module says which band each stock has on trade date T, or that
it has none.

## The design record

**The decision.** T's bands come from NSE's "Price Band complete list",
``sec_list_<DDMMYYYY>.csv`` under ``nsearchives.nseindia.com/content/equities/``
(CM daily reports). A list is named for the session whose evening wrote it
(30 Nov 2026 at 18:51 IST) and holds the bands of the NEXT session: every
change NSE announced for 30 Nov in ``eq_band_changes_30112026.csv`` - named for
the day it takes effect, written the evening before - is already in
``sec_list_27112026``. NSE writes one after the sessions the calendar does not
trade (1 Feb 2026, the Budget; 8 Nov, Muhurat) and none for its mock Saturdays
or a closed day, so T reads E04-S02's way: each closed day since the calendar's
previous session, newest first, then that session's own.

**"No Band" is an answer, not an unknown.** ``has_circuit_band`` is true with the
band in ``circuit_band_pct``, or false with ``circuit_band_pct`` NULL (migration
5a7c3e9d2b14). Every active instrument the list names is written; one it does
not name stays NULL - unknown, which every reader refuses.

**What is checked. Any failure refuses the whole list.**

* The header's names are distinct and non-empty, and ``Symbol``, ``Series`` and
  ``Band`` are found BY NAME.
* Every row is the header's width; each symbol valid, each series a
  two-character code, one row per Kite name; each band a percentage above 0
  with at most two decimals, or NSE's exact ``No Band``. A row cut short inside
  its band has lost its last column and is refused, so a cut-off download can
  lose whole rows - unknown instruments - and never alter a band.
* At least ``MIN_ROWS`` rows (3,621 on 30 Nov 2026), ``MIN_NO_BAND`` without a
  band (565; the 218 stocks with derivatives alone) and ``MIN_BANDED`` with one.
* ``Last-Modified`` falls after the session it is named for ended (its closing
  auction, dated) and before T opens.
* At least ``MIN_EQ_RESOLVED_SHARE`` of the list's EQ rows are in the
  instrument master - or that master is not the one the system trades from.

**The alternatives rejected.**

* *Compute the limits from the previous close* (the story's first task). NSE's
  own range - the security master's ``PricRg`` - equals the close +/- the band,
  rounded inward to the tick, for 2,626 of 2,926 banded securities on 30 Nov
  2026, and differs for 300 (NSE's base is not always the close - AARTIPHARM's
  range is centred on 1026.50, its close was 1026.45 - and SME ranges round to
  0.05). A computed limit is wrong for one stock in ten.
* *Write NSE's ``PricRg`` as the day's limits.* For a stock with no fixed band it
  is the opening operating range, which NSE widens: a tick validator holding it
  as a limit would drop real prices after a widening. And nothing reads static
  limits yet. A limit for an order belongs to the live quote (Kite's
  ``lower_circuit_limit`` / ``upper_circuit_limit`` follow the widening) - E14-S14.
* *NULL band for "No Band".* The widest stocks would read as unknown and be
  refused by the filter that should pass them first.
* *The calendar's previous session* - misses the Budget and Muhurat lists.

**The failure it prevents.** A narrow-band stock taken for a wide one - an
intraday position in a stock that cannot move, or that locks at its circuit
with no buyer; and a stock with derivatives read as unknown, so the liquid half
of the universe is filtered out.

**What would make this wrong.** NSE rewording ``No Band`` (refused: not a
band), adding a band outside the format (refused), or writing the list for T
after T opens (refused). Bands NSE changes during a session - it relaxes a band
on a corporate event by circular - would make the morning list stale for the
rest of T.

## What is deliberately not here

* **The filter** - ``min_circuit_band_pct`` is applied by the hard-filter
  pipeline (E07-S02).
* **Refusing an order outside the band** - E14-S14, with the live limits.
* **The day's static limits** (``lower_circuit``/``upper_circuit``) - they stay
  NULL; the security master's ``PricRg`` holds them for banded stocks if a
  consumer ever needs them (the tick validator's ``set_circuit``).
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
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Protocol

from algotrader.common.calendar import (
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
    "NO_BAND",
    "SOURCE",
    "BandList",
    "BandListArchive",
    "BandListError",
    "BandListMissingError",
    "BandReport",
    "BandResult",
    "BandStore",
    "PriceBandSync",
    "RepositoryBandStore",
    "check_written",
    "fetch_band_list",
    "parse_band_list",
    "resolve_band_list",
]

#: One list per session, named for the session whose evening wrote it.
SOURCE: Final = "https://nsearchives.nseindia.com/content/equities/sec_list_{date}.csv"
_ORIGIN: Final = "https://nsearchives.nseindia.com/"

SYMBOL: Final = "Symbol"
SERIES: Final = "Series"
BAND: Final = "Band"
REQUIRED: Final = (SYMBOL, SERIES, BAND)
#: NSE's words for a security with no fixed band, exactly.
NO_BAND: Final = "No Band"
_BAND: Final = re.compile(r"\d{1,2}(\.\d{1,2})?")
_SERIES_CODE: Final = re.compile(r"[A-Z0-9]{2}")

#: 3,621 rows on 30 Nov 2026: 565 without a band, 3,056 with one.
MIN_ROWS: Final = 2000
MIN_NO_BAND: Final = 100
MIN_BANDED: Final = 1000
#: Of the list's EQ rows, the share the instrument master must know. Exact.
MIN_EQ_RESOLVED_SHARE: Final = Fraction(4, 5)
#: 177 KB on 30 Nov 2026; the bound is for a response that is not a list.
MAX_FILE_BYTES: Final = 4 * 1024 * 1024
#: NSE's archive is a public courtesy: at most one request a second.
FETCH_INTERVAL_SECONDS: Final = 1.0


class BandListError(ValueError):
    """A price-band list this system will not use; the message says why."""


class BandListMissingError(BandListError):
    """NSE has no price-band list for that session (HTTP 404) - yet, or at all."""


def _refuse(why: str) -> BandListError:
    """One line, escaped and bounded: parts of the detail come from the file."""
    return BandListError(one_safe_line(f"price-band list refused: {why}"))


@dataclass(frozen=True)
class BandList:
    """Each listed security's band by Kite name; ``None`` is NSE's "No Band"."""

    session: dt.date
    bands: Mapping[str, Decimal | None]


def parse_band_list(raw: bytes, *, session: dt.date) -> BandList:
    """The list NSE wrote after ``session``, checked whole, or
    :class:`BandListError` for the whole file."""
    if len(raw) > MAX_FILE_BYTES:
        raise _refuse(f"the {session} list exceeds {MAX_FILE_BYTES} bytes")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _refuse(f"the {session} list is not UTF-8 text") from None
    try:
        table = csv_rows(text)
    except MalformedCsvError as exc:
        raise _refuse(f"the {session} list is {exc}") from None
    while table and not table[-1]:
        table.pop()
    if not table:
        raise _refuse(f"the {session} list is empty")
    header = [name.strip() for name in table[0]]
    if any(not name for name in header) or len(set(header)) != len(header):
        raise _refuse(f"the {session} list's header has a blank or repeated column name")
    missing = [name for name in REQUIRED if name not in header]
    if missing:
        raise _refuse(f"the {session} list has no {', '.join(missing)} column")
    symbol_at, series_at, band_at = (header.index(name) for name in REQUIRED)
    width = len(header)
    bands: dict[str, Decimal | None] = {}
    for line, row in enumerate(table[1:], start=2):
        if len(row) != width:
            raise _refuse(f"line {line} has {len(row)} fields, not the header's {width}")
        symbol, series, band = row[symbol_at], row[series_at], row[band_at]
        try:
            _validate_symbol(symbol)
        except ValueError:
            raise _refuse(f"line {line}: {symbol[:24]!r} is not a symbol") from None
        if _SERIES_CODE.fullmatch(series) is None:
            raise _refuse(f"line {line}: {series[:8]!r} is not a series")
        if band == NO_BAND:
            value: Decimal | None = None
        elif _BAND.fullmatch(band) is not None and Decimal(band) > 0:
            value = Decimal(band)
        else:
            raise _refuse(f"line {line}: {band[:12]!r} is neither a band nor {NO_BAND!r}")
        name = kite_tradingsymbol(symbol, series)
        if name in bands:
            raise _refuse(f"line {line}: a second row for {name}")
        bands[name] = value
    without = sum(1 for value in bands.values() if value is None)
    counts = (
        (len(bands), MIN_ROWS, "rows"),
        (without, MIN_NO_BAND, f"{NO_BAND!r} rows"),
        (len(bands) - without, MIN_BANDED, "banded rows"),
    )
    for count, floor, what in counts:
        if count < floor:
            raise _refuse(
                f"the {session} list has {count} {what}, fewer than {floor}: a list that "
                f"lost rows reads as stocks no source has classified"
            )
    return BandList(session=session, bands=MappingProxyType(bands))


@dataclass(frozen=True)
class Resolved:
    """What to write: each listed active instrument and its band."""

    bands: Mapping[str, Decimal | None]


def resolve_band_list(band_list: BandList, *, instruments: frozenset[str]) -> Resolved:
    """The listed instruments the master knows, or :class:`BandListError` when
    the instrument master cannot be the right one."""
    if not instruments:
        raise _refuse("the instrument master is empty, so there is nothing to classify")
    equities = [name for name in band_list.bands if "-" not in name]
    known = sum(1 for name in equities if name in instruments)
    if known < MIN_EQ_RESOLVED_SHARE * len(equities):
        raise _refuse(
            f"the instrument master has only {known} of the {len(equities)} EQ securities the "
            f"{band_list.session} list names: it is stale, or not the master this system "
            f"trades from"
        )
    bands = {name: band for name, band in band_list.bands.items() if name in instruments}
    return Resolved(bands=MappingProxyType(bands))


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


def fetch_band_list(session: dt.date, *, opener: Opener = _open, timeout: float = 30.0) -> Fetched:
    """The list NSE wrote after ``session``. A 404 is :class:`BandListMissingError`."""
    url = SOURCE.format(date=session.strftime("%d%m%Y"))
    request = urllib.request.Request(  # noqa: S310 - fixed https URL
        url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept": "*/*"}
    )
    try:
        with opener(request, timeout) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                raise _refuse(f"NSE answered HTTP {status} for the {session} list")
            body: bytes = response.read(MAX_FILE_BYTES + 1)
            if len(body) > MAX_FILE_BYTES:
                raise _refuse(f"the response for {session} exceeds {MAX_FILE_BYTES} bytes")
            modified = _http_date(response.headers.get("Last-Modified"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise BandListMissingError(
                f"NSE has no price-band list for {session} (HTTP 404)"
            ) from None
        raise _refuse(f"NSE answered HTTP {exc.code} for the {session} list") from None
    except (OSError, http.client.HTTPException) as exc:
        # A failure while READING the body is a bare OSError or HTTPException
        # that urllib does not wrap (QA-E04-12).
        raise _refuse(f"the {session} list could not be fetched ({type(exc).__name__})") from exc
    return Fetched(body=body, last_modified=modified)


def _session_end(day: dt.date) -> dt.datetime:
    """The close, or that day's closing-auction end if later."""
    cas = cas_session_on(day)
    end = MARKET_CLOSE if cas is None else max(MARKET_CLOSE, cas.auction_end)
    return dt.datetime.combine(day, end, tzinfo=IST)


def check_written(last_modified: dt.datetime | None, *, session: dt.date, governs: dt.date) -> None:
    """The list named for ``session`` must have been written after that session
    ended and before ``governs`` opened."""
    if last_modified is None:
        raise _refuse(f"NSE gave no Last-Modified for the {session} list, so its age is unknown")
    ended = _session_end(session)
    opens = dt.datetime.combine(governs, MARKET_OPEN, tzinfo=IST)
    if not ended < last_modified < opens:
        written = last_modified.astimezone(IST).strftime("%Y-%m-%d %H:%M IST")
        raise _refuse(
            f"the {session} list was written {written}, outside {ended:%Y-%m-%d %H:%M} - "
            f"{opens:%Y-%m-%d %H:%M} IST: it is not the evening list for {governs}"
        )


class BandListArchive(RosterArchive):
    """The raw lists under ``root/YYYY/`` - written, atomically, only once one
    has been accepted - and the closed days NSE had none for (``.absent``)."""

    def path(self, day: dt.date) -> Path:
        return self._root / f"{day.year:04d}" / f"sec_list_{day:%d%m%Y}.csv"

    def absent_path(self, day: dt.date) -> Path:
        return self._root / f"{day.year:04d}" / f"sec_list_{day:%d%m%Y}.absent"


# ---------------------------------------------------------------------------
# One trade date, or a range of them
# ---------------------------------------------------------------------------


class BandStore(Protocol):
    """Where the day's bands go (``RepositoryBandStore`` over the real tables)."""

    async def active_symbols(self) -> frozenset[str]: ...

    async def write(self, trade_date: dt.date, bands: Mapping[str, Decimal | None]) -> int: ...


@dataclass(frozen=True)
class BandResult:
    trade_date: dt.date
    outcome: SyncOutcome
    detail: str = ""
    #: The session whose list governs ``trade_date`` - the day in its name.
    list_session: dt.date | None = None
    #: ``archive`` or ``network``.
    source: str = ""
    written: int = 0
    #: Instruments written with a band, and with none.
    banded: int = 0
    no_band: int = 0


@dataclass
class BandReport:
    results: list[BandResult] = field(default_factory=list)

    def of(self, outcome: SyncOutcome) -> list[BandResult]:
        return [r for r in self.results if r.outcome is outcome]

    @property
    def ok(self) -> bool:
        """Every session's bands written: nothing missing, nothing refused."""
        return not self.of(SyncOutcome.MISSING) and not self.of(SyncOutcome.REFUSED)


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@dataclass(frozen=True)
class _Found:
    session: dt.date
    raw: bytes
    source: str


class PriceBandSync:
    """Fetches (politely), checks, parses, archives and writes the bands."""

    def __init__(
        self,
        *,
        calendar: MarketCalendar,
        archive: BandListArchive,
        store: BandStore,
        fetch: Callable[[dt.date], Fetched] = fetch_band_list,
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
    ) -> BandResult:
        """Trade date T's bands, from the last list NSE wrote before T opened.
        Never raises for a bad list - the result says what happened, and a
        result that is not STORED wrote nothing. Raises ``HolidayDataError``
        when the session before T is in a year the calendar does not cover."""
        if not self._calendar.is_trading_day(trade_date):
            return BandResult(trade_date, SyncOutcome.NOT_A_TRADING_DAY)
        found = await self._find(trade_date)
        if isinstance(found, BandResult):
            return found
        session, raw, source = found.session, found.raw, found.source
        if not self._calendar.is_trading_day(session):
            log.warning(
                "NSE wrote a price-band list for %s, a day the calendar has no session on; "
                "it governs %s",
                session,
                trade_date,
            )
        try:
            band_list = parse_band_list(raw, session=session)
            names = instruments if instruments is not None else await self._store.active_symbols()
            resolved = resolve_band_list(band_list, instruments=names)
        except BandListError as exc:
            return BandResult(trade_date, SyncOutcome.REFUSED, str(exc), session, source)
        if source == "network":
            self._archive.write(session, raw)
        written = await self._store.write(trade_date, resolved.bands)
        no_band = sum(1 for band in resolved.bands.values() if band is None)
        return BandResult(
            trade_date,
            SyncOutcome.STORED,
            list_session=session,
            source=source,
            written=written,
            banded=len(resolved.bands) - no_band,
            no_band=no_band,
        )

    async def _find(self, trade_date: dt.date) -> _Found | BandResult:
        """The list that governs ``trade_date``: the latest NSE wrote before it
        opened - E04-S02's rule, as the roster's and the security master's
        (E04-S05) are read. A result instead of a list says why there is none
        to use - and nothing is written for the day."""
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
                return BandResult(
                    trade_date,
                    SyncOutcome.MISSING,
                    (
                        f"the archive does not record whether NSE wrote a list for {day} "
                        f"(offline run)"
                        if is_closed
                        else f"the {day} list is not in the archive (offline run)"
                    ),
                    list_session=day,
                )
            try:
                fetched = await self._polite_fetch(day)
                check_written(fetched.last_modified, session=day, governs=trade_date)
            except BandListMissingError as exc:
                if not is_closed:
                    return BandResult(trade_date, SyncOutcome.MISSING, str(exc), day, "network")
                ended = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0, 0), tzinfo=IST)
                asked = self._now()
                if asked < ended:
                    # NSE writes a session's list that evening: until the day is
                    # over, a 404 cannot say there was no session.
                    return BandResult(
                        trade_date,
                        SyncOutcome.MISSING,
                        f"NSE has no list for {day} yet and that day is not over, so whether it "
                        f"held a session - whose list would govern {trade_date} - is unknown",
                        day,
                        "network",
                    )
                self._archive.mark_absent(day, at=asked)
                continue
            except BandListError as exc:
                return BandResult(trade_date, SyncOutcome.REFUSED, str(exc), day, "network")
            return _Found(day, fetched.body, "network")
        # The loop's last day is the previous trading day, and it always returns.
        raise AssertionError("unreachable")  # pragma: no cover

    async def backfill(
        self,
        start: dt.date,
        end: dt.date,
        *,
        progress: Callable[[BandResult], object] | None = None,
    ) -> BandReport:
        """Every trading day in ``[start, end]``. Resumable: an archived list is
        read from disk, and a written day is rewritten to the same values.

        Raises before any request if the range is inverted or reaches a year
        the calendar does not cover.
        """
        days = self._calendar.trading_days_between(start, end)
        instruments = await self._store.active_symbols()
        report = BandReport()
        for day in days:
            result = await self.sync_day(day, instruments=instruments)
            report.results.append(result)
            if result.outcome not in (SyncOutcome.STORED, SyncOutcome.NOT_A_TRADING_DAY):
                log.error(
                    "price bands %s: %s - %s; its bands stay unknown",
                    day,
                    result.outcome.value,
                    result.detail,
                )
            if progress is not None:
                progress(result)
        return report


class RepositoryBandStore:
    """:class:`BandStore` over the real tables: one transaction per day."""

    def __init__(self, factory: Any) -> None:
        self._factory = factory

    async def active_symbols(self) -> frozenset[str]:
        from algotrader.common.db.engine import read_only
        from algotrader.common.db.repositories import InstrumentRepository

        async with read_only(self._factory) as session:
            return await InstrumentRepository(session).active_symbols()

    async def write(self, trade_date: dt.date, bands: Mapping[str, Decimal | None]) -> int:
        from algotrader.common.db.engine import unit_of_work
        from algotrader.common.db.repositories import DailyStatusRepository, InstrumentRepository

        if not bands:
            return 0
        async with unit_of_work(self._factory) as session:
            instruments = InstrumentRepository(session)
            await instruments.refresh_cache()
            records = [
                {
                    "symbol_id": await instruments.symbol_id(name),
                    "trade_date": trade_date,
                    "has_circuit_band": band is not None,
                    "circuit_band_pct": band,
                }
                for name, band in sorted(bands.items())
            ]
            return await DailyStatusRepository(session, instruments).upsert(records)
