"""The 05:30 data sync: every source the morning reads, synced and checked (E11-S02).

MASTER_REFERENCE.md 7.1's first stage. For trade date T, in this order:

1. the instrument master (E02-S06) - when the stage is given a broker session;
2. the bhavcopy of the previous session (E03-S01);
3. T's corporate actions, earnings flags and market caps (E04-S06, E04-S12) -
   after the bhavcopy, because the factors it records rescale those bars;
4. the stored bars of that session checked (E03-S04) - after both, so a level
   shift an action recorded this morning explains is not reported;
5. NSE's index values for the session (E06-S07);
6. T's surveillance and T2T flags (E04-S01, E04-S02), F&O ban (E04-S03),
   price bands (E04-S04) and closing-auction scope (E04-S05).

Each is the library path its command runs (``scripts/backfill_bhavcopy.py``,
``sync_corporate_events.py``, ``validate_bars.py``, ``sync_index_closes.py``,
``sync_surveillance.py``, ``sync_fno_ban.py``, ``sync_price_bands.py``,
``sync_cas.py``) over the same archives (:data:`ARCHIVES`), so a morning's
files serve an offline re-run of either.

## The design record

**The decision.** Every source runs, whatever an earlier one did; then, if
any did not store - MISSING, REFUSED, raised, or a bar check that found an
error or could not compare the session with NSE's file - the stage FAILS with
each of them named, and the pipeline stops the day (a required stage). The
output, when it completes, records each source's outcome and counts, and
names what the stages after it need: the stocks whose adjusted series moved
by more than their band with no recorded action (``level_shifts``), and held
positions the roster puts under surveillance (``held_flagged``).

**The alternatives rejected.** Stopping at the first failure - the operator
learns of one problem per attempt at 05:30, with an hour to the universe
stage. Completing with a failed source marked - every later reader refuses an
unknown flag or a missing session (the hard filters exclude a stock whose
flags are NULL; the relative strength and the weekly bars raise
``StoreGapError``), so the day would fail anyway, later, as "no survivors" or
a gap, three stages from its cause. Stopping the day on a level shift - one
stock's unrecorded corporate action (91 in 2026's history) would stop
everything; it is named for the universe stage instead. Retrying inside the
stage - NSE writes every one of these files the evening before (each story
measured when), so a file missing at 05:30 is not late; the pipeline's
restart is the retry, and every source is safe to repeat.

**The failure it prevents.** A morning built on yesterday's flags or a
session that never loaded, reported as an empty universe or a store gap at
06:30 or 07:30 instead of "the F&O ban list is MISSING" at 05:30.

**What would make this wrong.** A source NSE begins to write after 05:30 (it
would fail every morning: move the stage or the source). A source that is not
safe to repeat (each is an upsert of the same rows today). The instrument
master needs the broker session, which needs a person each morning (B5): with
none, ``master=None`` is passed deliberately - the step is recorded NOT_RUN
and warned, the master stays as last synced, and the universe stage refuses a
master stale enough to leave its constituents unresolved (E07-S01).
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Protocol

from algotrader.common.logging import redact
from algotrader.common.text import escape_controls, one_safe_line
from algotrader.premarket.bar_quality import SEVERITY, Kind, QualityReport, Severity
from algotrader.premarket.bhavcopy import DayOutcome, DayResult
from algotrader.premarket.cas import CasResult
from algotrader.premarket.corporate_events import CorporateEventsResult, EarningsWindow
from algotrader.premarket.fno_ban import FnoBanResult
from algotrader.premarket.index_closes import IndexDayResult
from algotrader.premarket.pipeline import StageContext, StageSpec
from algotrader.premarket.price_bands import BandResult
from algotrader.premarket.surveillance import SurveillanceResult, SyncOutcome

if TYPE_CHECKING:
    from algotrader.common.calendar import MarketCalendar

__all__ = [
    "ARCHIVES",
    "DEADLINE",
    "NAMED",
    "STAGE",
    "DataSyncError",
    "DataSyncStage",
    "MasterSync",
    "Source",
    "SourceReport",
    "build_data_sync",
    "data_sync_spec",
]

log = logging.getLogger(__name__)

#: The stage's name in ``premarket_checkpoint``.
STAGE: Final = "data_sync"
#: When it must have finished (IST): the universe stage is at 06:30.
DEADLINE: Final = dt.time(6, 30)
#: Symbols named per list in the output and the failure; the rest are counted.
NAMED: Final = 8
#: Level-shifted stocks named in the output (all of a session's, in 2026).
SHIFTS_NAMED: Final = 50


class Source(StrEnum):
    """The sources, in the order they run."""

    INSTRUMENT_MASTER = "instrument_master"
    BHAVCOPY = "bhavcopy"
    CORPORATE_EVENTS = "corporate_events"
    BAR_CHECK = "bar_check"
    INDEX_CLOSES = "index_closes"
    SURVEILLANCE = "surveillance"
    FNO_BAN = "fno_ban"
    PRICE_BANDS = "price_bands"
    CAS = "cas"


#: Each file source's archive under ``data/archive`` - the directory its
#: command keeps (a test holds the commands to it).
ARCHIVES: Final[Mapping[Source, str]] = MappingProxyType(
    {
        Source.BHAVCOPY: "bhavcopy",
        Source.CORPORATE_EVENTS: "pr",
        Source.INDEX_CLOSES: "indices",
        Source.SURVEILLANCE: "surveillance",
        Source.FNO_BAN: "fno_ban",
        Source.PRICE_BANDS: "price_bands",
        Source.CAS: "cas",
    }
)


class DataSyncError(Exception):
    """The morning's data is not all there; the message names each source."""

    def __init__(self, message: str) -> None:
        super().__init__(one_safe_line(message))


