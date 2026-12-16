"""The 06:30 universe: the day's base list, its sectors and its hard filters (E11-S03).

MASTER_REFERENCE.md 7.1's second stage, after the data sync (E11-S02). For
trade date T, in this order:

1. the base universe (``universe.base``, E07-S01), resolved against the
   instrument master's active symbols - the index's constituent file, the
   broker's NFO list for ``fno`` (only with a broker session), or
   ``custom_symbols``;
2. that list compared with the last universe this stage built for the same
   base (:func:`~algotrader.premarket.universe.reconstitution`) - before
   anything is written;
3. the sectors of the Nifty 500 file written to the master (E07-S07) - from
   the same download as the base when the base is the Nifty 500;
4. every hard filter applied (E07-S02) and each verdict stored in
   ``universe_filter``, replacing T's.

## The design record

**The decision.** What the day cannot be built on stops it; what the owner
must look at is alerted, and the day goes on. The stage FAILS - a required
stage, so the day stops - on a base that does not load (a file of the wrong
shape, a count far from the index's, a stale master, base ``fno`` with no
broker session), on a reconstitution no index makes (names added plus names
removed more than ``max(4, 20%)`` of the last list), and on anything the
filters cannot judge (a session the store lacks, a trade date that is not a
session) - each before T's verdicts are written. It COMPLETES, with one
ATTENTION alert each, when fewer stocks survive than the floor (each verdict
is the data's answer, and stored), when the Nifty 500 file's sectors are
refused (nothing is written; the stored sectors stand), and when a surviving
base stock's adjusted history moved beyond its band on the last session with
no recorded action - carried and named, not excluded (E07-S08 excludes it).

**The alternatives rejected.**

* *Fail on too few survivors.* A smaller universe trades fewer names, never
  riskier ones: excluding more is the safe direction. The floor (E07-S02, 25%)
  catches a source that wrote wrong flags - a person reads that; a stopped day
  helps nobody.
* *Fail on a refused sector file.* The refusal writes nothing, and yesterday's
  sectors are today's for every stock NSE did not move. A bulk reclassification
  is checked by a person before it is believed (``scripts/sync_sectors.py
  --accept-reclassifications``); the stage never accepts one itself.
* *Exclude a level-shifted stock here, for the day.* ``universe_filter`` allows
  only the ten filters' names (a CHECK), so the exclusion would live in this
  output and nowhere ``filter_universe.py --why`` looks: two records that
  disagree. And one day is the wrong length - the check judges one session a
  morning, so the move leaves the list tomorrow while it stays in every 20- and
  50-session window the score reads. That filter is E07-S08, and the scoring
  stage (E11-S09), the first to read the survivors, depends on it.
* *Compare with the previous session's universe only.* A morning the pipeline
  did not run would switch the check off for the next. The last completed
  universe, whatever its date, for the same base: a changed ``universe.base``
  is not a reconstitution, and is said so.
* *Download the Nifty 500 file twice* (base and sectors): niftyindices.com
  answered HTML after three requests in a row (SIT-010), and two downloads can
  be two different files. :func:`once` serves both reads from one, for one run
  only - a stage that kept it would read yesterday's file tomorrow.

**The failure it prevents.** The Nifty Next 50's file served for the Nifty
50's - the right shape and size, every name different - building a universe
of fifty stocks nobody chose, with nothing to say so. And a day that fails at
08:00 for want of a list it could have refused at 06:30.

**What would make this wrong.** An index review changing more than a fifth of
its names at once (none has; the refusal would stop every day until the base
is changed). The survivor floor's calibration (one day, 157 of 200 - E07-S02).
A stage after this one reading the survivors before E07-S08 exists.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Protocol

from algotrader.common.config import UniverseConfig
from algotrader.common.logging import redact
from algotrader.common.text import escape_controls, one_safe_line
from algotrader.premarket.data_sync import STAGE as DATA_SYNC
from algotrader.premarket.hard_filters import FilterReport
from algotrader.premarket.pipeline import (
    AlertKind,
    AlertSink,
    PipelineAlert,
    StageContext,
    StageSpec,
)
from algotrader.premarket.sectors import SectorStore, SectorSync
from algotrader.premarket.universe import (
    BaseUniverse,
    IndexBase,
    UniverseSourceError,
    fetch_index_file,
    load_base_universe,
    reconstitution,
)

if TYPE_CHECKING:
    from algotrader.common.calendar import MarketCalendar
    from algotrader.common.db.premarket_runs import PremarketRunRepository

__all__ = [
    "DEADLINE",
    "NAMED",
    "STAGE",
    "UniverseStage",
    "UniverseStageError",
    "build_universe_stage",
    "once",
    "universe_spec",
]

log = logging.getLogger(__name__)

#: The stage's name in ``premarket_checkpoint``.
STAGE: Final = "universe"
#: When it must have finished (IST): the analysis stage is at 07:30.
DEADLINE: Final = dt.time(7, 30)
#: Symbols named per list in an alert and the output; the rest are counted.
NAMED: Final = 8

#: A constituent file's fetcher: ``universe.fetch_index_file``'s shape.
Fetch = Callable[[IndexBase, str], bytes]
#: The broker's NFO instrument list (a base of ``fno`` only).
NfoRows = Callable[[], Iterable[Mapping[str, Any]]]
#: The last universe this stage completed before a trade date: its date and
#: its output as stored (judged here) - ``None`` when there is none.
Previous = Callable[[dt.date], Awaitable[tuple[dt.date, Any] | None]]


class UniverseStageError(Exception):
    """The day's universe cannot be built; the message says why."""

    def __init__(self, message: str) -> None:
        super().__init__(one_safe_line(message))


