"""Corporate actions and the earnings calendar, from NSE's PR file (E04-S06).

Two things a technical system must know about a stock before it trades it:
whether its price history is on today's basis (a 1:5 split makes a Rs 2,500
stock Rs 500 overnight, and unadjusted that is an 80% "crash" every indicator
believes), and whether the company reports results today (a gap no technical
thesis survives). Before this module nothing wrote ``corporate_action``, so
every adjusted read equalled the raw price (audit ENG-028), and
``has_earnings_today`` was NULL - unknown - for every stock.

## The design record

**The decision.** Both come from NSE's ``PR<DDMMYY>.zip`` (the "Bhavcopy (PR)"
entry of NSE's daily-reports index), under
``nsearchives.nseindia.com/archives/equities/bhavcopy/pr/`` - the archive host
every other premarket file comes from. NSE writes it the evening of each
session it holds (16:36-16:47 IST in Dec 2026), named for that session. Its
readme names the two members read here: ``bc<DDMMYYYY>.csv``, "the corporate
action details for securities" - each forthcoming action with its record and
ex-dates, listed from about fifteen days before the ex-date to the ex-date
itself - and ``bm<DDMMYYYY>.txt``, "details of Board Meetings of companies":
the meetings intimated to NSE THAT day, each with its date and purpose.

**Corporate actions: the eve file, and only what has gone ex.** Trade date T
writes the equity-series actions with an ex-date on or before T listed in the
LAST file NSE wrote before T opened - its previous session's, or a session the
calendar does not trade (the 2026 Budget Sunday and Muhurat each have one).
Two rules, each from the data:

* *Only ex-date <= T.* Factors apply to every bar before an action's ex-date,
  so recording a split a week early would rescale the whole stored history
  while the market still trades on the old basis - every indicator wrong for a
  week. An action is written on the eve of its ex-date, when the history and
  the next session's prices change basis together.
* *Only the eve file.* NSE revises ex-dates: AJMERA's 1:5 split was listed
  ex 15 Jan 2026 until 12 Jan, then ex 14 Jan when 15 Jan became a closure.
  Accumulating every file ever read would have written both. Of 200 ratio
  actions in 2026, 198 are in their eve file under the date they took effect;
  the other two are AJMERA's stale listings.

Each row is classified from its purpose (``classify_purpose``): NSE writes it
as free text in at least 494 spellings in 2026 (``FVSPLT FRM RS 10 TO RE 1``,
``FV SPLT FRM RS10 TO RE1``, ``FVSPLT FRMRS 100 TO RE 1``, ``BONUS 1:2``,
``CNSLDATNRE1 TO RS10``, ``DIV-RS 5/SPLDIV-RS 10``...). A split or a
consolidation is stored as its face values, new:old - ``RS 10 TO RS 2`` is
2:10, one share becoming five - which is the table's share-count convention
with no division to round. A bonus goes through ``bonus_ratio``. A dividend is
recorded with the sum of its parts (it moves no factor: APPLY_DIVIDEND_
ADJUSTMENT is off). Everything else is reported, never written: a demerger, a
merger, a capital reduction or a rights issue changes the price basis in a way
no ratio here models, so its symbol is named in the result and the stored-bar
check (E03-S04) will show the level shift; a buyback, an AGM or an interest
payment changes nothing. **A bonus of preference shares is not a bonus**:
``SCH AGMT-BONUS NCRPS 1:1`` grants redeemable preference shares and leaves the
equity count alone - read as an equity bonus it would halve the stock's whole
history. It is refused before any ratio is read.

**Earnings: every board meeting intimated in the last 70 days.** ``bm`` lists
each meeting once, on the day it is intimated, a median of 6 days ahead and at
most 63 in 2026 (99% within 36, of 10,809 results intimations). So T reads the
``bm`` of every file NSE wrote in the 70 days before it - every session of the
calendar's, and each closed day is asked for: the Budget Sunday's file held 170
intimations that no other file repeats, results meetings on 4, 10 and 13 Feb
among them. A closed day's 404 counts as "NSE wrote nothing" only once that day
is over, and is recorded (``.absent``) so an offline run can tell it from a day
nobody asked about (E04-S02's rule). A meeting whose purpose mentions results
puts its stock in the exclusion window: the session of the meeting, the
``earnings_sessions_after`` sessions after it (results land after the close, and
a meeting on a Saturday gaps the Monday) and the ``earnings_sessions_before``
sessions before it. Intimation is every listed company's obligation (SEBI LODR
Reg. 29), so the list is exhaustive: every active instrument is written, true
or false, as the F&O ban's are - but only from a COMPLETE window. One missing
file, and T's flag stays unknown, which every reader refuses.

**What is checked. Any failure refuses the file.** The zip opens, its CRCs
hold and both members are there, named for the session, within size bounds; the
``bc`` header is NSE's exact ten columns and every row has ten fields and ISO
dates; the ``bm`` header is NSE's, each record is ``NAME SYMBOL : DD-MON-YYYY :
PURPOSE`` with its continuation lines, and nothing precedes the first record;
over the network, ``Content-Length`` matches and ``Last-Modified`` falls after
the session ended and before T opened.

**The alternatives rejected.**

* *NSE's event-calendar and corporate-actions APIs* (``www.nseindia.com/api``).
  Since late Nov 2026 the site 301s to ``www.nseindia.in``, which answered this
  host; developers report it refusing cloud hosts, and the production host is
  one. The archive is what every other source here already reads.
* *The CM security master's AddtlInf* (E03-S04's suggestion). It holds each
  security's LATEST action only, the next replacing the last, and a
  consolidation may carry no ex-date there (CCAVENUE).
* *A ``board_meeting`` table, accumulated.* A day nobody read would leave a
  silent hole; re-reading the window's files from the archive each morning
  cannot skip one without saying so.
* *Writing actions as soon as they are listed.* See "only ex-date <= T".

**The failure it prevents.** A split that leaves the history 5x too high, so
every EMA and ATR across it is wrong, and the sizer sizes from that ATR; a
preference-share bonus that halves a history that never changed; a stock
traded into its results; a missing intimation read as no meeting.

**Market capitalisation: the eve file's ``mcap``, and NSE's number (E04-S12).**
The same zip's ``mcap<DDMMYYYY>.csv`` gives every security's market
capitalisation at the session's close, in rupees to the paisa, closed by three
total lines (Listed, Permitted, Total). T's figure comes from the eve file, as
its actions do, and is written to ``instrument_daily_status.market_cap_rs``
for every active instrument the member prices; one it does not price stays
NULL - unknown, which the market-cap filter (E07-S02) refuses. The figure is
NSE's, never recomputed: issue size x close differs from it by more than ten
paise on a third of 2026's rows, and by 5% or more on 871 (sub-rupee stocks).
A stock that did not trade is priced by NSE at its last close (629 rows of
2026 more than a year old); that is still NSE's figure, and the volume filter
is what refuses an idle stock. A row NSE prices at zero is no market cap and
is left unknown. **The member is checked whole and alone:** the exact header,
every row dated the file's session, a symbol, a series, NSE's two categories,
rupees to two places, no security twice, at least ``MIN_MARKET_CAP_ROWS``
rows (2,777 to 3,263 in 2026) - and the rows of each category, and all of
them, add up to NSE's own total lines within a paisa a row (2026's worst:
Rs 1.24 on ~3,000 rows; its smallest row is Rs 199,794, so a missing row
cannot hide). A member that fails refuses MARKET CAP for T and nothing else:
the actions and earnings flags come from ``bc`` and ``bm``, and a change to
one member must not stop the others.

**What would make this wrong.** NSE dropping or renaming a member, or its
columns (refused). NSE moving ``mcap`` to another unit or to free-float
capitalisation under the same header (the floor would bind on a different
number; the header names rupees, and the trailer check would still pass). A
new spelling of a split (reported as UNRECOGNISED and, being unrecorded,
shown by the stored-bar check as a level shift - never silently applied). An
ex-date revised AFTER the eve file (none in 2026). A results meeting intimated
more than 70 days ahead (none in 2026; the longest was 63) or intimated late,
after its own date (140 in 2026, read as soon as listed).
NSE retiring ``nsearchives.nseindia.com``: its index already lists every file
under ``nsearchives.nseindia.in`` (Dec 2026), and the move is E04-S13's.

## What is deliberately not here

* **Filtering** - ``hard_filters.exclude_earnings_today`` and
  ``min_market_cap_cr`` are E07-S02's. This module writes the facts.
* **Factors for the unmodelled actions** - a demerger needs the parent's
  cost split, a rights issue its price; named, not guessed.
* **Scheduling** - the 05:30 data sync runs it (``premarket/data_sync.py``,
  E11-S02); what starts the pipeline each morning is E23-S09.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import email.utils
import http.client
import io
import logging
import os
import re
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Protocol

from algotrader.common.calendar import (
    IST,
    MARKET_CLOSE,
    MARKET_OPEN,
    HolidayDataError,
    MarketCalendar,
    cas_session_on,
)
from algotrader.common.db.corporate_actions import AdjustmentError, bonus_ratio, check_ratio
from algotrader.common.enums import CorporateActionType
from algotrader.common.models.trading import _validate_symbol
from algotrader.common.text import MalformedCsvError, csv_rows, one_safe_line
from algotrader.premarket.surveillance import Fetched, RosterArchive, SyncOutcome
from algotrader.premarket.universe import kite_tradingsymbol

log = logging.getLogger(__name__)

__all__ = [
    "EQUITY_SERIES",
    "LOOKBACK_DAYS",
    "SOURCE",
    "ActionKind",
    "BoardMeeting",
    "Classified",
    "CorporateEventSync",
    "CorporateEventsResult",
    "EarningsWindow",
    "EventStore",
    "ListedAction",
    "MarketCaps",
    "MarketCapsRefused",
    "PrArchive",
    "PrFile",
    "PrFileError",
    "PrFileMissingError",
    "RepositoryEventStore",
    "actions_due",
    "classify_purpose",
    "earnings_flags",
    "fetch_pr_file",
    "parse_pr_file",
]

#: One file per session NSE holds, named for it (``PR091226.zip``).
SOURCE: Final = "https://nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR{date}.zip"
_ORIGIN: Final = "https://nsearchives.nseindia.com/"

#: The equity series a Kite instrument can be (NSE's legend of series): the
#: main board rolling (EQ) and trade for trade (BE, BZ), and SME (SM, ST, SZ).
#: ``bc`` also lists debt (N1, U1, ...), the block window (BL) and QIP (IQ).
EQUITY_SERIES: Final = ("EQ", "BE", "BZ", "SM", "ST", "SZ")

#: Calendar days of board-meeting intimations read for a trade date. The
#: longest lead in 2026 was 63 days (99.9% within 55).
LOOKBACK_DAYS: Final = 70

#: 657 KB zipped on 9 Dec 2026; 2 MB inflated. Bounds for what is not one.
MAX_FILE_BYTES: Final = 8 * 1024 * 1024
MAX_MEMBER_BYTES: Final = 4 * 1024 * 1024

#: NSE's ``bc`` header, exactly (read for every session of 2026).
BC_HEADER: Final = (
    "SERIES",
    "SYMBOL",
    "SECURITY",
    "RECORD_DT",
    "BC_STRT_DT",
    "BC_END_DT",
    "EX_DT",
    "ND_STRT_DT",
    "ND_END_DT",
    "PURPOSE",
)
#: NSE's ``bm`` header, whitespace collapsed.
BM_HEADER: Final = "COMPANY NAME SYMBOL : BM DATE : BM PURPOSE"
#: NSE's ``mcap`` header, exactly (every file of 2026).
MCAP_HEADER: Final = (
    "Trade Date",
    "Symbol",
    "Series",
    "Security Name",
    "Category",
    "Last Trade Date",
    "Face Value(Rs.)",
    "Issue Size",
    "Close Price/Paid up value(Rs.)",
    "Market Cap(Rs.)",
)
#: The categories ``mcap`` lists, and the total lines that close it, in order.
MCAP_CATEGORIES: Final = ("Listed", "Permitted")
MCAP_TOTALS: Final = (*MCAP_CATEGORIES, "Total")
#: 2,777 to 3,263 securities a file in 2026: fewer is not the list.
MIN_MARKET_CAP_ROWS: Final = 1_000
#: Each row is rounded to the paisa, so its total may differ by half a paisa a
#: row; allowed a whole one (2026's worst: Rs 1.24 on ~3,000 rows).
_ROUNDING_PER_ROW: Final = Decimal("0.01")
_MCAP_DATE: Final = re.compile(r"(?P<day>\d{2}) (?P<month>[A-Za-z]{3}) (?P<year>\d{4})")
_RUPEES: Final = re.compile(r"\d{1,16}\.\d{2}")
#: NSE's series codes are two characters (EQ, BE, SM, IV, RR, X1, ...).
_SERIES: Final = re.compile(r"[A-Z][A-Z0-9]")
_BM_RECORD: Final = re.compile(
    r"^(?P<name>.*\S)\s+(?P<symbol>\S+)\s+:\s+(?P<date>\d{2}-[A-Za-z]{3}-\d{4})\s+:\s*(?P<purpose>.*)$"
)
_MONTHS: Final = {
    name: number
    for number, name in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"),
        start=1,
    )
}
#: A purpose is at most this long where it reaches a report or a log line.
_PURPOSE_SHOWN: Final = 60
#: NSE's archive is a public courtesy: at most one request a second.
FETCH_INTERVAL_SECONDS: Final = 1.0
#: Unrecorded actions logged per trade date; the rest are counted.
MAX_UNRECORDED_LOGGED: Final = 20


class PrFileError(ValueError):
    """A PR file this system will not use; the message says why."""


class PrFileMissingError(PrFileError):
    """NSE has no PR file for that day (HTTP 404) - yet, or at all."""


_REFUSED = "PR file refused: "


def _refuse(why: str) -> PrFileError:
    """One line, escaped and bounded: parts of it come from the file."""
    return PrFileError(one_safe_line(f"{_REFUSED}{why}"))


# ---------------------------------------------------------------------------
# Classifying a purpose
# ---------------------------------------------------------------------------


class ActionKind(StrEnum):
    SPLIT = "SPLIT"
    BONUS = "BONUS"
    CONSOLIDATION = "CONSOLIDATION"
    DIVIDEND = "DIVIDEND"
    #: Changes the price basis in a way no ratio here models.
    UNMODELLED = "UNMODELLED"
    #: Changes nothing a price series carries.
    NO_PRICE_EFFECT = "NO_PRICE_EFFECT"
    #: A purpose this module cannot read. Reported, never written.
    UNRECOGNISED = "UNRECOGNISED"


#: The kinds that are rows in ``corporate_action``.
RECORDED: Final = frozenset(
    {ActionKind.SPLIT, ActionKind.BONUS, ActionKind.CONSOLIDATION, ActionKind.DIVIDEND}
)


@dataclass(frozen=True, slots=True)
class Classified:
    """What one purpose means. ``ratio`` is old:new share COUNTS (the table's
    convention) for the three ratio kinds; ``amount`` the rupees per share of
    a dividend; ``label`` names an unmodelled or unrecognised purpose."""

    kind: ActionKind
    ratio: tuple[Decimal, Decimal] | None = None
    amount: Decimal | None = None
    label: str = ""


_NUM: Final = r"(\d+(?:\.\d+)?)"
_CUR: Final = r"(?:RS|RE)\.?\s*"
#: Face value from one amount to another: a split when it falls, a
#: consolidation when it rises. NSE writes the target's currency or not.
_FACE_VALUE: Final = re.compile(
    rf"^(?:F\s*V\s*SPLT|FVSPLT|FV\s*SPLIT|FACE VALUE SPLIT(?: \(SUB-DIVISION\))?|CNSLDATN|"
    rf"CONSOLIDATION(?: OF SHARES)?)\s*-?\s*(?:FRM|FROM)?\s*{_CUR}{_NUM}\s*(?:/-)?\s*"
    rf"(?:PER SHARE\s*)?TO\s*(?:{_CUR})?{_NUM}\s*(?:/-)?\s*(?:PER SHARE)?$"
)
_BONUS: Final = re.compile(r"^BONUS\s*(\d+)\s*:\s*(\d+)$")
#: The widest ratio written, either way. 2026's widest was 1:100 (two gold
#: ETFs' face value, Rs 100 -> Re 1, of 111 ratio actions); a wider one is far
#: likelier a typo in NSE's text than a real action, and a wrong ratio
#: rescales a stock's whole history. Reported for a person instead.
MAX_RATIO: Final = Decimal(1000)
_DIV_WORD: Final = (
    r"(?:INT(?:ERIM)?\s*DIV(?:IDEND)?|INTDV|NTDIV|SPL\s*DIV|SPDIV|SPDV|"
    r"SPECIAL\s*DIV(?:IDEND)?|FINAL\s*DIV(?:IDEND)?|DIV(?:IDEND)?)"
)
_DIV_PART: Final = re.compile(
    rf"^{_DIV_WORD}\s*-?\s*{_CUR}{_NUM}\s*(?:/-)?\s*(?:PER\s*SH(?:ARE)?)?$"
)
_DIV_PAIR: Final = re.compile(
    rf"^{_DIV_WORD}\s*/\s*{_DIV_WORD}\s*-?\s*{_CUR}{_NUM}\s*&\s*(?:{_CUR})?{_NUM}$"
)
#: Before any ratio is read: a bonus of preference shares is not an equity bonus.
_PREFERENCE: Final = re.compile(r"NCRPS|PREF")
_UNMODELLED: Final = (
    # Not \b: "RIGHTS97:1000@PRMRS140/-" has no boundary between S and 9.
    ("RIGHTS", re.compile(r"^(?:RIGHTS?|RGHTS?|RHTS|RGHT)(?![A-Z])")),
    ("DEMERGER", re.compile(r"DEMERGER")),
    ("MERGER", re.compile(r"MERGER|AMALGAMATION")),
    ("CAPITAL REDUCTION", re.compile(r"CAP(?:ITAL)?\s*RED")),
)
_NO_PRICE_EFFECT: Final = (
    ("BUYBACK", re.compile(r"BUY\s*BACK")),
    (
        "OTHER",
        re.compile(
            r"ANNUAL GENERAL|EXTRA ORDINARY|\bAGM\b|\bEGM\b|INTEREST|REDEMPTION|"
            r"SYMBOL CHANGE|NAME CHANGE|DISTRIBUTION|INCOME"
        ),
    ),
)


def _normal(purpose: str) -> str:
    return re.sub(r"\s+", " ", purpose.upper().strip())


def classify_purpose(purpose: str) -> Classified:
    """What NSE's free-text purpose means - or ``UNRECOGNISED``, never a guess."""
    text = _normal(purpose)
    if _PREFERENCE.search(text):
        return Classified(ActionKind.UNMODELLED, label="PREFERENCE SHARES")
    match = _FACE_VALUE.match(text)
    if match:
        old, new = Decimal(match[1]), Decimal(match[2])
        if old <= 0 or new <= 0 or old == new:
            return Classified(ActionKind.UNRECOGNISED, label=text[:_PURPOSE_SHOWN])
        kind = ActionKind.SPLIT if new < old else ActionKind.CONSOLIDATION
        # Face values new:old ARE share counts old:new: Rs 10 -> Rs 2 is one
        # share becoming five, 2:10, exactly - no division, nothing to round.
        return _plausible(kind, (new, old), text)
    match = _BONUS.match(text)
    if match:
        new_shares, held = Decimal(match[1]), Decimal(match[2])
        if new_shares <= 0 or held <= 0:
            return Classified(ActionKind.UNRECOGNISED, label=text[:_PURPOSE_SHOWN])
        return _plausible(
            ActionKind.BONUS, bonus_ratio(new_shares=new_shares, for_every_held=held), text
        )
    amount = _dividend(text)
    if amount is not None:
        return Classified(ActionKind.DIVIDEND, amount=amount)
    for label, pattern in _UNMODELLED:
        if pattern.search(text):
            return Classified(ActionKind.UNMODELLED, label=label)
    for label, pattern in _NO_PRICE_EFFECT:
        if pattern.search(text):
            return Classified(ActionKind.NO_PRICE_EFFECT, label=label)
    return Classified(ActionKind.UNRECOGNISED, label=text[:_PURPOSE_SHOWN])


