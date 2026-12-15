"""Stored daily bars, checked against the calendar, the exchange's record and its bands (E03-S04).

A wrong bar does not raise. A lost session, a price changed after it was
stored, a split nobody recorded: each leaves a plausible series that the
pre-market analysis, the daily correlations (E15-S14) and every backtest read
as fact. This reads the store back after every sync and says what it finds.

## The design record

**The decision.** One pass over the trading sessions in a range, a session at
a time, asking five things of the ``1d`` bars:

1. *Coverage* - every session the calendar lists has bars, and no bar sits on
   a day the calendar does not trade or anywhere but its session's 09:15 IST
   open.
2. *The exchange's record* - each session's bars equal what a re-sync from
   the archived bhavcopy would store now: no price, volume, trade count or
   VWAP changed, no bar missing for an instrument the master holds active,
   none the exchange did not record. A session whose file is not archived is
   reported unverified, never passed.
3. *The guarantees* - the CHECK constraints that make an incoherent bar
   unstorable are present and validated. Only if one is not is the range
   scanned for bars that break it.
4. *Volume* - no bar that is not synthetic has zero volume. The bhavcopy
   lists only securities that traded (not one zero-volume row of 762,370 in
   2026), so the sync never writes one.
5. *Continuity* - on the ADJUSTED series, as analysis reads it, no close moves
   further than the exchange allowed unless a recorded corporate action
   explains it. A security with a fixed band can close at most that band, and
   one tick, from the previous close each session. A security with none (stocks
   with derivatives, ETFs) is held to a bound no ordinary 2026 session
   reached. A recorded split, bonus or consolidation must be carried by the
   stored factors. A recorded dividend or rights issue, which the factors do
   not adjust for, explains a shift.

**The alternatives rejected.**

* *A statistical outlier test* (returns beyond k deviations). It flags every
  results day and misses a corruption inside the noise, and a report that
  cries wolf every morning stops being read (the story's build concern). The
  exchange publishes the limits; read them.
* *Scanning every row for incoherent OHLC.* The database refuses one
  (``ck_ohlcv_ohlc_coherent``). Verifying the guarantee is one query; a scan
  that can never find anything proves nothing.
* *Judging a step from the stored previous close alone.* The store skips the
  sessions the calendar does not trade (1 Feb 2026, the Budget; 8 Nov,
  Muhurat), so the step after one spans two sessions. NSE's previous close
  (``PrvsClsgPric``) equals the stored close on every other consecutive step
  of 2026 and differs exactly across such a session, so it marks the step as
  two sessions.
* *NSE's previous close as a corporate-action signal.* It is the RAW close on
  an ex-date - MCX's 1:5 split on 2 Jan 2026 shows 10,989.00 beside a 2,216
  close - so it says nothing an action did.
* *Highs and lows against the band.* ETFs printed lows 24% under a 20% band
  while closing inside it (GOLDBEES, 4 Mar 2026). Those prints are the
  exchange's record, which the source check already holds the store to. A
  corporate action moves the whole level, close included.
* *A band check without a tick of slack.* Below about Rs 0.50 one tick is more
  than a 2% band (FEL-BZ at 0.45), and NSE always allows a tick: hundreds of
  penny steps in 2026 break a band that cannot be smaller than a tick.

**The failure it prevents.** A session lost by a failed sync; a stored price
changed after the fact; one instrument's bar lost while its neighbours'
landed; an unrecorded split read by every indicator as a crash; factors that
no longer match the actions they were derived from.

**What would make this wrong.** NSE flexing a fixed band intraday - silver
ETFs closed 0.2pp beyond theirs on 30 Jan 2026, months before NSE gave ETFs no
band at all; a real move beyond 25% in a stock with no fixed band (POLICYBZR
fell 36% on 24 Sep 2026 with no corporate action: it is reported, and a person
confirms it); a corporate action smaller than the band (a 1:10 bonus is a 9%
move), which price alone cannot see - E04-S06's feed is the remedy; an
archive that was pruned - those sessions are reported unverified.

## What is deliberately not here

* **Intraday bars.** Nothing stores them yet, and whether a missing minute is
  a lost bar or a minute in which nothing traded depends on the source, so it
  belongs to the backfill that will write them (E03-S03).
* **Acting on the report.** The 05:30 data sync (E11-S02) fails on an error,
  or on a session it could not compare with NSE's file, and names the
  level-shifted stocks for the universe stage (E11-S03). This says what it
  found, and the command exits non-zero on an error.
* **Recording the actions** that explain a shift - E04-S06's feed.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final, Protocol

from algotrader.common.calendar import IST, HolidayDataError, MarketCalendar
from algotrader.common.db.corporate_actions import AdjustmentError, factors_for, ist_midnight
from algotrader.common.enums import CorporateActionType, Timeframe
from algotrader.common.models.market import Bar
from algotrader.common.text import escape_controls, one_safe_line
from algotrader.premarket.bhavcopy import (
    BhavcopyArchive,
    BhavcopyError,
    BhavcopyRow,
    parse_bhavcopy,
    to_daily_bars,
)
from algotrader.premarket.surveillance import ROLLING_SERIES, TRADE_FOR_TRADE_SERIES

log = logging.getLogger(__name__)

__all__ = [
    "GUARANTEES",
    "MAX_EXAMPLES",
    "NO_BAND_DOWN",
    "NO_BAND_UP",
    "SEVERITY",
    "Band",
    "BarQualityStore",
    "BarQualityValidator",
    "Finding",
    "InstrumentFacts",
    "Kind",
    "QualityReport",
    "RecordedAction",
    "RepositoryQualityStore",
    "Severity",
    "Step",
    "StoredBar",
]

#: The timeframe this validates. Intraday bars have no writer yet (E03-S03).
TIMEFRAME: Final = Timeframe.D1

#: The bound for a close with no fixed band to judge it by - a security NSE
#: gives "No Band", or a day whose band was not reported: more than 25% below
#: the previous close, or 33.3% above it (the same distance in log terms,
#: ln 4/3, so a fall and its recovery are judged alike). In 2026 the largest
#: such move without a corporate action was POLICYBZR's -36% (24 Sep; reported)
#: and the next APLAPOLLO's -21.3%; the smallest action was TRENT's 1:2 bonus,
#: -33%. Below it, a 1:3 bonus cannot be told from a big day by price alone.
NO_BAND_DOWN: Final = Decimal(3) / Decimal(4)
NO_BAND_UP: Final = Decimal(4) / Decimal(3)

#: How many findings of each kind a report keeps to show; the counts are exact.
MAX_EXAMPLES: Final = 50

#: Stored factors are NUMERIC(18,10): a 1:3 split's 1/3 is kept to ten places,
#: so a ratio of two of them agrees with the exact ratio to about 1e-10.
FACTOR_TOLERANCE: Final = Decimal("1e-8")

#: The CHECK constraints on ``ohlcv`` that make an incoherent bar unstorable,
#: by the names the migrations gave them. A test holds this to the model.
GUARANTEES: Final = (
    "ck_ohlcv_ohlc_coherent",
    "ck_ohlcv_prices_positive",
    "ck_ohlcv_trade_count_non_negative",
    "ck_ohlcv_volume_non_negative",
)

#: The fields a stored bar must share with the exchange's row.
_FIELDS: Final = ("open", "high", "low", "close", "volume", "trade_count", "vwap")

#: NSE's equity series (its legend: EQ and SM roll, the rest trade for trade).
#: A security in another series with no band reported - a bond (N0, NX, AK
#: ...), whose thin trades moved 30-40% in a session four times in 2026 - is
#: not judged: the bound is for equities, and NSE's band list does not cover it.
EQUITY_SERIES: Final = ROLLING_SERIES | TRADE_FOR_TRADE_SERIES

#: NSE's equity tick by price (NSE/CMTR/67133, from 15 Apr 2025; the upper
#: bound of each tier and its tick, ``tests/doubles.py`` holds the same table).
#: Used ONLY to size the slack for a close judged against a band - the tick
#: that applied then, which a stock whose price has since fallen a tier no
#: longer shows in the master (a 1,280 close at its 5% circuit sat 0.0475
#: above close x 1.05, inside its 0.10 tick, on 1 Jun 2026). An order's tick
#: comes from the broker's dump and from nothing else (audit NR-006).
_TICK_TIERS: Final = (
    (Decimal("250"), Decimal("0.01")),  # below 250: the bound is exclusive
    (Decimal("1000"), Decimal("0.05")),
    (Decimal("5000"), Decimal("0.10")),
    (Decimal("10000"), Decimal("0.50")),
    (Decimal("20000"), Decimal("1")),
)
_TOP_TICK: Final = Decimal("5")


def _schedule_tick(price: Decimal) -> Decimal:
    (below, lowest), *rest = _TICK_TIERS
    if price < below:
        return lowest
    for upper, tick in rest:
        if price <= upper:
            return tick
    return _TOP_TICK


class Severity(StrEnum):
    #: The store disagrees with the calendar or with the exchange's own record.
    ERROR = "ERROR"
    #: Neither provably wrong nor provably right: a session that cannot be
    #: checked, or an adjusted series that moves where nothing recorded explains.
    WARNING = "WARNING"
    #: Counted, so the report shows it was seen.
    INFO = "INFO"


class Kind(StrEnum):
    MISSING_SESSION = "MISSING_SESSION"
    OFF_CALENDAR = "OFF_CALENDAR"
    MISALIGNED = "MISALIGNED"
    SOURCE_MISMATCH = "SOURCE_MISMATCH"
    SOURCE_MISSING = "SOURCE_MISSING"
    SOURCE_EXTRA = "SOURCE_EXTRA"
    ARCHIVE_REFUSED = "ARCHIVE_REFUSED"
    GUARANTEE_MISSING = "GUARANTEE_MISSING"
    INCOHERENT_BAR = "INCOHERENT_BAR"
    ZERO_VOLUME = "ZERO_VOLUME"
    FACTOR_MISMATCH = "FACTOR_MISMATCH"
    UNVERIFIED_SESSION = "UNVERIFIED_SESSION"
    LEVEL_SHIFT = "LEVEL_SHIFT"
    EXPLAINED_SHIFT = "EXPLAINED_SHIFT"


SEVERITY: Final[Mapping[Kind, Severity]] = MappingProxyType(
    {
        Kind.MISSING_SESSION: Severity.ERROR,
        Kind.OFF_CALENDAR: Severity.ERROR,
        Kind.MISALIGNED: Severity.ERROR,
        Kind.SOURCE_MISMATCH: Severity.ERROR,
        Kind.SOURCE_MISSING: Severity.ERROR,
        Kind.SOURCE_EXTRA: Severity.ERROR,
        # The archive is written only once a file has parsed; one that no
        # longer parses changed on disk.
        Kind.ARCHIVE_REFUSED: Severity.ERROR,
        Kind.GUARANTEE_MISSING: Severity.ERROR,
        Kind.INCOHERENT_BAR: Severity.ERROR,
        Kind.ZERO_VOLUME: Severity.ERROR,
        # The factors are derived from corporate_action and from nothing else
        # (BR-19); a ratio the recorded actions do not imply is the store
        # disagreeing with itself.
        Kind.FACTOR_MISMATCH: Severity.ERROR,
        Kind.UNVERIFIED_SESSION: Severity.WARNING,
        # The store matches the exchange; what is missing is the action that
        # would explain the move - until E04-S06 records them, every split.
        Kind.LEVEL_SHIFT: Severity.WARNING,
        Kind.EXPLAINED_SHIFT: Severity.INFO,
    }
)
if set(SEVERITY) != set(Kind):  # pragma: no cover - a kind added without a severity
    raise RuntimeError(f"no severity for {sorted(set(Kind) - set(SEVERITY))}")


class Step(StrEnum):
    """What happened to each step from one stored bar of an instrument to its next."""

    CONSECUTIVE = "judged: from the previous session"
    ACROSS_A_GAP = "judged: across a gap in which it traded nowhere on NSE"
    FIRST = "first bar: nothing before it to compare"
    NOT_EQUITY = "not judged: no band reported, and not an equity series (a bond, a fund unit)"
    NOT_COVERED = "not judged: a gap the archived files do not cover"
    TRADED_ELSEWHERE = "not judged: it traded in the gap (another series, or a bar the store lacks)"


# ---------------------------------------------------------------------------
# What the store holds, as the validator reads it
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StoredBar:
    symbol: str
    ts: dt.datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    trade_count: int | None
    vwap: Decimal | None
    #: ``price_adj_factor``: adjusted price = raw * this (BR-15).
    price_factor: Decimal
    synthetic: bool = False

    @property
    def day(self) -> dt.date:
        return self.ts.astimezone(IST).date()


@dataclass(frozen=True, slots=True)
class Band:
    """NSE's band for a security on a day (E04-S04)."""

    #: True: a fixed band of ``pct`` percent. False: none ("No Band").
    #: None: not reported for the day.
    fixed: bool | None
    pct: Decimal | None