class _Filters(Protocol):
    async def read(self, symbols: Iterable[str], *, trade_date: dt.date) -> FilterReport: ...


def once(fetch: Fetch) -> Fetch:
    """``fetch``, answering each (index, source) from its first answer: the
    base universe and the sector sync read the Nifty 500 file from ONE
    download. A failure is not kept - the next read asks again."""
    served: dict[tuple[str, str], bytes] = {}

    def memo(base: IndexBase, source: str) -> bytes:
        key = (base, source)
        if key not in served:
            served[key] = fetch(base, source)
        return served[key]

    return memo


def _safe(symbol: str) -> str:
    """A symbol for an alert or the output: one from a file off the internet,
    or from a stored record, is escaped and cut, as the data sync's are."""
    return escape_controls(symbol)[:40]


def _named(symbols: Sequence[str], limit: int = NAMED) -> list[str]:
    return [_safe(s) for s in symbols[:limit]]


def _listing(symbols: Sequence[str]) -> str:
    more = len(symbols) - NAMED
    return ", ".join(_named(symbols)) + (f" and {more} more" if more > 0 else "")


def _earlier_base(output: Any) -> tuple[str, tuple[str, ...]] | None:
    """An earlier universe's base name and symbols, from its stored output -
    ``None`` when the record does not say them."""
    base = output.get("base") if isinstance(output, Mapping) else None
    if not isinstance(base, Mapping):
        return None
    name, symbols = base.get("name"), base.get("symbols")
    if not isinstance(name, str) or not isinstance(symbols, list) or not symbols:
        return None
    if not all(isinstance(s, str) for s in symbols):
        return None
    return name, tuple(symbols)


def _level_shifts(synced: Mapping[str, Any]) -> tuple[list[str], int]:
    """The data sync's level-shifted stocks, and how many it counted beyond
    those it named. Its output is this stage's contract: one that does not
    say them is refused, never read as "none"."""
    named = synced.get("level_shifts")
    sources = synced.get("sources")
    check = sources.get("bar_check") if isinstance(sources, Mapping) else None
    counted = check.get("level_shifts") if isinstance(check, Mapping) else None
    if (
        not isinstance(named, list)
        or not all(isinstance(s, str) for s in named)
        or not isinstance(counted, int)
        or isinstance(counted, bool)
    ):
        raise UniverseStageError(
            f"the {DATA_SYNC} output does not say which stocks' bars shifted; "
            f"the universe is not built on an account it cannot read"
        )
    return named, max(0, counted - len(named))