def _plausible(kind: ActionKind, ratio: tuple[Decimal, Decimal], text: str) -> Classified:
    low, high = sorted(ratio)
    if high / low > MAX_RATIO:
        label = f"IMPLAUSIBLE RATIO {text}"[:_PURPOSE_SHOWN]
        return Classified(ActionKind.UNRECOGNISED, label=label)
    return Classified(kind, ratio=ratio)


def _dividend(text: str) -> Decimal | None:
    """The rupees per share of a dividend purpose - every part, summed - or
    ``None`` when any part does not read as one."""
    match = _DIV_PAIR.match(text)
    if match:
        total = Decimal(match[1]) + Decimal(match[2])
        return total if total > 0 else None
    amounts: list[Decimal] = []
    for part in re.split(r"\s*/\s*(?=[A-Z])", text):
        match = _DIV_PART.match(part)
        if match is None:
            return None
        amounts.append(Decimal(match[1]))
    total = sum(amounts, Decimal(0))
    return total if amounts and total > 0 else None


# ---------------------------------------------------------------------------
# Parsing one file
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ListedAction:
    """One ``bc`` row: an action NSE lists for one series of one security."""

    symbol: str
    series: str
    ex_date: dt.date | None
    record_date: dt.date | None
    purpose: str

    @property
    def tradingsymbol(self) -> str:
        return kite_tradingsymbol(self.symbol, self.series)