@dataclass(frozen=True, slots=True)
class InstrumentFacts:
    active: bool
    #: Today's tick. A band narrower than a tick still allows a tick.
    tick: Decimal


@dataclass(frozen=True, slots=True)
class RecordedAction:
    symbol: str
    action_type: CorporateActionType
    ex_date: dt.date
    ratio_from: Decimal | None = None
    ratio_to: Decimal | None = None
    dividend_amount: Decimal | None = None

    @property
    def price_ratio(self) -> Decimal:
        """What this action multiplies every earlier price by - derived by
        ``factors_for``, the function ``recompute_factors`` uses, so the two
        cannot disagree about what an action means."""
        return factors_for(
            self.action_type,
            ratio_from=self.ratio_from,
            ratio_to=self.ratio_to,
            dividend_amount=self.dividend_amount,
        ).price

    def describe(self) -> str:
        if self.ratio_from is not None and self.ratio_to is not None:
            what = f"{self.action_type.value} {_plain(self.ratio_from)}:{_plain(self.ratio_to)}"
        elif self.dividend_amount is not None:
            what = f"{self.action_type.value} {_plain(self.dividend_amount)}"
        else:
            what = self.action_type.value
        return f"{what} on {self.ex_date}"


def _plain(value: Decimal) -> str:
    """``20`` for ``Decimal('20.00000')`` - ``normalize()`` alone gives ``2E+1``."""
    return f"{value.normalize():f}"


