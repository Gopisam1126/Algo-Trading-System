"""Sector classification for the instrument master (E07-S07).

Risk check 9 caps the capital in any one sector, and refuses a candidate - or,
for a held position, every candidate - whose instrument has no sector. Until
this module nothing wrote ``instruments.sector`` (the broker's dump has no such
field), so the check refused every signal as "sector unknown" and the cap had
never judged a real sector.

## The design record

**The decision.** ``instruments.sector`` is written from the Nifty 500
constituent file's ``Industry`` column - NSE's own sector, one of the 22 in
``common/sectors.py`` - for every constituent the instrument master lists, by
this step and nothing else, whatever ``universe.base`` is.

**The alternatives rejected.**

* *The configured base's own file.* The default base (Nifty 200) would classify
  200 names, an F&O or custom base none. The Nifty 500 holds every Nifty
  50/100/200 constituent and 217 of the 218 F&O stocks (22 Nov 2026).
* *The instrument sync.* Kite's dump states no sector, and a second writer of
  the column is how the sync came to erase it every morning. The repository
  now refuses a sector in an upsert.
* *Clearing the sector of a name that leaves the file.* A reconstitution does
  not change what a company does, and a held position whose sector went NULL
  would make the check refuse every new entry. A name keeps its last sector;
  a reclassification by NSE replaces it, and the report names it.
* *NSE's per-symbol quote pages* (the industry and basic-industry levels): a
  request per symbol to a site that limits automated clients, for a finer label
  that makes the cap looser, not tighter (``common/sectors.py``).

**The failure it prevents.** The cap refusing every signal, and the three
quieter failures a producer brings: a second spelling of a sector, which splits
the cap in two (refused - the vocabulary); a broken file that puts every name in
a few giant "sectors", which makes it bind on everything (refused - fewer than
``MIN_SECTORS``); and a file that moves many names between REAL sectors, which
passes both and loosens the cap with no error - banks filed under "Power"
(refused - more than ``MAX_RECLASSIFIED`` at once, unless the operator has
checked NSE's classification and says so; QA-SEC-46). Every refusal writes
nothing, so the stored sectors stand.

**What would make this wrong.** NSE's annual review renaming or adding a sector
(the refusal names it; update ``common/sectors.py``); NSE Indices changing the
file (its header is asserted exactly); a base reaching outside the Nifty 500 -
UJJIVANSFB, an F&O stock on 22 Nov 2026, is not in it and stays unclassified,
which the check refuses rather than guesses; or the owner wanting a finer level
for the cap, which is a business decision.

**When it runs.** After the 05:30 instrument sync and before the day's
universe is used - the pre-market's 06:30 stage, which E11-S01 composes.
Until then, ``scripts/sync_sectors.py``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Protocol

from algotrader.common.sectors import canonical_sector
from algotrader.common.text import one_safe_line
from algotrader.premarket.universe import (
    Constituent,
    IndexBase,
    UniverseSourceError,
    build_base_universe,
    fetch_constituents,
    fetch_index_file,
    parse_constituents,
)

__all__ = [
    "MAX_RECLASSIFIED",
    "MIN_SECTORS",
    "SECTOR_INDEX",
    "Classification",
    "RepositorySectorStore",
    "SectorReport",
    "SectorSourceError",
    "SectorStore",
    "SectorSync",
    "classify",
]

log = logging.getLogger(__name__)

#: The file every sector is read from, whatever the configured base.
SECTOR_INDEX: Final = "nifty500"

#: The Nifty 500 spanned 20 of NSE's 22 sectors on 22 Nov 2026. Fewer than this
#: and the file has lost its classification.
MIN_SECTORS: Final = 15

#: Classified names that may move sector in one run. NSE reviews its
#: classification once a year and moves a company when its business changes; a
#: file moving more than this (5% of the Nifty 500) at once is checked by a
#: person before it is believed. An assumption, not a measurement: no history
#: of NSE's reclassifications was found to size it from.
MAX_RECLASSIFIED: Final = 25

#: Names listed in a report line before the rest are counted.
MAX_NAMED: Final = 20


class SectorSourceError(UniverseSourceError):
    """The file's classification cannot be trusted. Nothing is written."""