@dataclass(frozen=True, slots=True)
class BoardMeeting:
    """One ``bm`` record: a meeting intimated the day the file was written."""

    symbol: str
    meeting_date: dt.date
    purpose: str

    @property
    def results(self) -> bool:
        """Whether the board considers results: the purpose says so, in NSE's
        category ("Financial Results/...") or the company's own words."""
        return "RESULT" in self.purpose.upper()


@dataclass(frozen=True, slots=True)
class MarketCaps:
    """``mcap``: NSE's market capitalisation of each security at ``session``'s
    close, in rupees, by Kite tradingsymbol - every one above zero."""

    session: dt.date
    values: Mapping[str, Decimal]
    #: Securities NSE listed at zero: no market cap, so left unknown.
    unpriced: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # A frozen dataclass freezes the binding, not the dict (QA-SEC-32).
        object.__setattr__(self, "values", MappingProxyType(dict(self.values)))
        if any(value <= 0 for value in self.values.values()):
            raise ValueError("a market cap is above zero; zero is no market cap")


@dataclass(frozen=True, slots=True)
class MarketCapsRefused:
    """Why a file's ``mcap`` could not be used. It refuses market cap alone:
    the actions and earnings come from the other members."""

    reason: str


@dataclass(frozen=True, slots=True)
class PrFile:
    session: dt.date
    actions: tuple[ListedAction, ...]
    meetings: tuple[BoardMeeting, ...]
    market_caps: MarketCaps | MarketCapsRefused


