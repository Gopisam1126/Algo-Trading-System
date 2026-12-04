"""NSE's index values per session: the daily all-indices file, stored (E06-S07).

Relative strength measures a stock against its sector's NSE index and the
sector against the Nifty 50 (``premarket/relative_strength.py``); the market
context reads India VIX (E09-S02) and the sectoral indices (E09-S04). NSE
writes every index's values for a session to one file -
``content/indices/ind_close_all_<DDMMYYYY>.csv`` on its archive - and this
module fetches it per session, parses it strictly, archives it and stores it
in ``index_close``.

## The design record

**The decision.** A session's index values are its own file, read like the
bhavcopy (E03-S01): the calendar decides which days are sessions, a 404 on a
session is MISSING (never a holiday), one malformed row refuses the file, and
the file is archived only once it has parsed.

**The alternatives rejected.** *Index values from Kite* - its instrument dump
lists NSE's indices with no history, and its historical API needs the owner's
app. *Sector strength from the constituents in our own store* - it would cover
every sector with one definition, but the store's adjusted series still carry
~100 unrecorded splits and bonuses (E03-S04's level shifts) that NSE's indices
do not, and an equal-weighted mean is not the market's free-float measure.

**The failure it prevents.** A relative strength measured against a truncated
file, a stale day's file served for today's, or an HTML page: each would rank
sectors on numbers that were not the session's.

**A zero is a value (SIT-013).** "Every index value is positive" was written
here first, and NSE's own files refuted it: the Nifty50 Dividend Points
restarts from 0.0 on 1 April each year, so ``close > 0`` - in the parser and
in the table - refused all 15 sessions from 1 to 23 Apr 2026 whole. A zero
close is now stored for a points index (one NSE computes from closes alone:
open, high and low ``-``); beside a traded range, for a required index, or on
more than ``MAX_ZERO_CLOSES`` indices of one file it still refuses the file.

**What it does not do.** Budget and Muhurat Sundays (1 Feb and 8 Nov 2026):
NSE publishes a file for each, and the calendar stands the system down on
both, so they are not sessions here - as the bhavcopy skips them. NSE adds
indices over time (144 on 1 Jan 2026, 169 on 1 Dec; the sector indices for
Capital Goods, Construction, Consumer Services, Power, Telecommunications and
Commercial & Transport Services first appear on 15 Jun 2026): an index has
history from its first file, and the reader decides what a short history
means. The Muhurat session's file lists fewer indices than a regular
session's, so it dates nothing (it once dated those six to November).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import http.client
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final, Protocol

from algotrader.common.calendar import MarketCalendar
from algotrader.common.text import MalformedCsvError, csv_rows, one_safe_line
from algotrader.premarket.bhavcopy import FETCH_INTERVAL_SECONDS, DayOutcome

__all__ = [
    "HEADER",
    "REQUIRED",
    "SOURCE",
    "IndexCloseArchive",
    "IndexCloseError",
    "IndexCloseLoader",
    "IndexCloseMissingError",
    "IndexDayResult",
    "IndexReport",
    "IndexRow",
    "RepositoryIndexStore",
    "fetch_index_closes",
    "parse_index_closes",
]

log = logging.getLogger(__name__)

#: One file per session, named for it. Fixed, https only.
SOURCE: Final = "https://nsearchives.nseindia.com/content/indices/ind_close_all_{date}.csv"
_ORIGIN: Final = "https://nsearchives.nseindia.com/"

#: The header, exactly as published - identical in every 2026 file read on
#: 4 Dec 2026 (1 Jan, 2 Jan, 30 Jan, 1 Feb, 2 Feb, 8 Nov, Nov-Dec).
HEADER: Final = (
    "Index Name",
    "Index Date",
    "Open Index Value",
    "High Index Value",
    "Low Index Value",
    "Closing Index Value",
    "Points Change",
    "Change(%)",
    "Volume",
    "Turnover (Rs. Cr.)",
    "P/E",
    "P/B",
    "Div Yield",
)

#: A real file is ~20 KB. The bound is for the response that is not one.
MAX_FILE_BYTES: Final = 256 * 1024

#: 144 indices on 1 Jan 2026. Fewer than this is a truncated file.
MIN_INDICES: Final = 100

#: What every session's file must carry: the benchmark relative strength
#: ranks sectors against, the broad market, and the volatility index.
REQUIRED: Final = frozenset({"Nifty 50", "Nifty 500", "India VIX"})

#: Indices that may stand at zero in one file. NSE has one today: the Nifty50
#: Dividend Points, which accumulates the Nifty 50's dividends over the
#: financial year and restarts from 0.0 on 1 April (0.0 on every session from
#: 1 to 23 Apr 2026, 5.53 on the 24th). More zeros than this is not NSE's file.
MAX_ZERO_CLOSES: Final = 3

#: An index name as NSE writes it; ``index_close.index_name`` is VARCHAR(80)
#: and the longest in 2026 is 54 characters.
_MAX_NAME: Final = 80
_VALUE = re.compile(r"\d+(?:\.\d{1,4})?")


class IndexCloseError(ValueError):
    """A file this system will not store. Never partial."""


class IndexCloseMissingError(IndexCloseError):
    """NSE has no file for the session (HTTP 404)."""


def _refuse(why: str) -> IndexCloseError:
    return IndexCloseError(one_safe_line(why))


@dataclass(frozen=True)
class IndexRow:
    name: str
    day: dt.date
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal


def _value(text: str, *, line: int, column: str, optional: bool) -> Decimal | None:
    """A value as NSE writes one: digits, at most four places, never signed;
    ``-`` only where ``optional``. Zero passes here; the row decides (below)."""
    if optional and text == "-":
        return None
    if not _VALUE.fullmatch(text):
        raise _refuse(f"line {line}: {column} {text[:16]!r} is not a number of at most 4 places")
    try:
        return Decimal(text)
    except InvalidOperation:  # pragma: no cover - the pattern admits only decimals
        raise _refuse(f"line {line}: {column} {text[:16]!r} is not a number") from None


def parse_index_closes(raw: bytes, *, day: dt.date) -> tuple[IndexRow, ...]:
    """The session's index values, or a refusal saying why not."""
    if len(raw) > MAX_FILE_BYTES:
        raise _refuse(f"the file for {day} is {len(raw)} bytes; an index file is not")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _refuse(f"the file for {day} is not UTF-8 text") from None
    try:
        rows = csv_rows(text)
    except MalformedCsvError as exc:
        raise _refuse(f"the file for {day} is {exc}") from None
    if not rows or tuple(cell.strip() for cell in rows[0]) != HEADER:
        shown = [cell.strip()[:24] for cell in rows[0][:4]] if rows else []
        raise _refuse(f"the file for {day} has header {shown!r}, not the index file's")
    stamp = day.strftime("%d-%m-%Y")
    found: list[IndexRow] = []
    seen: set[str] = set()
    zeros: list[str] = []
    for line, row in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue
        if len(row) != len(HEADER):
            raise _refuse(f"line {line} of the file for {day} has {len(row)} fields")
        name, date = row[0].strip(), row[1].strip()
        if not name or len(name) > _MAX_NAME or one_safe_line(name) != name:
            raise _refuse(f"line {line} of the file for {day} has an unusable index name")
        if date != stamp:
            raise _refuse(f"line {line} is dated {date[:12]!r}; the file for {day} is {stamp}")
        if name in seen:
            raise _refuse(f"the file for {day} lists {name} twice")
        seen.add(name)
        open_, high, low = (
            _value(row[i].strip(), line=line, column=HEADER[i], optional=True) for i in (2, 3, 4)
        )
        close = _value(row[5].strip(), line=line, column=HEADER[5], optional=False)
        assert close is not None  # not optional
        for column, value in zip(HEADER[2:5], (open_, high, low), strict=True):
            if value == 0:
                raise _refuse(f"line {line}: {name}'s {column} is 0")
        if close == 0:
            # A points index NSE computes from closes alone may stand at zero
            # (Nifty50 Dividend Points from 1 April). A traded level - one
            # with an open, high and low - or a required index may not.
            if name in REQUIRED or not (open_ is None and high is None and low is None):
                raise _refuse(f"line {line}: {name}'s close is 0, and it is not a points index")
            zeros.append(name)
        if high is not None and low is not None and high < low:
            raise _refuse(f"line {line}: {name}'s high {high} is below its low {low}")
        found.append(IndexRow(name=name, day=day, open=open_, high=high, low=low, close=close))
    if len(zeros) > MAX_ZERO_CLOSES:
        raise _refuse(
            f"the file for {day} has {len(zeros)} indices at zero; NSE's has at most "
            f"{MAX_ZERO_CLOSES} (a points index restarting from zero)"
        )
    if len(found) < MIN_INDICES:
        raise _refuse(
            f"the file for {day} lists {len(found)} indices; NSE's lists over {MIN_INDICES}, "
            f"so this one is truncated"
        )
    absent = sorted(REQUIRED - seen)
    if absent:
        raise _refuse(f"the file for {day} lacks {', '.join(absent)}")
    return tuple(found)