class BarQualityStore(Protocol):
    """What the validator reads (``RepositoryQualityStore`` over the real tables)."""

    async def instruments(self) -> Mapping[str, InstrumentFacts]: ...

    async def guarantees(self) -> Mapping[str, bool]:
        """Each CHECK constraint on ``ohlcv`` by name: True when validated."""
        ...

    async def bar_days(self, start: dt.date, end: dt.date) -> Mapping[dt.date, int]:
        """How many daily bars fall on each IST date in ``[start, end]``."""
        ...

    async def bars_on(self, day: dt.date) -> Sequence[StoredBar]:
        """Every daily bar whose timestamp falls on ``day`` in IST."""
        ...

    async def last_bars_before(self, day: dt.date) -> Sequence[StoredBar]:
        """Each instrument's last daily bar before ``day`` (IST)."""
        ...

    async def bands_on(self, day: dt.date) -> Mapping[str, Band]: ...

    async def actions(self, after: dt.date, through: dt.date) -> Sequence[RecordedAction]:
        """Recorded corporate actions with an ex-date in ``(after, through]``."""
        ...

    async def incoherent_bars(
        self, start: dt.date, end: dt.date, limit: int
    ) -> tuple[int, Sequence[StoredBar]]:
        """Daily bars in ``[start, end]`` that break a guarantee: how many, and
        the first ``limit``. Asked only when a guarantee is missing."""
        ...


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Finding:
    kind: Kind
    day: dt.date | None
    symbol: str | None
    #: One line, control characters escaped, bounded (``one_safe_line``): it
    #: carries symbols and figures read from a file off the internet.
    detail: str

    @property
    def severity(self) -> Severity:
        return SEVERITY[self.kind]

    def __str__(self) -> str:
        where = " ".join(p for p in (str(self.day or ""), self.symbol or "") if p)
        return f"{where}: {self.detail}" if where else self.detail