@dataclass(frozen=True, kw_only=True)
class UniverseStage:
    """The 06:30 stage (``premarket.pipeline.Stage``). Build it with
    :func:`build_universe_stage`; tests build it from doubles."""

    config: UniverseConfig
    #: The instrument master's active symbols, read when the stage runs.
    master: Callable[[], Awaitable[frozenset[str]]]
    fetch: Fetch
    #: ``None`` deliberately: no broker session this morning (B5). No default,
    #: so a composition that forgets it does not quietly lose base ``fno``.
    nfo_rows: NfoRows | None
    sector_store: SectorStore
    filters: _Filters
    #: Replaces T's stored verdicts with the report's; returns the rows written.
    store: Callable[[FilterReport], Awaitable[int]]
    previous: Previous
    alerts: AlertSink

    async def run(self, ctx: StageContext) -> Mapping[str, Any]:
        t = ctx.trade_date
        # Refused (PipelineError) unless the data sync completed for T.
        shifts, unnamed = _level_shifts(ctx.output(DATA_SYNC))
        if self.config.base == "fno" and self.nfo_rows is None:
            raise UniverseStageError(
                "base fno is the broker's NFO list, and there is no broker session this "
                "morning (B5): the day has no base universe"
            )
        fetch = once(self.fetch)  # this run's downloads, and no other run's
        master = await self.master()
        base = await asyncio.to_thread(
            load_base_universe,
            self.config,
            as_of=t,
            master=master,
            fetch=fetch,
            nfo_rows=self.nfo_rows,
        )
        attention: list[str] = []
        change = await self._reconstitution(t, base, attention)
        sectors = await self._sectors(t, fetch, attention)
        report = await self.filters.read(base.symbols, trade_date=t)
        stored = await self.store(report)
        if stored != report.base_size:
            raise UniverseStageError(
                f"stored {stored} of the {report.base_size} verdicts for {t.isoformat()}"
            )
        survivors = set(report.survivors)
        shifted = sorted(set(shifts) & set(base.symbols))
        carried = [s for s in shifted if s in survivors]
        if report.implausibly_small:
            attention.append(
                f"{len(survivors)} of {report.base_size} {base.base} stocks survive the hard "
                f"filters, fewer than {report.min_survivors}: check the day's sources before "
                f"trusting this universe"
            )
        if carried or unnamed:
            attention.append(
                f"{len(carried)} surviving stock(s) moved beyond the band on "
                f"{report.session.isoformat()} with no recorded corporate action, carried "
                f"into the universe: {_listing(carried) or 'none named'}"
                + (f"; {unnamed} more level shift(s) were counted and not named" if unnamed else "")
            )
        for line in attention:
            await self._attention(t, line)
        log.info(
            "universe %s: %s %d stocks, %d survive (%s)",
            t,
            base.base,
            len(base),
            len(survivors),
            ", ".join(report.pending) or "final",
        )
        return {
            "trade_date": t.isoformat(),
            "session": report.session.isoformat(),
            "base": {
                "name": base.base,
                "source": base.source,
                "size": len(base),
                "symbols": list(base.symbols),
                "unresolved": len(base.unresolved),
                "unresolved_named": _named(base.unresolved),
                "placeholders": _named(base.placeholders),
            },
            "reconstitution": change,
            "sectors": sectors,
            "filters": {
                "judged": report.base_size,
                "survivors": len(survivors),
                "min_survivors": report.min_survivors,
                "implausibly_small": report.implausibly_small,
                "disabled": list(report.disabled),
                "pending": list(report.pending),
                "not_in_master": len(report.not_in_master),
                "not_in_master_named": _named(report.not_in_master),
                "funnel": [
                    {
                        "filter": s.filter,
                        "state": s.state,
                        "fails": s.fails,
                        "remaining": s.remaining,
                    }
                    for s in report.funnel()
                ],
                "stored": stored,
            },
            "survivors": list(report.survivors),
            "level_shifted": [_safe(s) for s in shifted],
            "level_shifted_survivors": [_safe(s) for s in carried],
            "level_shifts_unnamed": unnamed,
            "attention": attention,
        }

    async def _reconstitution(
        self, t: dt.date, base: BaseUniverse, attention: list[str]
    ) -> dict[str, Any]:
        found = await self.previous(t)
        if found is None:
            return {"against": None, "why": "no earlier universe"}
        day, output = found
        earlier = _earlier_base(output)
        if earlier is None:
            attention.append(
                f"the universe of {day.isoformat()} does not say its base list; the "
                f"reconstitution was not checked"
            )
            return {"against": day.isoformat(), "why": "the earlier record is unreadable"}
        name, symbols = earlier
        if name != base.base:
            return {
                "against": day.isoformat(),
                "why": f"the base changed from {_safe(name)} to {base.base}",
            }
        change = reconstitution(symbols, base)
        if change.looks_implausible:
            # Each count on its own: the bound is on their SUM, where a
            # replacement counts twice, so "219 of the 200 names changed" was
            # true arithmetic and an impossible sentence (SIT, 16 Dec 2026).
            raise UniverseStageError(
                f"the {base.base} list changed since {day.isoformat()}: "
                f"{len(change.added)} added ({_listing(change.added) or 'none'}) and "
                f"{len(change.removed)} removed ({_listing(change.removed) or 'none'}) "
                f"against {change.previous_size} names - no reconstitution does that: the "
                f"file is another index's, or wrong"
            )
        return {
            "against": day.isoformat(),
            "added": [_safe(s) for s in change.added],
            "removed": [_safe(s) for s in change.removed],
        }

    async def _sectors(self, t: dt.date, fetch: Fetch, attention: list[str]) -> dict[str, Any]:
        try:
            found = await SectorSync(self.sector_store, fetch=fetch).run(as_of=t)
        except UniverseSourceError as exc:
            # It quotes what the server answered, and goes to the checkpoint
            # and the alert - sinks the log's filter never sees: redacted,
            # then cut (REC-003), as the frame does a failure's.
            detail = one_safe_line(redact(str(exc)))
            attention.append(f"the sectors were not synced and the stored ones stand: {detail}")
            return {"outcome": "REFUSED", "detail": detail}
        return {
            "outcome": "STORED",
            "source": found.source,
            "classified": found.classified,
            "sectors": found.sectors,
            "newly": len(found.newly),
            "reclassified": len(found.reclassified),
            "reclassified_named": [
                f"{_safe(symbol)}: {before} -> {after}"
                for symbol, before, after in found.reclassified[:NAMED]
            ],
            "unresolved": len(found.unresolved),
        }

    async def _attention(self, t: dt.date, line: str) -> None:
        log.warning("universe %s: %s", t, line)
        # An alert that cannot be sent must not stop the plan (the pipeline's
        # own rule for its alerts).
        try:
            await self.alerts.send(PipelineAlert(t, AlertKind.ATTENTION, STAGE, line))
        except Exception:
            log.exception("a universe alert could not be sent")