# ---------------------------------------------------------------------------
# What the stage drives: each sync's per-day call, as its module defines it
# ---------------------------------------------------------------------------


class MasterResult(Protocol):
    @property
    def fetched(self) -> int: ...
    @property
    def upserted(self) -> int: ...
    @property
    def new_symbols(self) -> tuple[str, ...]: ...
    @property
    def missing_symbols(self) -> tuple[str, ...]: ...
    @property
    def looks_implausible(self) -> bool: ...


class MasterSync(Protocol):
    """``broker.kite.instruments.InstrumentSync`` over a broker session."""

    async def run(self) -> MasterResult: ...


class _SessionBars(Protocol):
    async def sync_day(self, day: dt.date, /) -> DayResult: ...


class _IndexCloses(Protocol):
    async def sync_day(self, day: dt.date, /) -> IndexDayResult: ...


class _BarCheck(Protocol):
    async def validate(self, start: dt.date, end: dt.date, /) -> QualityReport: ...


class _CorporateEvents(Protocol):
    async def sync_day(self, trade_date: dt.date, /) -> CorporateEventsResult: ...


class _Surveillance(Protocol):
    async def sync_day(
        self, trade_date: dt.date, /, *, held: Iterable[str] = ()
    ) -> SurveillanceResult: ...


class _FnoBan(Protocol):
    async def sync_day(self, trade_date: dt.date, /) -> FnoBanResult: ...


class _PriceBands(Protocol):
    async def sync_day(self, trade_date: dt.date, /) -> BandResult: ...


class _Cas(Protocol):
    async def sync_day(self, trade_date: dt.date, /) -> CasResult: ...


#: The symbols of the open positions - for the roster's "held and flagged".
Held = Callable[[], Awaitable[Sequence[str]]]


# ---------------------------------------------------------------------------
# One source's account of itself
# ---------------------------------------------------------------------------


def _safe(symbol: str) -> str:
    """A symbol read from a file off the internet, for a log and the output."""
    return escape_controls(symbol)[:40]


def _named(symbols: Sequence[str], limit: int = NAMED) -> list[str]:
    return [_safe(s) for s in symbols[:limit]]


@dataclass(frozen=True)
class SourceReport:
    """What one source did for the day: whether it stored, the outcome in its
    own words, and its counts (ints, strings and named symbols only)."""

    source: Source
    ok: bool
    outcome: str
    #: The day it was synced for: the session (bars, index values, the
    #: check) or the trade date (everything else).
    day: dt.date
    detail: str = ""
    facts: Mapping[str, int | str | list[str]] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"outcome": self.outcome, "for": self.day.isoformat()}
        if self.detail:
            out["detail"] = self.detail
        out.update(self.facts)
        return out

    def line(self) -> str:
        return f"{self.source.value} {self.outcome}" + (f" ({self.detail})" if self.detail else "")


def _detail(text: str) -> str:
    return one_safe_line(redact(text))


def _master(day: dt.date, result: MasterResult | None) -> SourceReport:
    if result is None:
        return SourceReport(
            Source.INSTRUMENT_MASTER,
            ok=True,
            outcome="NOT_RUN",
            day=day,
            detail="no broker session: the master is as last synced",
        )
    facts: dict[str, int | str | list[str]] = {
        "fetched": result.fetched,
        "upserted": result.upserted,
        "new": len(result.new_symbols),
        "new_named": _named(result.new_symbols),
        "absent": len(result.missing_symbols),
        "absent_named": _named(result.missing_symbols),
    }
    if result.looks_implausible:
        return SourceReport(
            Source.INSTRUMENT_MASTER,
            ok=False,
            outcome="IMPLAUSIBLE",
            day=day,
            detail=(
                f"{result.fetched} fetched, {len(result.missing_symbols)} absent: "
                f"a short or changed dump"
            ),
            facts=facts,
        )
    return SourceReport(Source.INSTRUMENT_MASTER, ok=True, outcome="STORED", day=day, facts=facts)