def _finding(kind: Kind, day: dt.date | None, symbol: str | None, detail: str) -> Finding:
    safe = escape_controls(symbol)[:64] if symbol is not None else None
    return Finding(kind, day, safe, one_safe_line(detail))


@dataclass
class QualityReport:
    start: dt.date
    end: dt.date
    sessions: int = 0
    bars: int = 0
    #: Sessions whose bars were checked against an archived bhavcopy.
    verified: int = 0
    counts: Counter[Kind] = field(default_factory=Counter)
    examples: dict[Kind, list[Finding]] = field(default_factory=dict)
    steps: Counter[Step] = field(default_factory=Counter)
    #: Bars an archived file records for an instrument the master no longer
    #: holds active: the sync stores active instruments only, so none is due.
    inactive: int = 0
    keep: int = MAX_EXAMPLES

    def add(self, finding: Finding) -> None:
        self.counts[finding.kind] += 1
        kept = self.examples.setdefault(finding.kind, [])
        if len(kept) < self.keep:
            kept.append(finding)

    def count(self, kind: Kind) -> int:
        return self.counts[kind]

    def of(self, kind: Kind) -> list[Finding]:
        return list(self.examples.get(kind, ()))

    def _total(self, severity: Severity) -> int:
        return sum(n for kind, n in self.counts.items() if SEVERITY[kind] is severity)

    @property
    def errors(self) -> int:
        return self._total(Severity.ERROR)

    @property
    def warnings(self) -> int:
        return self._total(Severity.WARNING)

    @property
    def ok(self) -> bool:
        """No error: the store agrees with the calendar and the exchange."""
        return self.errors == 0

    def render(self, *, limit: int = 10) -> str:
        """The report for a person: counts, then at most ``limit`` of each kind."""
        lines = [
            f"Daily bars {self.start}..{self.end}: {self.sessions} session(s), "
            f"{self.bars} bar(s); {self.verified} session(s) checked against NSE's bhavcopy"
        ]
        lines += [f"  {n:>8}  {step.value}" for step, n in sorted(self.steps.items())]
        if self.inactive:
            lines.append(f"  {self.inactive:>8}  in a bhavcopy, for an instrument no longer active")
        order = {severity: i for i, severity in enumerate(Severity)}
        for kind in sorted(self.counts, key=lambda k: (order[SEVERITY[k]], list(Kind).index(k))):
            shown = self.examples.get(kind, [])[:limit]
            lines.append(f"{SEVERITY[kind].value:<7} {kind.value:<18} {self.counts[kind]}")
            lines += [f"    {finding}" for finding in shown]
            if self.counts[kind] > len(shown):
                lines.append(f"    ... and {self.counts[kind] - len(shown)} more")
        lines.append(
            "OK: no errors" if self.ok else f"{self.errors} error(s), {self.warnings} warning(s)"
        )
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# The validator
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Last:
    """An instrument's previous stored bar."""

    #: Its session's position in the range; -1 the session before the range,
    #: -2 an earlier one (a gap the archive read for the range cannot cover).
    index: int
    day: dt.date
    close: Decimal
    factor: Decimal


def _product(values: Iterable[Decimal]) -> Decimal:
    out = Decimal(1)
    for value in values:
        out *= value
    return out


def _differences(have: StoredBar, want: Bar) -> list[str]:
    out: list[str] = []
    for name in _FIELDS:
        stored, published = getattr(have, name), getattr(want, name)
        if stored != published:
            out.append(f"{name} {stored} stored, {published} in the bhavcopy")
    return out