@dataclass(frozen=True)
class Classification:
    """What one constituent file says, resolved against the master."""

    #: Kite trading symbol -> NSE sector, as ``common.sectors`` spells it.
    sectors: Mapping[str, str]
    unresolved: tuple[str, ...]
    placeholders: tuple[str, ...]


def classify(
    constituents: Iterable[Constituent], *, master: Iterable[str], as_of: dt.date
) -> Classification:
    """The Nifty 500's sectors for the instruments the master lists, or a refusal.

    Resolved by ``build_base_universe`` - the same rules as the base universe,
    so one file cannot name two different sets of instruments.
    """
    universe = build_base_universe(
        base=SECTOR_INDEX, as_of=as_of, master=master, constituents=constituents
    )
    sectors: dict[str, str] = {}
    unknown: list[tuple[str, str]] = []
    for symbol, industry in universe.industries.items():
        sector = canonical_sector(industry)
        if sector is None:
            unknown.append((symbol, industry))
        else:
            sectors[symbol] = sector
    if unknown:
        symbol, industry = unknown[0]
        raise SectorSourceError(
            one_safe_line(
                f"{len(unknown)} constituent(s) name a sector that is not one of NSE's "
                f"22 (first: {industry[:64]!r} for {symbol}); NSE's classification may "
                f"have changed - check it and update common/sectors.py"
            )
        )
    distinct = len(set(sectors.values()))
    if distinct < MIN_SECTORS:
        raise SectorSourceError(
            f"the {SECTOR_INDEX} file puts {len(sectors)} constituents in {distinct} "
            f"sector(s); it spans 20 of NSE's 22, so this file has lost its classification"
        )
    return Classification(
        sectors=sectors, unresolved=universe.unresolved, placeholders=universe.placeholders
    )


class SectorStore(Protocol):
    async def active_symbols(self) -> frozenset[str]: ...

    async def sectors_of(self, symbols: Iterable[str]) -> Mapping[str, str | None]:
        """The stored sector of each named instrument the master lists."""
        ...

    async def write(self, sectors: Mapping[str, str]) -> Mapping[str, str | None]:
        """Write ``sectors``; return ``{symbol: previous}`` for each that changed."""
        ...


@dataclass(frozen=True)
class SectorReport:
    source: str
    #: Constituents in the master, each now carrying the file's sector.
    classified: int
    #: Distinct sectors among them.
    sectors: int
    #: Had no sector before this run.
    newly: tuple[str, ...]
    #: (symbol, before, after): NSE moved them.
    reclassified: tuple[tuple[str, str, str], ...]
    unresolved: tuple[str, ...]
    placeholders: tuple[str, ...]

    @property
    def unchanged(self) -> int:
        return self.classified - len(self.newly) - len(self.reclassified)

    def render(self) -> str:
        lines = [
            f"Sectors from {self.source}: {self.classified} instrument(s) in "
            f"{self.sectors} sector(s); {len(self.newly)} newly classified, "
            f"{len(self.reclassified)} reclassified, {self.unchanged} unchanged"
        ]
        for symbol, before, after in self.reclassified[:MAX_NAMED]:
            lines.append(f"  reclassified {symbol}: {before} -> {after}")
        if len(self.reclassified) > MAX_NAMED:
            lines.append(f"  ... and {len(self.reclassified) - MAX_NAMED} more")
        if self.unresolved:
            more = len(self.unresolved) - MAX_NAMED
            lines.append(
                f"Not in the instrument master ({len(self.unresolved)}): "
                + ", ".join(self.unresolved[:MAX_NAMED])
                + (f" and {more} more" if more > 0 else "")
            )
        if self.placeholders:
            lines.append("Placeholders, not yet listed: " + ", ".join(self.placeholders))
        return "\n".join(lines)