# ---------------------------------------------------------------------------
# The composition
# ---------------------------------------------------------------------------


def build_universe_stage(
    factory: Any,
    calendar: MarketCalendar,
    config: UniverseConfig,
    *,
    runs: PremarketRunRepository,
    alerts: AlertSink,
    nfo_rows: NfoRows | None,
    fetch: Fetch = fetch_index_file,
) -> UniverseStage:
    """The stage over the real readers: one session factory (the services'
    login - the process checks it, as every service entrypoint does), the
    pipeline's own checkpoint store for the last universe, and the pipeline's
    alert sink."""
    from algotrader.common.db.engine import read_only
    from algotrader.common.db.repositories import InstrumentRepository
    from algotrader.premarket.hard_filters import HardFilterReader, store_report
    from algotrader.premarket.sectors import RepositorySectorStore

    async def master() -> frozenset[str]:
        async with read_only(factory) as session:
            return await InstrumentRepository(session).active_symbols()

    async def previous(t: dt.date) -> tuple[dt.date, Any] | None:
        return await runs.latest_output(STAGE, before=t)

    async def store(report: FilterReport) -> int:
        return await store_report(factory, report)

    return UniverseStage(
        config=config,
        master=master,
        fetch=fetch,
        nfo_rows=nfo_rows,
        sector_store=RepositorySectorStore(factory),
        filters=HardFilterReader(factory, calendar, config.hard_filters),
        store=store,
        previous=previous,
        alerts=alerts,
    )


def universe_spec(stage: UniverseStage, *, deadline: dt.time = DEADLINE) -> StageSpec:
    """The stage as the pipeline runs it: required - nothing is scored without
    a universe."""
    return StageSpec(STAGE, deadline, stage, required=True)