def _member(archive: zipfile.ZipFile, name: str, session: dt.date) -> str:
    matches = [info for info in archive.infolist() if info.filename.lower() == name]
    if len(matches) != 1:
        raise _refuse(f"the {session} PR file has {len(matches)} member(s) named {name}, not one")
    info = matches[0]
    if info.file_size > MAX_MEMBER_BYTES:
        raise _refuse(f"{name} in the {session} PR file inflates past {MAX_MEMBER_BYTES} bytes")
    with archive.open(info) as handle:
        raw = handle.read(MAX_MEMBER_BYTES + 1)
    if len(raw) > MAX_MEMBER_BYTES:
        raise _refuse(f"{name} in the {session} PR file inflates past {MAX_MEMBER_BYTES} bytes")
    # NSE writes these in Latin-1 (company names with accented letters).
    return raw.decode("latin-1")


def _iso(text: str, *, what: str, line: int, session: dt.date) -> dt.date | None:
    if not text:
        return None
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise _refuse(f"bc line {line} of {session}: {what} {text[:16]!r} is not a date") from None


def _parse_bc(text: str, session: dt.date) -> tuple[ListedAction, ...]:
    try:
        table = csv_rows(text)
    except MalformedCsvError as exc:
        raise _refuse(f"bc of {session} is {exc}") from None
    while table and not table[-1]:
        table.pop()
    if not table or tuple(cell.strip() for cell in table[0]) != BC_HEADER:
        raise _refuse(f"bc of {session} does not begin with NSE's ten-column header")
    actions: list[ListedAction] = []
    for line, row in enumerate(table[1:], start=2):
        if len(row) != len(BC_HEADER):
            raise _refuse(f"bc line {line} of {session} has {len(row)} fields, not 10")
        cells = dict(zip(BC_HEADER, (cell.strip() for cell in row), strict=True))
        if cells["SERIES"] not in EQUITY_SERIES:
            continue
        try:
            _validate_symbol(cells["SYMBOL"])
        except ValueError:
            raise _refuse(
                f"bc line {line} of {session}: {cells['SYMBOL'][:24]!r} is not a symbol"
            ) from None
        actions.append(
            ListedAction(
                symbol=cells["SYMBOL"],
                series=cells["SERIES"],
                ex_date=_iso(cells["EX_DT"], what="EX_DT", line=line, session=session),
                record_date=_iso(cells["RECORD_DT"], what="RECORD_DT", line=line, session=session),
                purpose=cells["PURPOSE"],
            )
        )
    return tuple(actions)


def _meeting_date(text: str, *, line: int, session: dt.date) -> dt.date:
    day, month, year = text.split("-")
    number = _MONTHS.get(month.upper())
    try:
        if number is None:
            raise ValueError(month)
        return dt.date(int(year), number, int(day))
    except ValueError:
        raise _refuse(f"bm line {line} of {session}: {text!r} is not a date") from None


def _parse_bm(text: str, session: dt.date) -> tuple[BoardMeeting, ...]:
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines or " ".join(lines[0].split()) != BM_HEADER:
        raise _refuse(f"bm of {session} does not begin with NSE's header")
    records: list[list[Any]] = []
    for number, raw in enumerate(lines[1:], start=2):
        stripped = raw.strip()
        if not stripped:
            continue
        match = _BM_RECORD.match(stripped)
        if match is None:
            if not records:
                raise _refuse(f"bm line {number} of {session} continues no record")
            # A purpose runs over several lines; the next record starts with
            # a name, a symbol and two colons.
            records[-1][2] += " " + stripped
            continue
        try:
            _validate_symbol(match["symbol"])
        except ValueError:
            raise _refuse(
                f"bm line {number} of {session}: {match['symbol'][:24]!r} is not a symbol"
            ) from None
        when = _meeting_date(match["date"], line=number, session=session)
        records.append([match["symbol"], when, match["purpose"]])
    return tuple(BoardMeeting(symbol, when, purpose) for symbol, when, purpose in records)


def _mcap_cells(row: Sequence[str], *, line: int, session: dt.date) -> dict[str, str]:
    if len(row) != len(MCAP_HEADER):
        raise _refuse(f"mcap line {line} of {session} has {len(row)} fields, not 10")
    cells = dict(zip(MCAP_HEADER, (cell.strip() for cell in row), strict=True))
    when = _MCAP_DATE.fullmatch(cells["Trade Date"])
    number = _MONTHS.get(when["month"].upper()) if when else None
    try:
        if when is None or number is None:
            raise ValueError(cells["Trade Date"])
        dated = dt.date(int(when["year"]), number, int(when["day"]))
    except ValueError:
        raise _refuse(
            f"mcap line {line} of {session}: {cells['Trade Date'][:16]!r} is not a date"
        ) from None
    if dated != session:
        # Every row is the session the file is named for, or the file is not.
        raise _refuse(f"mcap line {line} of {session} is dated {dated}")
    return cells


def _rupees(text: str, *, line: int, session: dt.date) -> Decimal:
    if _RUPEES.fullmatch(text) is None:
        raise _refuse(f"mcap line {line} of {session}: {text[:24]!r} is not rupees to the paisa")
    return Decimal(text)


def _parse_mcap(text: str, session: dt.date) -> MarketCaps:
    try:
        table = csv_rows(text)
    except MalformedCsvError as exc:
        raise _refuse(f"mcap of {session} is {exc}") from None
    while table and not table[-1]:
        table.pop()
    if not table or tuple(cell.strip() for cell in table[0]) != MCAP_HEADER:
        raise _refuse(f"mcap of {session} does not begin with NSE's ten-column header")
    body = table[1:]
    first_total = len(body) - len(MCAP_TOTALS)
    if first_total < MIN_MARKET_CAP_ROWS:
        raise _refuse(
            f"mcap of {session} prices {max(first_total, 0)} securities, fewer than "
            f"{MIN_MARKET_CAP_ROWS}: not the whole list"
        )
    totals: dict[str, Decimal] = {}
    for offset, (name, row) in enumerate(zip(MCAP_TOTALS, body[first_total:], strict=True)):
        line = first_total + offset + 2
        cells = _mcap_cells(row, line=line, session=session)
        if cells["Symbol"] != name or cells["Series"]:
            raise _refuse(
                f"mcap of {session} does not end with NSE's Listed, Permitted and Total lines"
            )
        totals[name] = _rupees(cells["Market Cap(Rs.)"], line=line, session=session)
    values: dict[str, Decimal] = {}
    unpriced: list[str] = []
    seen: set[str] = set()
    sums = dict.fromkeys(MCAP_CATEGORIES, Decimal(0))
    counts = dict.fromkeys(MCAP_CATEGORIES, 0)
    for line, row in enumerate(body[:first_total], start=2):
        cells = _mcap_cells(row, line=line, session=session)
        try:
            _validate_symbol(cells["Symbol"])
        except ValueError:
            raise _refuse(
                f"mcap line {line} of {session}: {cells['Symbol'][:24]!r} is not a symbol"
            ) from None
        if _SERIES.fullmatch(cells["Series"]) is None:
            raise _refuse(f"mcap line {line} of {session}: {cells['Series'][:8]!r} is not a series")
        category = cells["Category"]
        if category not in MCAP_CATEGORIES:
            raise _refuse(
                f"mcap line {line} of {session}: {category[:16]!r} is not Listed or Permitted"
            )
        value = _rupees(cells["Market Cap(Rs.)"], line=line, session=session)
        name = kite_tradingsymbol(cells["Symbol"], cells["Series"])
        if name in seen:
            raise _refuse(f"mcap of {session} prices {name} twice")
        seen.add(name)
        sums[category] += value
        counts[category] += 1
        if value:
            values[name] = value
        else:
            unpriced.append(name)
    # A list that adds up to NSE's own totals is the whole list.
    for name, total, rows in (
        *((c, sums[c], counts[c]) for c in MCAP_CATEGORIES),
        ("Total", sum(sums.values(), Decimal(0)), first_total),
    ):
        if abs(totals[name] - total) > _ROUNDING_PER_ROW * (rows + 1):
            raise _refuse(
                f"mcap of {session}: the {name} rows add up to {total}, not NSE's {totals[name]}"
            )
    return MarketCaps(session=session, values=values, unpriced=tuple(unpriced))