class SectorSync:
    """Reads the Nifty 500 file and writes its sectors through a :class:`SectorStore`."""

    def __init__(
        self,
        store: SectorStore,
        *,
        fetch: Callable[[IndexBase, str], bytes] = fetch_index_file,
    ) -> None:
        self._store = store
        self._fetch = fetch

    async def run(
        self,
        *,
        as_of: dt.date,
        raw: bytes | None = None,
        source: str = "",
        accept_reclassifications: bool = False,
    ) -> SectorReport:
        """Classify the master from the file, fetched - or ``raw``, a saved copy.

        Raises :class:`UniverseSourceError` (a :class:`SectorSourceError` for
        the classification itself) before anything is written.
        ``accept_reclassifications`` is the operator saying a bulk move was
        checked against NSE's classification; nothing sets it automatically.
        """
        if raw is None:
            constituents, source = await asyncio.to_thread(
                fetch_constituents, SECTOR_INDEX, fetch=self._fetch
            )
        else:
            constituents = parse_constituents(raw, base=SECTOR_INDEX)
        master = await self._store.active_symbols()
        found = classify(constituents, master=master, as_of=as_of)
        stored = await self._store.sectors_of(found.sectors)
        moving = [
            (symbol, before, found.sectors[symbol])
            for symbol in sorted(found.sectors)
            if (before := stored.get(symbol)) is not None and before != found.sectors[symbol]
        ]
        if len(moving) > MAX_RECLASSIFIED and not accept_reclassifications:
            symbol, before, after = moving[0]
            raise SectorSourceError(
                f"{len(moving)} instruments would move sector at once, more than "
                f"{MAX_RECLASSIFIED} (first: {symbol} {before} -> {after}); a file that "
                f"changed this much is checked before it is believed - if NSE's "
                f"classification did change, re-run with --accept-reclassifications"
            )
        changed = await self._store.write(found.sectors)
        reclassified = tuple(
            (symbol, before, found.sectors[symbol])
            for symbol, before in sorted(changed.items())
            if before is not None
        )
        report = SectorReport(
            source=source,
            classified=len(found.sectors),
            sectors=len(set(found.sectors.values())),
            newly=tuple(sorted(s for s, before in changed.items() if before is None)),
            reclassified=reclassified,
            unresolved=found.unresolved,
            placeholders=found.placeholders,
        )
        log.info(
            "sectors: %d instruments in %d sectors from %s (%d new, %d reclassified)",
            report.classified,
            report.sectors,
            source,
            len(report.newly),
            len(report.reclassified),
        )
        for symbol, before, after in reclassified[:MAX_NAMED]:
            # A reclassification moves a held position between sector totals.
            log.warning("NSE reclassified %s: %s -> %s", symbol, before, after)
        return report


class RepositorySectorStore:
    """:class:`SectorStore` over the real tables: one transaction per write."""

    def __init__(self, factory: Any) -> None:
        self._factory = factory

    async def active_symbols(self) -> frozenset[str]:
        from algotrader.common.db.engine import read_only
        from algotrader.common.db.repositories import InstrumentRepository

        async with read_only(self._factory) as session:
            return await InstrumentRepository(session).active_symbols()

    async def sectors_of(self, symbols: Iterable[str]) -> Mapping[str, str | None]:
        from algotrader.common.db.engine import read_only
        from algotrader.common.db.repositories import InstrumentRepository

        async with read_only(self._factory) as session:
            return await InstrumentRepository(session).sectors_of(symbols)

    async def write(self, sectors: Mapping[str, str]) -> Mapping[str, str | None]:
        from algotrader.common.db.engine import unit_of_work
        from algotrader.common.db.repositories import InstrumentRepository

        async with unit_of_work(self._factory) as session:
            return await InstrumentRepository(session).set_sectors(sectors)