Opener = Callable[[urllib.request.Request, float], Any]


def _open(request: urllib.request.Request, timeout: float) -> Any:
    """``urlopen`` for NSE's archive origin and nothing else (bandit B310)."""
    if not request.full_url.startswith(_ORIGIN):
        raise _refuse(f"refusing to open {request.full_url[:48]!r}: not {_ORIGIN}")
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310  # nosec B310 - origin checked above


def fetch_index_closes(day: dt.date, *, opener: Opener = _open, timeout: float = 30.0) -> bytes:
    """The session's file. A 404 is :class:`IndexCloseMissingError`."""
    url = SOURCE.format(date=day.strftime("%d%m%Y"))
    request = urllib.request.Request(  # noqa: S310 - fixed https URL
        url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept": "*/*"}
    )
    try:
        with opener(request, timeout) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                raise _refuse(f"NSE answered HTTP {status} for {day}'s index file")
            body: bytes = response.read(MAX_FILE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise IndexCloseMissingError(f"NSE has no index file for {day} (HTTP 404)") from None
        raise _refuse(f"NSE answered HTTP {exc.code} for {day}'s index file") from None
    except (OSError, http.client.HTTPException) as exc:
        # A failure while READING the body is a bare OSError or HTTPException
        # urllib does not wrap (QA-E04-12, held by test_fetch_failures.py).
        raise _refuse(
            f"the index file for {day} could not be fetched ({type(exc).__name__})"
        ) from exc
    if len(body) > MAX_FILE_BYTES:
        raise _refuse(f"the response for {day} exceeds {MAX_FILE_BYTES} bytes")
    return body


class IndexCloseArchive:
    """The raw files, one per session, under ``root/YYYY/``. Written only after
    a file has parsed, so the archive never holds one this system refused."""

    def __init__(self, root: Path | str) -> None:
        self._root = Path(root)

    def path(self, day: dt.date) -> Path:
        name = Path(SOURCE.format(date=day.strftime("%d%m%Y"))).name
        return self._root / f"{day.year:04d}" / name

    def read(self, day: dt.date) -> bytes | None:
        path = self.path(day)
        return path.read_bytes() if path.is_file() else None

    def write(self, day: dt.date, raw: bytes) -> Path:
        """Atomically: a reader sees the whole file or none of it."""
        path = self.path(day)
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".partial")
        partial.write_bytes(raw)
        os.replace(partial, path)
        return path


class IndexStore(Protocol):
    async def store(self, rows: Sequence[IndexRow]) -> int: ...


@dataclass(frozen=True)
class IndexDayResult:
    day: dt.date
    outcome: DayOutcome
    detail: str = ""
    stored: int = 0
    #: ``archive`` or ``network``.
    source: str = ""


@dataclass
class IndexReport:
    results: list[IndexDayResult] = field(default_factory=list)

    def of(self, outcome: DayOutcome) -> list[IndexDayResult]:
        return [r for r in self.results if r.outcome is outcome]

    @property
    def ok(self) -> bool:
        return not self.of(DayOutcome.MISSING) and not self.of(DayOutcome.REFUSED)

    @property
    def stored(self) -> int:
        return sum(r.stored for r in self.results)


class IndexCloseLoader:
    """Fetches (politely), parses, archives and stores the index files."""

    def __init__(
        self,
        *,
        calendar: MarketCalendar,
        archive: IndexCloseArchive,
        store: IndexStore,
        fetch: Callable[[dt.date], bytes] = fetch_index_closes,
        offline: bool = False,
        min_interval: float = FETCH_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        if min_interval < FETCH_INTERVAL_SECONDS:
            raise ValueError(
                f"min_interval {min_interval} is below {FETCH_INTERVAL_SECONDS}s: NSE's archive "
                f"is a public courtesy"
            )
        self._calendar = calendar
        self._archive = archive
        self._store = store
        self._fetch = fetch
        self._offline = offline
        self._interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._last_fetch: float | None = None

    async def _polite_fetch(self, day: dt.date) -> bytes:
        if self._last_fetch is not None:
            wait = self._interval - (self._clock() - self._last_fetch)
            if wait > 0:
                await self._sleep(wait)
        try:
            return await asyncio.to_thread(self._fetch, day)
        finally:
            self._last_fetch = self._clock()

    async def sync_day(self, day: dt.date) -> IndexDayResult:
        """One session: archive or network, parse, then store. Never raises for
        a bad file - the result says what happened."""
        if not self._calendar.is_trading_day(day):
            return IndexDayResult(day, DayOutcome.NOT_A_TRADING_DAY)
        raw = self._archive.read(day)
        source = "archive"
        if raw is None:
            if self._offline:
                return IndexDayResult(day, DayOutcome.MISSING, "not in the archive (offline run)")
            source = "network"
            try:
                raw = await self._polite_fetch(day)
            except IndexCloseMissingError as exc:
                return IndexDayResult(day, DayOutcome.MISSING, str(exc), source=source)
            except IndexCloseError as exc:
                return IndexDayResult(day, DayOutcome.REFUSED, str(exc), source=source)
        try:
            rows = parse_index_closes(raw, day=day)
        except IndexCloseError as exc:
            return IndexDayResult(day, DayOutcome.REFUSED, str(exc), source=source)
        if source == "network":
            self._archive.write(day, raw)
        stored = await self._store.store(rows)
        return IndexDayResult(day, DayOutcome.STORED, stored=stored, source=source)

    async def backfill(
        self,
        start: dt.date,
        end: dt.date,
        *,
        progress: Callable[[IndexDayResult], object] | None = None,
    ) -> IndexReport:
        """Every session in ``[start, end]``; resumable and idempotent. Raises
        before any request for an inverted range or an uncovered year."""
        report = IndexReport()
        for day in self._calendar.trading_days_between(start, end):
            result = await self.sync_day(day)
            report.results.append(result)
            if result.outcome is not DayOutcome.STORED:
                log.warning("index file %s: %s - %s", day, result.outcome.value, result.detail)
            if progress is not None:
                progress(result)
        return report


class RepositoryIndexStore:
    """:class:`IndexStore` over ``index_close``: one transaction per session."""

    def __init__(self, factory: Any) -> None:
        self._factory = factory

    async def store(self, rows: Sequence[IndexRow]) -> int:
        from algotrader.common.db.engine import unit_of_work
        from algotrader.common.db.index_closes import IndexCloseRepository

        if not rows:
            return 0
        async with unit_of_work(self._factory) as session:
            return await IndexCloseRepository(session).upsert(
                [
                    {
                        "index_name": r.name,
                        "trade_date": r.day,
                        "open": r.open,
                        "high": r.high,
                        "low": r.low,
                        "close": r.close,
                    }
                    for r in rows
                ]
            )