def _caps_refused(exc: PrFileError) -> MarketCapsRefused:
    """The member's refusal, said as the market cap's: the file itself was
    not refused, and an operator reading "PR file refused" would look for
    missing actions that were written."""
    why = str(exc).removeprefix(_REFUSED)
    return MarketCapsRefused(one_safe_line(f"market cap refused: {why}"))


def _market_caps(member: str | PrFileError, session: dt.date) -> MarketCaps | MarketCapsRefused:
    if isinstance(member, PrFileError):
        return _caps_refused(member)
    try:
        return _parse_mcap(member, session)
    except PrFileError as exc:
        return _caps_refused(exc)


def parse_pr_file(raw: bytes, *, session: dt.date) -> PrFile:
    """The equity actions, board meetings and market caps of ``session``'s
    PR file, or :class:`PrFileError` for the whole file. A bad or missing
    ``mcap`` member refuses only the market caps (``MarketCapsRefused``)."""
    if len(raw) > MAX_FILE_BYTES:
        raise _refuse(f"the {session} PR file exceeds {MAX_FILE_BYTES} bytes")
    stamp = f"{session:%d%m%Y}"
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            bc = _member(archive, f"bc{stamp}.csv", session)
            bm = _member(archive, f"bm{stamp}.txt", session)
            try:
                mcap: str | PrFileError = _member(archive, f"mcap{stamp}.csv", session)
            except PrFileError as exc:
                mcap = exc
    except PrFileError:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, ValueError) as exc:
        # A CRC that does not match is BadZipFile on read: a cut or damaged
        # member is refused whole, never read as a shorter list - ``mcap``'s
        # too, since damage to one member says nothing good about the zip.
        raise _refuse(f"the {session} PR file is not a whole zip ({type(exc).__name__})") from None
    return PrFile(
        session=session,
        actions=_parse_bc(bc, session),
        meetings=_parse_bm(bm, session),
        market_caps=_market_caps(mcap, session),
    )


# ---------------------------------------------------------------------------
# What a trade date is owed
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DueAction:
    """An action to record for an instrument the master knows."""

    tradingsymbol: str
    ex_date: dt.date
    kind: ActionKind
    ratio: tuple[Decimal, Decimal] | None
    amount: Decimal | None


@dataclass(frozen=True, slots=True)
class Unrecorded:
    """An action gone ex by the trade date that is NOT recorded, and why."""

    tradingsymbol: str
    ex_date: dt.date | None
    kind: ActionKind
    label: str


@dataclass(frozen=True, slots=True)
class Due:
    record: tuple[DueAction, ...]
    unrecorded: tuple[Unrecorded, ...]
    #: Equity rows gone ex whose instrument the master does not hold.
    not_in_master: int


def actions_due(eve: PrFile, trade_date: dt.date, *, master: frozenset[str]) -> Due:
    """The actions to record before ``trade_date`` opens: every equity row of
    the eve file with an ex-date on or before it, classified.

    Two rows for one instrument, kind and ex-date are one row in the table
    (``uq_action``): two dividends with different purposes (an interim and a
    special, listed apart) are summed, and a row repeated word for word is
    counted once; two different ratios for one split are refused for that
    instrument and reported - never one picked.
    """
    merged: dict[tuple[str, ActionKind, dt.date], DueAction] = {}
    purposes: dict[tuple[str, ActionKind, dt.date], set[str]] = {}
    conflicting: set[tuple[str, ActionKind, dt.date]] = set()
    unrecorded: list[Unrecorded] = []
    absent = 0
    for action in eve.actions:
        if action.ex_date is not None and action.ex_date > trade_date:
            continue
        name = action.tradingsymbol
        if name not in master:
            absent += 1
            continue
        meaning = classify_purpose(action.purpose)
        if action.ex_date is None:
            # A consolidation NSE lists with no ex-date (CCAVENUE, Oct 2026;
            # MITTAL, Dec) changes the basis on a day nobody can name: it is
            # reported each day it is listed, never written.
            if meaning.kind not in (ActionKind.NO_PRICE_EFFECT, ActionKind.DIVIDEND):
                unrecorded.append(Unrecorded(name, None, meaning.kind, "NO EX-DATE"))
            continue
        if meaning.kind not in RECORDED:
            if meaning.kind is not ActionKind.NO_PRICE_EFFECT:
                unrecorded.append(Unrecorded(name, action.ex_date, meaning.kind, meaning.label))
            continue
        key = (name, meaning.kind, action.ex_date)
        due = DueAction(name, action.ex_date, meaning.kind, meaning.ratio, meaning.amount)
        held = merged.get(key)
        seen = purposes.setdefault(key, set())
        text = _normal(action.purpose)
        if held is None:
            merged[key] = due
        elif text in seen:
            continue
        elif meaning.kind is ActionKind.DIVIDEND:
            assert held.amount is not None and due.amount is not None
            merged[key] = DueAction(
                name, action.ex_date, meaning.kind, None, held.amount + due.amount
            )
        elif held.ratio != due.ratio:
            conflicting.add(key)
        seen.add(text)
    for key in sorted(conflicting):
        name, kind, ex_date = key
        del merged[key]
        unrecorded.append(Unrecorded(name, ex_date, kind, "TWO RATIOS FOR ONE EX-DATE"))
    return Due(
        record=tuple(merged[key] for key in sorted(merged)),
        unrecorded=tuple(unrecorded),
        not_in_master=absent,
    )


@dataclass(frozen=True, slots=True)
class EarningsWindow:
    """How many sessions around a results meeting a stock is flagged: the
    meeting's own session (when it is one), ``after`` sessions after it and
    ``before`` sessions before it."""

    before: int = 0
    after: int = 1

    def __post_init__(self) -> None:
        for name, value in (("before", self.before), ("after", self.after)):
            if not 0 <= value <= 5:
                raise ValueError(f"earnings window {name}={value} is outside 0..5 sessions")

    @classmethod
    def from_config(cls, hard_filters: Any) -> EarningsWindow:
        """``universe.hard_filters.earnings_sessions_before`` / ``_after``."""
        return cls(
            before=hard_filters.earnings_sessions_before,
            after=hard_filters.earnings_sessions_after,
        )


def in_window(
    meeting: dt.date, trade_date: dt.date, window: EarningsWindow, calendar: MarketCalendar
) -> bool:
    """Whether a results meeting on ``meeting`` flags ``trade_date``: it is the
    meeting's own session, one of the ``after`` sessions after it, or one of the
    ``before`` sessions before it. Sessions are counted only between the two
    dates, so a meeting in a year the calendar does not cover is asked about
    only when the window could reach T from it - and then the calendar refuses.
    """
    if meeting == trade_date:
        return True
    if meeting < trade_date:
        if window.after == 0:
            return False
        after = calendar.trading_days_between(meeting + dt.timedelta(days=1), trade_date)
        return len(after) <= window.after
    if window.before == 0:
        return False
    before = calendar.trading_days_between(trade_date, meeting - dt.timedelta(days=1))
    return len(before) <= window.before