class BarQualityValidator:
    """Checks the stored daily bars of a range of sessions; never writes."""

    def __init__(
        self,
        *,
        calendar: MarketCalendar,
        store: BarQualityStore,
        archive: BhavcopyArchive | None,
        keep: int = MAX_EXAMPLES,
    ) -> None:
        self._calendar = calendar
        self._store = store
        #: ``None``: no file to check against - every session is unverified.
        self._archive = archive
        self._keep = keep

    async def validate(self, start: dt.date, end: dt.date) -> QualityReport:
        """The report for every trading day in ``[start, end]``.

        Raises before reading anything for an inverted range, or one reaching a
        year the holiday calendar does not cover (``HolidayDataError``) - a
        coverage check that guessed holidays would pass a lost session.
        """
        if end < start:
            raise ValueError(f"end {end} is before start {start}")
        sessions = self._calendar.trading_days_between(start, end)
        report = QualityReport(start, end, sessions=len(sessions), keep=self._keep)
        instruments = await self._store.instruments()
        await self._guarantees(report, start, end)
        await self._off_calendar(report, start, end, frozenset(sessions))
        last = await self._seed(start)
        earliest = min((prev.day for prev in last.values()), default=start)
        actions: dict[str, list[RecordedAction]] = {}
        for action in await self._store.actions(earliest, end):
            actions.setdefault(action.symbol, []).append(action)
        seen: dict[str, int] = {}
        archived: set[int] = set()
        for index, day in enumerate(sessions):
            await self._session(report, index, day, instruments, last, actions, seen, archived)
        log.log(
            logging.INFO if report.ok else logging.WARNING,
            "daily bars %s..%s: %d session(s), %d bar(s), %d error(s), %d warning(s) %s",
            start,
            end,
            report.sessions,
            report.bars,
            report.errors,
            report.warnings,
            dict(sorted((k.value, n) for k, n in report.counts.items())),
        )
        return report

    async def _seed(self, start: dt.date) -> dict[str, _Last]:
        """Each instrument's last bar before the range, placed against it."""
        try:
            before: dt.date | None = self._calendar.previous_trading_day(start)
        except HolidayDataError:
            # The session before the range is in a year the calendar does not
            # cover; whether a bar there is "the previous session" is unknown.
            before = None
        return {
            bar.symbol: _Last(-1 if bar.day == before else -2, bar.day, bar.close, bar.price_factor)
            for bar in await self._store.last_bars_before(start)
        }

    async def _guarantees(self, report: QualityReport, start: dt.date, end: dt.date) -> None:
        present = await self._store.guarantees()
        missing = [name for name in GUARANTEES if present.get(name) is not True]
        for name in missing:
            state = "not validated" if name in present else "absent"
            report.add(
                _finding(
                    Kind.GUARANTEE_MISSING,
                    None,
                    None,
                    f"{name} is {state}: the database no longer refuses the bars it is there "
                    "to refuse",
                )
            )
        if not missing:
            return
        total, bars = await self._store.incoherent_bars(start, end, self._keep)
        for bar in bars:
            report.add(
                _finding(
                    Kind.INCOHERENT_BAR,
                    bar.day,
                    bar.symbol,
                    f"open {bar.open} high {bar.high} low {bar.low} close {bar.close} "
                    f"volume {bar.volume} trades {bar.trade_count}",
                )
            )
        # The count stays exact past what was fetched to show.
        if total > len(bars):
            report.counts[Kind.INCOHERENT_BAR] += total - len(bars)

    async def _off_calendar(
        self, report: QualityReport, start: dt.date, end: dt.date, sessions: frozenset[dt.date]
    ) -> None:
        for day, count in sorted((await self._store.bar_days(start, end)).items()):
            if day not in sessions:
                report.add(
                    _finding(
                        Kind.OFF_CALENDAR,
                        day,
                        None,
                        f"{count} daily bar(s) on a {day:%A} the calendar does not trade",
                    )
                )

    async def _session(
        self,
        report: QualityReport,
        index: int,
        day: dt.date,
        instruments: Mapping[str, InstrumentFacts],
        last: dict[str, _Last],
        actions: Mapping[str, list[RecordedAction]],
        seen: dict[str, int],
        archived: set[int],
    ) -> None:
        open_ts, _close = self._calendar.session_bounds(day)
        stored = await self._store.bars_on(day)
        report.bars += len(stored)
        if not stored:
            report.add(
                _finding(
                    Kind.MISSING_SESSION,
                    day,
                    None,
                    "the calendar lists a session and no daily bar is stored for it",
                )
            )
        by_name: dict[str, StoredBar] = {}
        for bar in stored:
            if bar.ts != open_ts:
                report.add(
                    _finding(
                        Kind.MISALIGNED,
                        day,
                        bar.symbol,
                        f"stored at {bar.ts.astimezone(IST):%H:%M:%S} IST, not the session's "
                        f"{open_ts.astimezone(IST):%H:%M} open",
                    )
                )
            if bar.volume == 0 and not bar.synthetic:
                report.add(
                    _finding(
                        Kind.ZERO_VOLUME,
                        day,
                        bar.symbol,
                        "zero volume on a bar that is not synthetic - the bhavcopy lists only "
                        "securities that traded",
                    )
                )
            held = by_name.get(bar.symbol)
            if held is None or (held.ts != open_ts and bar.ts == open_ts):
                by_name[bar.symbol] = bar
        rows = self._source(report, index, day, by_name, instruments, archived)
        bands = await self._store.bands_on(day) if by_name else {}
        for name, bar in sorted(by_name.items()):
            prev = last.get(name)
            if prev is None:
                report.steps[Step.FIRST] += 1
            else:
                self._step(
                    report,
                    index,
                    day,
                    name,
                    prev,
                    bar,
                    rows,
                    bands.get(name),
                    instruments.get(name),
                    actions.get(name, ()),
                    seen,
                    archived,
                )
            last[name] = _Last(index, day, bar.close, bar.price_factor)
        # After the steps: a gap check for this session asks about earlier ones.
        for row in (rows or {}).values():
            seen[row.symbol] = index

    def _source(
        self,
        report: QualityReport,
        index: int,
        day: dt.date,
        by_name: Mapping[str, StoredBar],
        instruments: Mapping[str, InstrumentFacts],
        archived: set[int],
    ) -> dict[str, BhavcopyRow] | None:
        """Compare the session's bars with its archived bhavcopy; the file's rows
        by Kite name, or ``None`` when there is no file to read."""
        raw = self._archive.read(day) if self._archive is not None else None
        if raw is None:
            if by_name:
                report.add(
                    _finding(
                        Kind.UNVERIFIED_SESSION,
                        day,
                        None,
                        f"{len(by_name)} bar(s) stored and no archived bhavcopy to check "
                        "them against",
                    )
                )
            return None
        if not instruments:
            if by_name:
                report.add(
                    _finding(
                        Kind.UNVERIFIED_SESSION,
                        day,
                        None,
                        "the instrument master is empty; the bhavcopy's names resolve to nothing",
                    )
                )
            return None
        try:
            rows = parse_bhavcopy(raw, day=day)
            # Every instrument the master knows, active or not: a bar stored
            # while an instrument was active is still the exchange's record.
            daily = to_daily_bars(
                rows,
                day=day,
                master=instruments.keys(),
                calendar=self._calendar,
                min_eq_resolved_share=0.0,
            )
        except BhavcopyError as exc:
            report.add(
                _finding(
                    Kind.ARCHIVE_REFUSED,
                    day,
                    None,
                    f"the archived bhavcopy no longer parses ({exc}); it was written only "
                    "once it had",
                )
            )
            return None
        archived.add(index)
        by_row = {row.tradingsymbol: row for row in rows}
        if not by_name:
            # MISSING_SESSION says it once; a SOURCE_MISSING per bar would bury it.
            return by_row
        report.verified += 1
        expected = {bar.symbol: bar for bar in daily.bars}
        for name, want in sorted(expected.items()):
            have = by_name.get(name)
            if have is None:
                if instruments[name].active:
                    report.add(
                        _finding(
                            Kind.SOURCE_MISSING,
                            day,
                            name,
                            f"NSE's bhavcopy records it traded (close {want.close}); "
                            "no bar is stored",
                        )
                    )
                else:
                    report.inactive += 1
                continue
            diffs = _differences(have, want)
            if diffs:
                report.add(_finding(Kind.SOURCE_MISMATCH, day, name, "; ".join(diffs)))
        for name in sorted(by_name.keys() - expected.keys()):
            report.add(
                _finding(
                    Kind.SOURCE_EXTRA,
                    day,
                    name,
                    "stored, and NSE's bhavcopy has no traded row for it that session",
                )
            )
        return by_row

    def _sessions_in(
        self,
        report: QualityReport,
        index: int,
        prev: _Last,
        row: BhavcopyRow | None,
        seen: Mapping[str, int],
        archived: set[int],
    ) -> int | None:
        """How many sessions of trading a step spans (1 or 2), or ``None`` when
        it cannot be judged. Counted in ``report.steps`` either way."""
        if prev.index == index - 1:
            report.steps[Step.CONSECUTIVE] += 1
        else:
            # A gap: its price can have moved only if it traded in it, so the
            # step is judged only where every session between is archived and
            # the security traded in none of them, under any series.
            if (
                prev.index < 0
                or row is None
                or any(k not in archived for k in range(prev.index + 1, index))
            ):
                report.steps[Step.NOT_COVERED] += 1
                return None
            if seen.get(row.symbol, -1) > prev.index:
                report.steps[Step.TRADED_ELSEWHERE] += 1
                return None
            report.steps[Step.ACROSS_A_GAP] += 1
        # NSE's previous close is the stored close on every consecutive step of
        # 2026 but the two after a session the store does not hold (1 Feb, 8 Nov):
        # there the step is two sessions of trading, and allowed two bands.
        unheld = (
            row is not None and row.previous_close is not None and row.previous_close != prev.close
        )
        return 2 if unheld else 1

    def _step(
        self,
        report: QualityReport,
        index: int,
        day: dt.date,
        name: str,
        prev: _Last,
        bar: StoredBar,
        rows: Mapping[str, BhavcopyRow] | None,
        band: Band | None,
        facts: InstrumentFacts | None,
        recorded: Sequence[RecordedAction],
        seen: Mapping[str, int],
        archived: set[int],
    ) -> None:
        between = [a for a in recorded if prev.day < a.ex_date <= day]
        listed = ", ".join(a.describe() for a in between) or "none"
        try:
            ratios = [a.price_ratio for a in between]
        except AdjustmentError as exc:
            # recompute_factors refuses it too, so no stored factor came from it.
            report.add(
                _finding(
                    Kind.FACTOR_MISMATCH,
                    day,
                    name,
                    f"a corporate action recorded between {prev.day} and {day} cannot be applied "
                    f"({exc}); recorded: {listed}",
                )
            )
            return
        if prev.factor <= 0 or bar.price_factor <= 0:
            report.add(
                _finding(
                    Kind.FACTOR_MISMATCH,
                    day,
                    name,
                    f"a stored price factor is not positive ({prev.factor} on {prev.day}, "
                    f"{bar.price_factor} on {day})",
                )
            )
            return
        implied = _product(ratios)
        carried = prev.factor / bar.price_factor
        if abs(carried - implied) > FACTOR_TOLERANCE * implied:
            report.add(
                _finding(
                    Kind.FACTOR_MISMATCH,
                    day,
                    name,
                    f"the stored factors move prices x{carried:.10f} from {prev.day}; the actions "
                    f"recorded between imply x{implied:.10f} (recorded: {listed})",
                )
            )
        row = rows.get(name) if rows is not None else None
        reported = band is not None and band.fixed is not None
        if not reported and row is not None and row.series not in EQUITY_SERIES:
            report.steps[Step.NOT_EQUITY] += 1
            return
        sessions = self._sessions_in(report, index, prev, row, seen, archived)
        if sessions is None:
            return
        # The previous close on this bar's basis, by the actions RECORDED: what
        # the adjusted series moves by if the factors carry them, as they must.
        base = prev.close * implied
        if base <= 0:  # only past a missing guarantee, which is reported
            return
        limit = self._limit(base, bar.close, band, facts, sessions)
        if limit is None:
            return
        ratio = bar.close / base
        unadjusting = [a for a in between if a.price_ratio == 1]
        where = f"close {bar.close} against {base:.4f} on {prev.day} (x{ratio:.4f})"
        if unadjusting:
            report.add(
                _finding(
                    Kind.EXPLAINED_SHIFT,
                    day,
                    name,
                    f"{where} is beyond {limit}; explained by "
                    f"{', '.join(a.describe() for a in unadjusting)}, which the factors do not "
                    f"adjust for",
                )
            )
        else:
            report.add(
                _finding(
                    Kind.LEVEL_SHIFT,
                    day,
                    name,
                    f"{where} is beyond {limit}; corporate actions recorded: {listed}",
                )
            )

    @staticmethod
    def _limit(
        base: Decimal,
        close: Decimal,
        band: Band | None,
        facts: InstrumentFacts | None,
        sessions: int,
    ) -> str | None:
        """What ``close`` broke, said for a person - or ``None`` when it broke nothing."""
        span = f" over {sessions} sessions" if sessions > 1 else ""
        if band is not None and band.fixed is True and band.pct is not None:
            b = band.pct / 100
            # The tick then: NSE's schedule at the base, or the master's tick
            # where it is coarser (SME series trade in 0.05 at any price).
            tick = max(_schedule_tick(base), facts.tick if facts is not None else Decimal(0))
            upper = base * (1 + b) ** sessions + tick * sessions
            lower = base * (1 - b) ** sessions - tick * sessions
            if lower <= close <= upper:
                return None
            return f"its {_plain(band.pct)}% band and a tick{span}"
        ratio = close / base
        if NO_BAND_DOWN**sessions <= ratio <= NO_BAND_UP**sessions:
            return None
        why = "no fixed band" if band is not None and band.fixed is False else "no band reported"
        return f"the 25% bound for a close with {why}{span}"