def _bars(result: DayResult) -> SourceReport:
    return SourceReport(
        Source.BHAVCOPY,
        ok=result.outcome is DayOutcome.STORED,
        outcome=result.outcome.value,
        day=result.day,
        detail=_detail(result.detail),
        facts={
            "source": result.source,
            "bars": result.bars,
            "untraded": result.untraded,
            "unresolved": result.unresolved,
        },
    )


def _indices(result: IndexDayResult) -> SourceReport:
    return SourceReport(
        Source.INDEX_CLOSES,
        ok=result.outcome is DayOutcome.STORED,
        outcome=result.outcome.value,
        day=result.day,
        detail=_detail(result.detail),
        facts={"source": result.source, "values": result.stored},
    )


def _events(result: CorporateEventsResult) -> SourceReport:
    parts = {
        "actions": result.actions,
        "earnings": result.earnings,
        "market_cap": result.market_cap,
    }
    ok = all(o is SyncOutcome.STORED for o in parts.values())
    outcome = (
        SyncOutcome.STORED.value
        if ok
        else ", ".join(f"{name} {o.value}" for name, o in parts.items())
    )
    details = [d for d in (result.detail, result.market_cap_detail) if d]
    return SourceReport(
        Source.CORPORATE_EVENTS,
        ok=ok,
        outcome=outcome,
        day=result.trade_date,
        detail=_detail("; ".join(details)),
        facts={
            "eve": result.eve.isoformat() if result.eve else "",
            "recorded": result.recorded,
            "unrecorded": len(result.unrecorded),
            "unrecorded_named": _named(result.unrecorded),
            "earnings_written": result.written,
            "earnings_today": result.flagged,
            "market_caps": result.capped,
        },
    )


def _check(day: dt.date, report: QualityReport) -> SourceReport:
    shifts = report.of(Kind.LEVEL_SHIFT)
    facts: dict[str, int | str | list[str]] = {
        "bars": report.bars,
        "verified": report.verified,
        "errors": report.errors,
        "warnings": report.warnings,
        "level_shifts": report.count(Kind.LEVEL_SHIFT),
        "level_shifts_named": _named([f.symbol for f in shifts if f.symbol], SHIFTS_NAMED),
    }
    if report.errors:
        kinds = [k.value for k, n in report.counts.items() if n and SEVERITY[k] is Severity.ERROR]
        return SourceReport(
            Source.BAR_CHECK,
            ok=False,
            outcome="ERRORS",
            day=day,
            detail=_detail(f"{report.errors} error(s): {', '.join(kinds)}"),
            facts=facts,
        )
    if report.verified < report.sessions or report.sessions == 0:
        # The morning just stored the session from NSE's file: a session the
        # check cannot compare with that file was not checked at all.
        return SourceReport(
            Source.BAR_CHECK,
            ok=False,
            outcome="UNVERIFIED",
            day=day,
            detail="the session's bars could not be compared with NSE's file",
            facts=facts,
        )
    return SourceReport(Source.BAR_CHECK, ok=True, outcome="CLEAN", day=day, facts=facts)


def _roster(result: SurveillanceResult) -> SourceReport:
    return SourceReport(
        Source.SURVEILLANCE,
        ok=result.outcome is SyncOutcome.STORED,
        outcome=result.outcome.value,
        day=result.trade_date,
        detail=_detail(result.detail),
        facts={
            "roster": result.roster_session.isoformat() if result.roster_session else "",
            "source": result.source,
            "written": result.written,
            "asm": result.asm,
            "gsm": result.gsm,
            "t2t": result.t2t,
            "unresolved": result.unresolved,
            "held_flagged": _named(result.held_flagged),
        },
    )


def _ban(result: FnoBanResult) -> SourceReport:
    return SourceReport(
        Source.FNO_BAN,
        ok=result.outcome is SyncOutcome.STORED,
        outcome=result.outcome.value,
        day=result.trade_date,
        detail=_detail(result.detail),
        facts={
            "source": result.source,
            "written": result.written,
            "banned": len(result.banned),
            "banned_named": _named(result.banned),
            "flagged": result.flagged,
        },
    )