def earnings_flags(
    meetings: Iterable[BoardMeeting],
    trade_date: dt.date,
    *,
    master: frozenset[str],
    window: EarningsWindow,
    calendar: MarketCalendar,
) -> tuple[dict[str, bool], frozenset[str], frozenset[str]]:
    """``has_earnings_today`` for every instrument in the master, the NSE
    symbols flagged, and the flagged symbols the master has no instrument for."""
    # Five sessions never span more than a fortnight of closures, so a
    # meeting further away cannot flag T and is not asked about.
    reach = dt.timedelta(days=7 * (max(window.before, window.after) + 2))
    flagged: set[str] = set()
    for meeting in meetings:
        if not meeting.results or abs(meeting.meeting_date - trade_date) > reach:
            continue
        if in_window(meeting.meeting_date, trade_date, window, calendar):
            flagged.add(meeting.symbol)
    names: set[str] = set()
    unknown: set[str] = set()
    for symbol in flagged:
        found = {kite_tradingsymbol(symbol, series) for series in EQUITY_SERIES} & master
        if not found:
            unknown.add(symbol)
        names |= found
    return {name: name in names for name in master}, frozenset(flagged), frozenset(unknown)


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


def fetch_pr_file(session: dt.date, *, opener: Opener = _open, timeout: float = 30.0) -> Fetched:
    """The PR file of ``session``. A 404 is :class:`PrFileMissingError`."""
    url = SOURCE.format(date=session.strftime("%d%m%y"))
    request = urllib.request.Request(  # noqa: S310 - fixed https URL
        url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept": "*/*"}
    )
    try:
        with opener(request, timeout) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                raise _refuse(f"NSE answered HTTP {status} for the {session} PR file")
            body: bytes = response.read(MAX_FILE_BYTES + 1)
            if len(body) > MAX_FILE_BYTES:
                raise _refuse(f"the response for {session} exceeds {MAX_FILE_BYTES} bytes")
            declared = response.headers.get("Content-Length")
            if declared is not None and (not declared.isdigit() or int(declared) != len(body)):
                raise _refuse(
                    f"NSE declared {declared[:12]!r} bytes for the {session} PR file and sent "
                    f"{len(body)}"
                )
            modified = _http_date(response.headers.get("Last-Modified"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise PrFileMissingError(f"NSE has no PR file for {session} (HTTP 404)") from None
        raise _refuse(f"NSE answered HTTP {exc.code} for the {session} PR file") from None
    except (OSError, http.client.HTTPException) as exc:
        # A failure while READING the body is a bare OSError or HTTPException
        # that urllib does not wrap (QA-E04-12).
        raise _refuse(f"the {session} PR file could not be fetched ({type(exc).__name__})") from exc
    return Fetched(body=body, last_modified=modified)


def _session_end(day: dt.date) -> dt.datetime:
    """The last moment anything executes on ``day``: the close, or that day's
    closing-auction end if later."""
    cas = cas_session_on(day)
    end = MARKET_CLOSE if cas is None else max(MARKET_CLOSE, cas.auction_end)
    return dt.datetime.combine(day, end, tzinfo=IST)


def check_written(last_modified: dt.datetime | None, *, session: dt.date, before: dt.date) -> None:
    """NSE must have written ``session``'s file after that session ended and
    before ``before`` opened."""
    if last_modified is None:
        raise _refuse(f"no Last-Modified is known for the {session} PR file")
    ended = _session_end(session)
    opens = dt.datetime.combine(before, MARKET_OPEN, tzinfo=IST)
    if not ended < last_modified < opens:
        written = last_modified.astimezone(IST).strftime("%Y-%m-%d %H:%M IST")
        raise _refuse(
            f"the {session} PR file was written {written}, outside {ended:%Y-%m-%d %H:%M} - "
            f"{opens:%Y-%m-%d %H:%M} IST"
        )


class PrArchive(RosterArchive):
    """The raw PR files under ``root/YYYY/``, written only once one has
    parsed, each with when NSE wrote it (``.written``: its Last-Modified), and
    an ``.absent`` marker for a closed day NSE wrote none for.

    One file serves many trade dates - the eve of one, in the earnings window
    of fifty - and whether it may is a question about each of them: NSE
    rewrote 1 Jun 2026's file at 15:48 IST on 2 Jun, after 2 Jun opened. So
    the archive keeps the time and every trade date judges it, online or
    offline; an archive of files accepted for SOME date would let an offline
    re-run of 2 Jun read a file written after it opened (SIT-015).
    """

    def path(self, day: dt.date) -> Path:
        return self._root / f"{day.year:04d}" / f"PR{day:%d%m%y}.zip"

    def written_path(self, day: dt.date) -> Path:
        return self.path(day).with_suffix(".written")

    def keep(self, day: dt.date, raw: bytes, *, written: dt.datetime) -> Path:
        """``day``'s file and when NSE wrote it - the time first, so the file
        is never on disk without one."""
        if written.tzinfo is None:
            raise ValueError("a written time must be timezone-aware")
        marker = self.written_path(day)
        marker.parent.mkdir(parents=True, exist_ok=True)
        partial = marker.with_name(marker.name + ".partial")
        partial.write_text(written.astimezone(dt.UTC).isoformat() + "\n", encoding="utf-8")
        os.replace(partial, marker)
        return self.write(day, raw)

    def written(self, day: dt.date) -> dt.datetime | None:
        """When NSE wrote the archived file, or ``None`` if that is not known."""
        marker = self.written_path(day)
        if not marker.is_file():
            return None
        try:
            value = dt.datetime.fromisoformat(marker.read_text(encoding="utf-8").strip())
        except ValueError:
            return None
        return value if value.tzinfo is not None else None


# ---------------------------------------------------------------------------
# One trade date, or a range of them
# ---------------------------------------------------------------------------


class EventStore(Protocol):
    """Where the day's facts go (``RepositoryEventStore`` over the real tables)."""

    async def active_symbols(self) -> frozenset[str]: ...

    async def record_actions(self, actions: Sequence[DueAction], *, source: str) -> int: ...

    async def write_earnings(self, trade_date: dt.date, flags: Mapping[str, bool]) -> int: ...

    async def write_market_caps(self, trade_date: dt.date, caps: Mapping[str, Decimal]) -> int: ...


@dataclass(frozen=True)
class CorporateEventsResult:
    trade_date: dt.date
    #: The corporate actions: STORED when the eve file was read and its due
    #: actions written.
    actions: SyncOutcome
    #: ``has_earnings_today``: STORED only from a complete window.
    earnings: SyncOutcome
    detail: str = ""
    #: The session whose file was the eve file.
    eve: dt.date | None = None
    recorded: int = 0
    #: Actions gone ex that are not recorded, as "SYMBOL KIND label".
    unrecorded: tuple[str, ...] = ()
    not_in_master: int = 0
    #: Instruments written for the earnings flag, and how many of them true.
    written: int = 0
    flagged: int = 0
    #: Flagged NSE symbols the master has no instrument for.
    unknown: tuple[str, ...] = ()
    #: Files read for the earnings window, and requests sent to NSE for this
    #: trade date (404s included, the eve's too).
    files_read: int = 0
    fetched: int = 0
    #: ``market_cap_rs`` (E04-S12): STORED when the eve file's ``mcap`` was
    #: whole and written; its own detail, since it fails alone.
    market_cap: SyncOutcome = SyncOutcome.MISSING
    market_cap_detail: str = ""
    #: Active instruments written with a market cap.
    capped: int = 0


@dataclass
class CorporateEventsReport:
    results: list[CorporateEventsResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Every trade date's actions, earnings flags and market caps written."""
        good = (SyncOutcome.STORED, SyncOutcome.NOT_A_TRADING_DAY)
        return all(
            r.actions in good and r.earnings in good and r.market_cap in good for r in self.results
        )


class _WindowIncompleteError(Exception):
    def __init__(self, outcome: SyncOutcome, detail: str) -> None:
        super().__init__(detail)
        self.outcome = outcome
        self.detail = detail


class CorporateEventSync:
    """Fetches (politely), checks, parses and archives the PR files, and
    writes each trade date's due actions and earnings flags."""

    def __init__(
        self,
        *,
        calendar: MarketCalendar,
        archive: PrArchive,
        store: EventStore,
        window: EarningsWindow,
        fetch: Callable[[dt.date], Fetched] = fetch_pr_file,
        offline: bool = False,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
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
        self._window = window
        self._fetch = fetch
        self._offline = offline
        self._now = now
        self._interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._last_fetch: float | None = None
        #: Requests sent to NSE, 404s included - what ``fetched`` reports.
        self._requests = 0
        #: Parsed files by session with when NSE wrote each, so a range reads
        #: each one once - and judges its time for every trade date.
        self._parsed: dict[dt.date, tuple[PrFile, dt.datetime | None]] = {}

    async def _polite_fetch(self, day: dt.date) -> Fetched:
        if self._last_fetch is not None:
            wait = self._interval - (self._clock() - self._last_fetch)
            if wait > 0:
                await self._sleep(wait)
        try:
            return await asyncio.to_thread(self._fetch, day)
        finally:
            self._requests += 1
            self._last_fetch = self._clock()

    async def _file(self, day: dt.date, trade_date: dt.date) -> PrFile | None:
        """``day``'s file, or ``None`` when NSE wrote none for a closed day.
        Raises :class:`_WindowIncompleteError`.

        Whether ``trade_date`` may read it is judged here every time - fetched,
        archived or already parsed - by when NSE wrote it (SIT-015)."""
        held = self._parsed.get(day)
        if held is None:
            held = await self._load(day)
            if held is None:
                return None
        parsed, written = held
        try:
            check_written(written, session=day, before=trade_date)
        except PrFileError as exc:
            raise _WindowIncompleteError(SyncOutcome.REFUSED, str(exc)) from None
        return parsed

    async def _load(self, day: dt.date) -> tuple[PrFile, dt.datetime | None] | None:
        """``day``'s file parsed, with when NSE wrote it - from the archive, or
        fetched and archived; ``None`` for a closed day NSE wrote none for."""
        session = self._calendar.is_trading_day(day)
        raw = self._archive.read(day)
        written = self._archive.written(day)
        fetched = False
        if raw is None:
            if not session and self._archive.is_absent(day):
                return None
            if self._offline:
                raise _WindowIncompleteError(
                    SyncOutcome.MISSING,
                    f"the archive has no PR file for {day}"
                    + ("" if session else " and does not record that NSE wrote none")
                    + " (offline run)",
                )
            try:
                got = await self._polite_fetch(day)
            except PrFileMissingError as exc:
                if session:
                    raise _WindowIncompleteError(SyncOutcome.MISSING, str(exc)) from None
                asked = self._now()
                over = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0), tzinfo=IST)
                if asked < over:
                    raise _WindowIncompleteError(
                        SyncOutcome.MISSING,
                        f"NSE has no PR file for {day} yet and that day is not over",
                    ) from None
                self._archive.mark_absent(day, at=asked)
                return None
            except PrFileError as exc:
                raise _WindowIncompleteError(SyncOutcome.REFUSED, str(exc)) from None
            raw, written, fetched = got.body, got.last_modified, True
        try:
            parsed = parse_pr_file(raw, session=day)
        except PrFileError as exc:
            raise _WindowIncompleteError(SyncOutcome.REFUSED, str(exc)) from None
        if fetched and written is not None:
            # Kept even if THIS trade date may not read it: a later one may.
            self._archive.keep(day, raw, written=written)
        if not session:
            log.warning("NSE wrote a PR file for %s, a day the calendar has no session on", day)
        self._parsed[day] = (parsed, written)
        return parsed, written

    async def _window_files(self, trade_date: dt.date) -> dict[dt.date, PrFile]:
        """Every file NSE wrote in the ``LOOKBACK_DAYS`` before ``trade_date``."""
        files: dict[dt.date, PrFile] = {}
        first = trade_date - dt.timedelta(days=LOOKBACK_DAYS)
        try:
            # Every day of the window must be one the calendar can judge, or
            # a 404 on it means nothing - refused before anything is fetched.
            self._calendar.is_trading_day(first)
        except HolidayDataError:
            raise _WindowIncompleteError(
                SyncOutcome.REFUSED,
                f"the {LOOKBACK_DAYS}-day earnings window of {trade_date} reaches {first}, in a "
                f"year the holiday calendar does not cover, so which days NSE held is unknown",
            ) from None
        # Newest first: the eve file decides the actions even if an older
        # day of the window turns out missing.
        day = trade_date - dt.timedelta(days=1)
        while day >= first:
            parsed = await self._file(day, trade_date)
            if parsed is not None:
                files[day] = parsed
            day -= dt.timedelta(days=1)
        return files

    async def _eve(self, trade_date: dt.date) -> PrFile:
        """The last file NSE wrote before ``trade_date`` opened."""
        regular = self._calendar.previous_trading_day(trade_date)
        day = trade_date - dt.timedelta(days=1)
        while day >= regular:
            parsed = await self._file(day, trade_date)
            if parsed is not None:
                return parsed
            day -= dt.timedelta(days=1)
        # A session's file is never an absence (``_file`` refuses one it lacks),
        # so the loop returns or raises by ``regular``.
        raise AssertionError("unreachable: a session has no absence")  # pragma: no cover

    async def _write_market_caps(
        self, trade_date: dt.date, eve: PrFile, master: frozenset[str]
    ) -> tuple[SyncOutcome, int, str]:
        """T's market caps from the eve file's ``mcap``: every active
        instrument it prices; the rest stay unknown."""
        caps = eve.market_caps
        if isinstance(caps, MarketCapsRefused):
            return SyncOutcome.REFUSED, 0, caps.reason
        values = {name: value for name, value in caps.values.items() if name in master}
        if not values:
            return (
                SyncOutcome.REFUSED,
                0,
                f"the {caps.session} market caps price none of the {len(master)} active "
                f"instruments",
            )
        zero = sorted(name for name in caps.unpriced if name in master)
        if zero:
            log.warning(
                "NSE priced %d active instrument(s) at zero on %s; their market cap for %s "
                "stays unknown: %s",
                len(zero),
                caps.session,
                trade_date,
                ", ".join(zero[:8]),
            )
        return SyncOutcome.STORED, await self._store.write_market_caps(trade_date, values), ""

    async def sync_day(
        self, trade_date: dt.date, *, master: frozenset[str] | None = None
    ) -> CorporateEventsResult:
        """Trade date T's due actions, earnings flags and market caps. Never
        raises for a bad or missing file - the result says what happened, and a
        part that is not STORED wrote nothing. Raises ``HolidayDataError`` when
        the eve file's session is in a year the calendar does not cover; a
        window that reaches one refuses the earnings flags alone, and a bad
        ``mcap`` member refuses the market caps alone."""
        if not self._calendar.is_trading_day(trade_date):
            return CorporateEventsResult(
                trade_date,
                SyncOutcome.NOT_A_TRADING_DAY,
                SyncOutcome.NOT_A_TRADING_DAY,
                market_cap=SyncOutcome.NOT_A_TRADING_DAY,
            )
        requests = self._requests
        symbols = master if master is not None else await self._store.active_symbols()
        if not symbols:
            detail = "the instrument master is empty, so there is nothing to write"
            return CorporateEventsResult(
                trade_date,
                SyncOutcome.REFUSED,
                SyncOutcome.REFUSED,
                detail,
                market_cap=SyncOutcome.REFUSED,
                market_cap_detail=detail,
            )
        # The corporate actions and market caps need only the eve file.
        try:
            eve = await self._eve(trade_date)
        except _WindowIncompleteError as exc:
            return CorporateEventsResult(
                trade_date,
                exc.outcome,
                exc.outcome,
                exc.detail,
                fetched=self._requests - requests,
                market_cap=exc.outcome,
                market_cap_detail=exc.detail,
            )
        due = actions_due(eve, trade_date, master=symbols)
        recorded = await self._store.record_actions(
            due.record, source=f"nse:PR{eve.session:%d%m%y}"
        )
        unrecorded = tuple(
            one_safe_line(f"{u.tradingsymbol} {u.kind.value} {u.label} ex {u.ex_date}")
            for u in due.unrecorded
        )
        # Bounded: a garbled file must not bury the log. The result, and the
        # command's output, list every one.
        for line in unrecorded[:MAX_UNRECORDED_LOGGED]:
            log.warning("corporate action gone ex by %s and not recorded: %s", trade_date, line)
        if len(unrecorded) > MAX_UNRECORDED_LOGGED:
            log.warning(
                "... and %d more corporate actions gone ex by %s and not recorded",
                len(unrecorded) - MAX_UNRECORDED_LOGGED,
                trade_date,
            )
        market_cap, capped, market_cap_detail = await self._write_market_caps(
            trade_date, eve, symbols
        )
        actions_done = CorporateEventsResult(
            trade_date,
            SyncOutcome.STORED,
            SyncOutcome.MISSING,
            eve=eve.session,
            recorded=recorded,
            unrecorded=unrecorded,
            not_in_master=due.not_in_master,
            market_cap=market_cap,
            market_cap_detail=market_cap_detail,
            capped=capped,
        )
        try:
            window = await self._window_files(trade_date)
        except _WindowIncompleteError as exc:
            return replace(
                actions_done,
                earnings=exc.outcome,
                detail=exc.detail,
                fetched=self._requests - requests,
            )
        meetings = [m for f in window.values() for m in f.meetings]
        flags, _symbols, unknown = earnings_flags(
            meetings, trade_date, master=symbols, window=self._window, calendar=self._calendar
        )
        if unknown:
            log.warning(
                "results meetings for %s name %d symbol(s) the master has no instrument for: %s",
                trade_date,
                len(unknown),
                ", ".join(sorted(unknown)[:8]),
            )
        written = await self._store.write_earnings(trade_date, flags)
        return replace(
            actions_done,
            earnings=SyncOutcome.STORED,
            written=written,
            flagged=sum(flags.values()),
            unknown=tuple(sorted(unknown)),
            files_read=len(window),
            fetched=self._requests - requests,
        )

    async def backfill(
        self,
        start: dt.date,
        end: dt.date,
        *,
        progress: Callable[[CorporateEventsResult], object] | None = None,
    ) -> CorporateEventsReport:
        """Every trading day in ``[start, end]``, oldest first, so each
        action is recorded on its own eve. Resumable: archived files are read
        from disk, and a written day is rewritten to the same values."""
        days = self._calendar.trading_days_between(start, end)
        master = await self._store.active_symbols()
        report = CorporateEventsReport()
        for day in days:
            result = await self.sync_day(day, master=master)
            report.results.append(result)
            for part, outcome, detail in (
                ("actions", result.actions, result.detail),
                ("earnings", result.earnings, result.detail),
                ("market cap", result.market_cap, result.market_cap_detail),
            ):
                if outcome not in (SyncOutcome.STORED, SyncOutcome.NOT_A_TRADING_DAY):
                    log.error("corporate events %s (%s): %s - %s", day, part, outcome.value, detail)
            if progress is not None:
                progress(result)
            # Keep only what a later day's window can still reach.
            horizon = day - dt.timedelta(days=LOOKBACK_DAYS)
            for old in [d for d in self._parsed if d < horizon]:
                del self._parsed[old]
        return report


class RepositoryEventStore:
    """:class:`EventStore` over the real tables: one transaction per write."""

    def __init__(self, factory: Any) -> None:
        self._factory = factory

    async def active_symbols(self) -> frozenset[str]:
        from algotrader.common.db.engine import read_only
        from algotrader.common.db.repositories import InstrumentRepository

        async with read_only(self._factory) as session:
            return await InstrumentRepository(session).active_symbols()

    async def record_actions(self, actions: Sequence[DueAction], *, source: str) -> int:
        """Upsert the actions and recompute the factors of every symbol they
        touch, in ONE transaction: a factor never lags the row it comes from."""
        from algotrader.common.db.corporate_actions import CorporateActionRepository
        from algotrader.common.db.engine import unit_of_work
        from algotrader.common.db.repositories import InstrumentRepository

        if not actions:
            return 0
        async with unit_of_work(self._factory) as session:
            instruments = InstrumentRepository(session)
            await instruments.refresh_cache()
            rows: list[dict[str, Any]] = []
            touched: set[int] = set()
            for action in actions:
                symbol_id = await instruments.symbol_id(action.tradingsymbol)
                touched.add(symbol_id)
                rows.append(_row(action, symbol_id, source))
            repository = CorporateActionRepository(session)
            await repository.upsert(rows)
            await repository.recompute_all(sorted(touched))
            return len(rows)

    async def write_earnings(self, trade_date: dt.date, flags: Mapping[str, bool]) -> int:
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
                    "has_earnings_today": flagged,
                }
                for name, flagged in sorted(flags.items())
            ]
            return await DailyStatusRepository(session, instruments).upsert(records)

    async def write_market_caps(self, trade_date: dt.date, caps: Mapping[str, Decimal]) -> int:
        """``market_cap_rs`` for each instrument in ``caps`` - and no other
        column, and no other instrument: one NSE did not price stays NULL."""
        from algotrader.common.db.engine import unit_of_work
        from algotrader.common.db.repositories import DailyStatusRepository, InstrumentRepository

        if not caps:
            return 0
        async with unit_of_work(self._factory) as session:
            instruments = InstrumentRepository(session)
            await instruments.refresh_cache()
            records = [
                {
                    "symbol_id": await instruments.symbol_id(name),
                    "trade_date": trade_date,
                    "market_cap_rs": value,
                }
                for name, value in sorted(caps.items())
            ]
            return await DailyStatusRepository(session, instruments).upsert(records)


def _row(action: DueAction, symbol_id: int, source: str) -> dict[str, Any]:
    kind = CorporateActionType(action.kind.value)
    row: dict[str, Any] = {
        "symbol_id": symbol_id,
        "action_type": kind,
        "ex_date": action.ex_date,
        "ratio_from": None,
        "ratio_to": None,
        "dividend_amount": None,
        "source": source,
    }
    if action.ratio is not None:
        low, high = action.ratio
        try:
            check_ratio(kind, low, high)
        except AdjustmentError as exc:
            raise ValueError(one_safe_line(f"{action.tradingsymbol}: {exc}")) from None
        row["ratio_from"], row["ratio_to"] = low, high
    else:
        row["dividend_amount"] = action.amount
    return row