# ---------------------------------------------------------------------------
# Over the real tables
# ---------------------------------------------------------------------------

#: Every query below is one literal: nothing is interpolated into SQL here.
#: The guarantee scan's condition is the CHECK constraints' own conditions,
#: joined; ``tests/unit/test_bar_quality.py`` holds it to the model, so the
#: scan cannot drift from what the database enforces.
_BARS_ON: Final = (
    "SELECT i.tradingsymbol, o.ts, o.open, o.high, o.low, o.close, o.volume, o.trade_count, "
    "o.vwap, o.price_adj_factor, o.synthetic "
    "FROM ohlcv o JOIN instruments i ON i.id = o.symbol_id "
    "WHERE o.timeframe = :tf AND o.ts >= :lo AND o.ts < :hi"
)
_LAST_BEFORE: Final = (
    "SELECT DISTINCT ON (o.symbol_id) i.tradingsymbol, o.ts, o.open, o.high, o.low, o.close, "
    "o.volume, o.trade_count, o.vwap, o.price_adj_factor, o.synthetic "
    "FROM ohlcv o JOIN instruments i ON i.id = o.symbol_id "
    "WHERE o.timeframe = :tf AND o.ts < :lo ORDER BY o.symbol_id, o.ts DESC"
)
_BROKEN: Final = (
    "SELECT i.tradingsymbol, o.ts, o.open, o.high, o.low, o.close, o.volume, o.trade_count, "
    "o.vwap, o.price_adj_factor, o.synthetic "
    "FROM (SELECT * FROM ohlcv WHERE timeframe = :tf AND ts >= :lo AND ts < :hi AND NOT ("
    "(open > 0 AND high > 0 AND low > 0 AND close > 0)"
    " AND (volume >= 0)"
    " AND (trade_count IS NULL OR trade_count >= 0)"
    " AND (high >= low AND high >= open AND high >= close AND low <= open AND low <= close)"
    ")) o JOIN instruments i ON i.id = o.symbol_id ORDER BY o.ts LIMIT :n"
)
_BROKEN_COUNT: Final = (
    "SELECT count(*) FROM ohlcv WHERE timeframe = :tf AND ts >= :lo AND ts < :hi AND NOT ("
    "(open > 0 AND high > 0 AND low > 0 AND close > 0)"
    " AND (volume >= 0)"
    " AND (trade_count IS NULL OR trade_count >= 0)"
    " AND (high >= low AND high >= open AND high >= close AND low <= open AND low <= close)"
    ")"
)