def _bands(result: BandResult) -> SourceReport:
    return SourceReport(
        Source.PRICE_BANDS,
        ok=result.outcome is SyncOutcome.STORED,
        outcome=result.outcome.value,
        day=result.trade_date,
        detail=_detail(result.detail),
        facts={
            "list": result.list_session.isoformat() if result.list_session else "",
            "source": result.source,
            "written": result.written,
            "banded": result.banded,
            "no_band": result.no_band,
        },
    )


def _cas(result: CasResult) -> SourceReport:
    return SourceReport(
        Source.CAS,
        ok=result.outcome is SyncOutcome.STORED,
        outcome=result.outcome.value,
        day=result.trade_date,
        detail=_detail(result.detail),
        facts={
            "master": result.master_session.isoformat() if result.master_session else "",
            "source": result.source,
            "written": result.written,
            "cas": result.cas,
            "non_cas": result.non_cas,
            "entered": _named(result.entered),
            "left": _named(result.left),
        },
    )


def _names_in(report: SourceReport, key: str) -> list[str]:
    value = report.facts.get(key)
    return list(value) if isinstance(value, list) else []


# ---------------------------------------------------------------------------
# The stage
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class DataSyncStage:
    """The 05:30 stage (``premarket.pipeline.Stage``). Build it with
    :func:`build_data_sync`; tests build it from doubles."""

    calendar: MarketCalendar
    #: ``None`` deliberately: no broker session this morning (B5). It has no
    #: default, so a composition that forgets the session does not quietly
    #: become one that skips the master.
    master: MasterSync | None
    bhavcopy: _SessionBars
    corporate_events: _CorporateEvents
    bar_check: _BarCheck
    index_closes: _IndexCloses
    surveillance: _Surveillance
    fno_ban: _FnoBan
    price_bands: _PriceBands
    cas: _Cas
    held: Held

    async def run(self, ctx: StageContext) -> Mapping[str, Any]:
        t = ctx.trade_date
        session = self.calendar.previous_trading_day(t)
        steps: list[tuple[Source, dt.date, Callable[[], Awaitable[SourceReport]]]] = [
            (Source.INSTRUMENT_MASTER, t, lambda: self._master(t)),
            (Source.BHAVCOPY, session, lambda: self._bhavcopy(session)),
            (Source.CORPORATE_EVENTS, t, lambda: self._events(t)),
            (Source.BAR_CHECK, session, lambda: self._check(session)),
            (Source.INDEX_CLOSES, session, lambda: self._indices(session)),
            (Source.SURVEILLANCE, t, lambda: self._roster(t)),
            (Source.FNO_BAN, t, lambda: self._ban(t)),
            (Source.PRICE_BANDS, t, lambda: self._bands(t)),
            (Source.CAS, t, lambda: self._cas(t)),
        ]
        reports: list[SourceReport] = []
        for source, day, step in steps:
            try:
                report = await step()
            except Exception as exc:  # recorded, and it fails the stage below
                report = SourceReport(
                    source, ok=False, outcome="RAISED", day=day,
                    detail=_detail(f"{type(exc).__name__}: {exc}"),
                )  # fmt: skip
            reports.append(report)
            (log.info if report.ok else log.error)("data sync %s: %s", t, report.line())
        by = {r.source: r for r in reports}
        held = _names_in(by[Source.SURVEILLANCE], "held_flagged")
        if held:
            log.warning("data sync %s: HELD AND FLAGGED by the roster: %s", t, ", ".join(held))
        failed = [r for r in reports if not r.ok]
        if failed:
            # The names first: the message is one bounded line, and a database
            # outage fails every source with a long driver message - the bound
            # may cut the details, never which sources failed.
            raise DataSyncError(
                f"{len(failed)} of {len(reports)} sources not stored for {t} "
                f"({', '.join(r.source.value for r in failed)}): "
                + "; ".join(r.line() for r in failed)
            )
        return {
            "trade_date": t.isoformat(),
            "session": session.isoformat(),
            "sources": {r.source.value: r.to_json() for r in reports},
            "level_shifts": _names_in(by[Source.BAR_CHECK], "level_shifts_named"),
            "held_flagged": held,
        }

    async def _master(self, t: dt.date) -> SourceReport:
        return _master(t, None if self.master is None else await self.master.run())

    async def _bhavcopy(self, session: dt.date) -> SourceReport:
        return _bars(await self.bhavcopy.sync_day(session))

    async def _events(self, t: dt.date) -> SourceReport:
        return _events(await self.corporate_events.sync_day(t))

    async def _check(self, session: dt.date) -> SourceReport:
        return _check(session, await self.bar_check.validate(session, session))

    async def _indices(self, session: dt.date) -> SourceReport:
        return _indices(await self.index_closes.sync_day(session))

    async def _roster(self, t: dt.date) -> SourceReport:
        return _roster(await self.surveillance.sync_day(t, held=await self.held()))

    async def _ban(self, t: dt.date) -> SourceReport:
        return _ban(await self.fno_ban.sync_day(t))

    async def _bands(self, t: dt.date) -> SourceReport:
        return _bands(await self.price_bands.sync_day(t))

    async def _cas(self, t: dt.date) -> SourceReport:
        return _cas(await self.cas.sync_day(t))