def _bar(row: Any) -> StoredBar:
    return StoredBar(
        symbol=str(row[0]),
        ts=row[1],
        open=row[2],
        high=row[3],
        low=row[4],
        close=row[5],
        volume=int(row[6]),
        trade_count=None if row[7] is None else int(row[7]),
        vwap=row[8],
        price_factor=row[9],
        synthetic=bool(row[10]),
    )


class RepositoryQualityStore:
    """:class:`BarQualityStore` over the real tables, read-only."""

    def __init__(self, factory: Any) -> None:
        self._factory = factory

    async def _rows(self, sql: str, params: Mapping[str, Any] | None = None) -> Sequence[Any]:
        from sqlalchemy import text

        from algotrader.common.db.engine import read_only

        async with read_only(self._factory) as session:
            return (await session.execute(text(sql), dict(params or {}))).all()

    async def instruments(self) -> Mapping[str, InstrumentFacts]:
        rows = await self._rows(
            "SELECT tradingsymbol, is_active, tick_size FROM instruments WHERE exchange = 'NSE'"
        )
        return {str(r[0]): InstrumentFacts(active=bool(r[1]), tick=r[2]) for r in rows}

    async def guarantees(self) -> Mapping[str, bool]:
        rows = await self._rows(
            "SELECT conname, convalidated FROM pg_constraint "
            "WHERE conrelid = 'ohlcv'::regclass AND contype = 'c'"
        )
        return {str(r[0]): bool(r[1]) for r in rows}

    async def bar_days(self, start: dt.date, end: dt.date) -> Mapping[dt.date, int]:
        rows = await self._rows(
            "SELECT (ts AT TIME ZONE 'Asia/Kolkata')::date AS day, count(*) FROM ohlcv "
            "WHERE timeframe = :tf AND ts >= :lo AND ts < :hi GROUP BY day",
            {"tf": TIMEFRAME.value, "lo": ist_midnight(start), "hi": _next_midnight(end)},
        )
        return {r[0]: int(r[1]) for r in rows}

    async def bars_on(self, day: dt.date) -> Sequence[StoredBar]:
        rows = await self._rows(
            _BARS_ON, {"tf": TIMEFRAME.value, "lo": ist_midnight(day), "hi": _next_midnight(day)}
        )
        return [_bar(r) for r in rows]

    async def last_bars_before(self, day: dt.date) -> Sequence[StoredBar]:
        rows = await self._rows(_LAST_BEFORE, {"tf": TIMEFRAME.value, "lo": ist_midnight(day)})
        return [_bar(r) for r in rows]

    async def bands_on(self, day: dt.date) -> Mapping[str, Band]:
        rows = await self._rows(
            "SELECT i.tradingsymbol, s.has_circuit_band, s.circuit_band_pct "
            "FROM instrument_daily_status s JOIN instruments i ON i.id = s.symbol_id "
            "WHERE s.trade_date = :day",
            {"day": day},
        )
        return {str(r[0]): Band(fixed=r[1], pct=r[2]) for r in rows}

    async def actions(self, after: dt.date, through: dt.date) -> Sequence[RecordedAction]:
        rows = await self._rows(
            "SELECT i.tradingsymbol, a.action_type, a.ex_date, a.ratio_from, a.ratio_to, "
            "a.dividend_amount FROM corporate_action a JOIN instruments i ON i.id = a.symbol_id "
            "WHERE a.ex_date > :after AND a.ex_date <= :through ORDER BY a.ex_date",
            {"after": after, "through": through},
        )
        return [
            RecordedAction(
                symbol=str(r[0]),
                action_type=CorporateActionType(r[1]),
                ex_date=r[2],
                ratio_from=r[3],
                ratio_to=r[4],
                dividend_amount=r[5],
            )
            for r in rows
        ]

    async def incoherent_bars(
        self, start: dt.date, end: dt.date, limit: int
    ) -> tuple[int, Sequence[StoredBar]]:
        params = {"tf": TIMEFRAME.value, "lo": ist_midnight(start), "hi": _next_midnight(end)}
        total = await self._rows(_BROKEN_COUNT, params)
        rows = await self._rows(_BROKEN, {**params, "n": limit})
        return int(total[0][0]), [_bar(r) for r in rows]


def _next_midnight(day: dt.date) -> dt.datetime:
    return ist_midnight(day + dt.timedelta(days=1))