# ---------------------------------------------------------------------------
# The composition
# ---------------------------------------------------------------------------


def build_data_sync(
    factory: Any,
    calendar: MarketCalendar,
    *,
    archive_root: Path,
    earnings: EarningsWindow,
    master: MasterSync | None,
    offline: bool = False,
) -> DataSyncStage:
    """The stage over the real syncs: one session factory (the services'
    login - the process checks it, as every service entrypoint does), the
    archives under ``archive_root`` the commands keep, and the earnings window
    from ``universe.hard_filters`` (``EarningsWindow.from_config``)."""
    from algotrader.common.db import engine as db_engine
    from algotrader.common.db.repositories import InstrumentRepository, PositionRepository
    from algotrader.premarket.bar_quality import BarQualityValidator, RepositoryQualityStore
    from algotrader.premarket.bhavcopy import BhavcopyArchive, BhavcopyLoader, RepositoryBarStore
    from algotrader.premarket.cas import CasSync, MasterArchive, RepositoryCasStore
    from algotrader.premarket.corporate_events import (
        CorporateEventSync,
        PrArchive,
        RepositoryEventStore,
    )
    from algotrader.premarket.fno_ban import FnoBanArchive, FnoBanSync, RepositoryBanStore
    from algotrader.premarket.index_closes import (
        IndexCloseArchive,
        IndexCloseLoader,
        RepositoryIndexStore,
    )
    from algotrader.premarket.price_bands import (
        BandListArchive,
        PriceBandSync,
        RepositoryBandStore,
    )
    from algotrader.premarket.surveillance import (
        RepositoryStatusStore,
        RosterArchive,
        SurveillanceSync,
    )

    def at(source: Source) -> Path:
        return archive_root / ARCHIVES[source]

    async def held() -> list[str]:
        async with db_engine.read_only(factory) as session:
            instruments = InstrumentRepository(session)
            await instruments.refresh_cache()
            positions = await PositionRepository(session, instruments).open_positions()
        return [p["symbol"] for p in positions]

    return DataSyncStage(
        calendar=calendar,
        master=master,
        bhavcopy=BhavcopyLoader(
            calendar=calendar,
            archive=BhavcopyArchive(at(Source.BHAVCOPY)),
            store=RepositoryBarStore(factory),
            offline=offline,
        ),
        corporate_events=CorporateEventSync(
            calendar=calendar,
            archive=PrArchive(at(Source.CORPORATE_EVENTS)),
            store=RepositoryEventStore(factory),
            window=earnings,
            offline=offline,
        ),
        bar_check=BarQualityValidator(
            calendar=calendar,
            store=RepositoryQualityStore(factory),
            archive=BhavcopyArchive(at(Source.BHAVCOPY)),
        ),
        index_closes=IndexCloseLoader(
            calendar=calendar,
            archive=IndexCloseArchive(at(Source.INDEX_CLOSES)),
            store=RepositoryIndexStore(factory),
            offline=offline,
        ),
        surveillance=SurveillanceSync(
            calendar=calendar,
            archive=RosterArchive(at(Source.SURVEILLANCE)),
            store=RepositoryStatusStore(factory),
            offline=offline,
        ),
        fno_ban=FnoBanSync(
            calendar=calendar,
            archive=FnoBanArchive(at(Source.FNO_BAN)),
            store=RepositoryBanStore(factory),
            offline=offline,
        ),
        price_bands=PriceBandSync(
            calendar=calendar,
            archive=BandListArchive(at(Source.PRICE_BANDS)),
            store=RepositoryBandStore(factory),
            offline=offline,
        ),
        cas=CasSync(
            calendar=calendar,
            archive=MasterArchive(at(Source.CAS)),
            store=RepositoryCasStore(factory),
            offline=offline,
        ),
        held=held,
    )


def data_sync_spec(stage: DataSyncStage, *, deadline: dt.time = DEADLINE) -> StageSpec:
    """The stage as the pipeline runs it: required - nothing is built on a
    morning whose data is not there."""
    return StageSpec(STAGE, deadline, stage, required=True)
