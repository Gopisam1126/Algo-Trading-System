"""E07-S07: NSE's sector vocabulary and the sector sync, against the real file.

The Nifty 500 constituent file and Kite's NSE symbol list are the ones read on
22 Nov 2026 (``tests/fixtures/universe``). Every refusal here is checked to
write nothing: a refused file must leave the stored sectors as they were.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import logging
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from algotrader.common.sectors import NSE_SECTORS, canonical_sector
from algotrader.premarket.sectors import (
    MAX_NAMED,
    MAX_RECLASSIFIED,
    MIN_SECTORS,
    SECTOR_INDEX,
    SectorReport,
    SectorSourceError,
    SectorSync,
    classify,
)
from algotrader.premarket.universe import (
    HEADER,
    SOURCES,
    UniverseSourceError,
    parse_constituents,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "universe"
NIFTY500 = (FIXTURES / "ind_nifty500list.csv").read_bytes()
MASTER = frozenset(
    line
    for line in (FIXTURES / "nse_eq_symbols_20261122.txt").read_text("utf-8").splitlines()
    if line and not line.startswith("#")
)
AS_OF = dt.date(2026, 11, 22)


def _rows() -> list[list[str]]:
    return list(csv.reader(io.StringIO(NIFTY500.decode("utf-8-sig"))))[1:]


def _file(rows: list[list[str]]) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(HEADER)
    writer.writerows(rows)
    return out.getvalue().encode("utf-8")


def _with_industry(change: Mapping[str, str]) -> bytes:
    """The real file with the named symbols' Industry replaced."""
    rows = _rows()
    for row in rows:
        if row[2] in change:
            row[1] = change[row[2]]
    return _file(rows)


class FakeStore:
    """The repository's contract: the master's active symbols, and a write that
    returns the previous sector of each instrument it changed."""

    def __init__(self, master: frozenset[str] = MASTER, stored: dict[str, str] | None = None):
        self.master = master
        self.stored: dict[str, str] = dict(stored or {})
        self.writes = 0

    async def active_symbols(self) -> frozenset[str]:
        return self.master

    async def sectors_of(self, symbols: Iterable[str]) -> Mapping[str, str | None]:
        return {s: self.stored.get(s) for s in symbols if s in self.master}

    async def write(self, sectors: Mapping[str, str]) -> Mapping[str, str | None]:
        self.writes += 1
        changed = {s: self.stored.get(s) for s, v in sectors.items() if self.stored.get(s) != v}
        self.stored.update(sectors)
        return changed


class TestTheVocabulary:
    def test_it_is_nses_twenty_two_sectors(self) -> None:
        """NSE Indices Industry Classification Structure (March 2022): 12 macro
        sectors, 22 sectors. The file spells them without the commas."""
        assert len(NSE_SECTORS) == 22
        assert "Oil Gas & Consumable Fuels" in NSE_SECTORS
        assert "Media Entertainment & Publication" in NSE_SECTORS

    def test_every_value_in_the_real_file_is_one_of_them(self) -> None:
        industries = Counter(row[1] for row in _rows())
        assert len(industries) == 20
        assert set(industries) <= NSE_SECTORS
        assert set(NSE_SECTORS) - set(industries) == {"Forest Materials", "Utilities"}

    def test_every_name_fits_the_column(self) -> None:
        """instruments.sector is VARCHAR(64); the strategy DSL bounds a sector
        name at 64 too."""
        assert max(len(name) for name in NSE_SECTORS) <= 64

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Oil, Gas & Consumable Fuels", "Oil Gas & Consumable Fuels"),
            ("Media, Entertainment & Publication", "Media Entertainment & Publication"),
            ("  information   technology ", "Information Technology"),
            ("FINANCIAL SERVICES", "Financial Services"),
            ("Financial Services", "Financial Services"),
        ],
    )
    def test_a_respelling_is_the_same_sector(self, text: str, expected: str) -> None:
        assert canonical_sector(text) == expected

    @pytest.mark.parametrize(
        "text",
        ["IT", "Banks", "BANKS", "", "Financial Services Ltd", "Finance", "Oil", "Power & Gas"],
    )
    def test_anything_else_is_not_a_sector(self, text: str) -> None:
        """The control: a vocabulary that mapped anything would split nothing
        and protect nothing."""
        assert canonical_sector(text) is None

    @given(
        name=st.sampled_from(sorted(NSE_SECTORS)),
        separator=st.sampled_from([" ", "  ", ", ", " ,", "	"]),
        edge=st.sampled_from(["", " ", ",", " , "]),
        upper=st.booleans(),
    )
    def test_commas_whitespace_and_case_never_distinguish(
        self, name: str, separator: str, edge: str, upper: bool
    ) -> None:
        text = edge + separator.join(name.split(" ")) + edge
        assert canonical_sector(text.upper() if upper else text) == name


class TestClassify:
    def test_the_real_file_classifies_every_constituent_the_master_lists(self) -> None:
        found = classify(
            parse_constituents(NIFTY500, base=SECTOR_INDEX), master=MASTER, as_of=AS_OF
        )
        assert len(found.sectors) == 500
        assert found.placeholders == ("DUMMYHEG",)
        assert found.unresolved == ()
        assert len(set(found.sectors.values())) == 20
        assert found.sectors["INFY"] == "Information Technology"
        assert found.sectors["HDFCBANK"] == "Financial Services"
        assert found.sectors["RELIANCE"] == "Oil Gas & Consumable Fuels"

    def test_a_constituent_outside_eq_is_classified_under_its_kite_symbol(self) -> None:
        """The BE and RR constituents are SYMBOL-SERIES at Kite (E07-S01)."""
        outside = {
            f"{row[2]}-{row[3]}": row[1] for row in _rows() if row[3] not in ("EQ",) and row[2]
        }
        assert len(outside) == 5
        found = classify(
            parse_constituents(NIFTY500, base=SECTOR_INDEX), master=MASTER, as_of=AS_OF
        )
        for symbol, industry in outside.items():
            assert found.sectors[symbol] == industry

    def test_a_sector_outside_nses_list_refuses_the_file(self) -> None:
        raw = _with_industry({"INFY": "Software"})
        with pytest.raises(SectorSourceError, match=r"'Software' for INFY"):
            classify(parse_constituents(raw, base=SECTOR_INDEX), master=MASTER, as_of=AS_OF)

    def test_the_refusal_counts_every_unknown_value(self) -> None:
        raw = _with_industry({"INFY": "Software", "TCS": "Software", "WIPRO": "IT Services"})
        with pytest.raises(SectorSourceError, match=r"^3 constituent\(s\)"):
            classify(parse_constituents(raw, base=SECTOR_INDEX), master=MASTER, as_of=AS_OF)

    def test_the_structure_documents_spelling_is_accepted(self) -> None:
        """NSE's own document writes the commas; a file that did would be the
        same sector, stored in the vocabulary's one spelling."""
        raw = _with_industry({"RELIANCE": "Oil, Gas & Consumable Fuels"})
        found = classify(parse_constituents(raw, base=SECTOR_INDEX), master=MASTER, as_of=AS_OF)
        assert found.sectors["RELIANCE"] == "Oil Gas & Consumable Fuels"

    def test_a_file_that_lost_its_classification_is_refused(self) -> None:
        rows = _rows()
        for row in rows:
            row[1] = "Financial Services"
        with pytest.raises(SectorSourceError, match="1 sector"):
            classify(parse_constituents(_file(rows), base=SECTOR_INDEX), master=MASTER, as_of=AS_OF)

    @pytest.mark.parametrize(
        ("distinct", "refused"), [(MIN_SECTORS, False), (MIN_SECTORS - 1, True)]
    )
    def test_the_bound_on_distinct_sectors(self, distinct: int, refused: bool) -> None:
        """Exactly at the bound passes; one fewer is refused."""
        industries = sorted({row[1] for row in _rows()})
        keep, bucket = industries[: distinct - 1], industries[-1]
        rows = _rows()
        for row in rows:
            if row[1] not in keep:
                row[1] = bucket
        assert len({row[1] for row in rows}) == distinct
        constituents = parse_constituents(_file(rows), base=SECTOR_INDEX)
        if refused:
            with pytest.raises(SectorSourceError, match=f"{distinct} sector"):
                classify(constituents, master=MASTER, as_of=AS_OF)
        else:
            assert (
                len(set(classify(constituents, master=MASTER, as_of=AS_OF).sectors.values()))
                == distinct
            )

    def test_a_stale_master_is_refused_as_the_universe_refuses_it(self) -> None:
        """Resolution is build_base_universe's: more than 5% unresolved is a
        stale master, not a smaller classification."""
        members = [f"{r[2]}" for r in _rows() if r[3] == "EQ"][:40]
        with pytest.raises(UniverseSourceError, match="stale or wrong"):
            classify(
                parse_constituents(NIFTY500, base=SECTOR_INDEX),
                master=MASTER - set(members),
                as_of=AS_OF,
            )


class TestTheSync:
    async def test_the_first_run_classifies_and_the_second_changes_nothing(self) -> None:
        store = FakeStore()
        sync = SectorSync(store)
        first = await sync.run(as_of=AS_OF, raw=NIFTY500, source="saved")
        assert (first.classified, first.sectors, len(first.newly)) == (500, 20, 500)
        assert first.reclassified == () and first.unchanged == 0
        second = await sync.run(as_of=AS_OF, raw=NIFTY500, source="saved")
        assert (second.classified, len(second.newly), second.reclassified) == (500, 0, ())
        assert second.unchanged == 500

    async def test_a_reclassification_is_named_and_logged(self, caplog) -> None:
        store = FakeStore(stored={"INFY": "Financial Services"})
        with caplog.at_level(logging.WARNING, logger="algotrader.premarket.sectors"):
            report = await SectorSync(store).run(as_of=AS_OF, raw=NIFTY500)
        assert report.reclassified == (("INFY", "Financial Services", "Information Technology"),)
        assert len(report.newly) == 499
        assert store.stored["INFY"] == "Information Technology"
        assert "NSE reclassified INFY: Financial Services -> Information Technology" in caplog.text
        assert "reclassified INFY: Financial Services -> Information Technology" in report.render()

    async def test_a_refused_file_writes_nothing(self) -> None:
        store = FakeStore(stored={"INFY": "Information Technology"})
        with pytest.raises(SectorSourceError, match="name a sector that is not one"):
            await SectorSync(store).run(as_of=AS_OF, raw=_with_industry({"TCS": "Software"}))
        assert store.writes == 0
        assert store.stored == {"INFY": "Information Technology"}

    async def test_a_file_that_is_not_the_file_writes_nothing(self) -> None:
        store = FakeStore()
        with pytest.raises(UniverseSourceError, match="header"):
            await SectorSync(store).run(as_of=AS_OF, raw=b"<html><body>busy</body></html>")
        assert store.writes == 0

    async def test_the_mirror_serves_when_the_publisher_answers_html(self) -> None:
        """SIT-010's fallback, the same as the base universe's: the shared
        fetch reads the same file the same way."""
        asked: list[str] = []

        def fetch(base: str, source: str) -> bytes:
            asked.append(source)
            assert base == SECTOR_INDEX
            return b"<html>home page</html>" if source == SOURCES[0] else NIFTY500

        report = await SectorSync(FakeStore(), fetch=fetch).run(as_of=AS_OF)
        assert asked == list(SOURCES)
        assert report.source == SOURCES[1].format(base=SECTOR_INDEX)
        assert report.classified == 500

    async def test_no_source_serving_the_file_writes_nothing(self) -> None:
        store = FakeStore()

        def fetch(base: str, source: str) -> bytes:
            return b"<html>no</html>"

        with pytest.raises(UniverseSourceError, match="no source served the nifty500 file"):
            await SectorSync(store, fetch=fetch).run(as_of=AS_OF)
        assert store.writes == 0

    async def test_the_master_it_resolves_against_is_the_stores(self) -> None:
        """A constituent the master does not list is named, not written."""
        missing = {"INFY", "TCS"}
        store = FakeStore(master=MASTER - missing)
        report = await SectorSync(store).run(as_of=AS_OF, raw=NIFTY500)
        assert report.unresolved == ("INFY", "TCS")
        assert report.classified == 498
        assert not missing & set(store.stored)
        assert "Not in the instrument master (2): INFY, TCS" in report.render()


def _moved(n: int) -> dict[str, str]:
    """``n`` classified constituents stored under a sector that is not the
    file's: what the file would move."""
    found = classify(parse_constituents(NIFTY500, base=SECTOR_INDEX), master=MASTER, as_of=AS_OF)
    picked = sorted(found.sectors)[:n]
    return {s: "Power" if found.sectors[s] != "Power" else "Realty" for s in picked}


class TestTheReclassificationBound:
    """STRIDE (tampering): a file that moves many names between REAL sectors
    passes the vocabulary and the distinct-sector bound and loosens the cap
    silently. More than MAX_RECLASSIFIED in one run is refused unless the
    operator has checked NSE's classification and says so."""

    async def test_at_the_bound_it_is_written(self) -> None:
        store = FakeStore(stored=_moved(MAX_RECLASSIFIED))
        report = await SectorSync(store).run(as_of=AS_OF, raw=NIFTY500)
        assert len(report.reclassified) == MAX_RECLASSIFIED
        assert store.writes == 1

    async def test_one_over_it_is_refused_and_nothing_written(self) -> None:
        stored = _moved(MAX_RECLASSIFIED + 1)
        store = FakeStore(stored=stored)
        with pytest.raises(SectorSourceError, match=f"{MAX_RECLASSIFIED + 1} instruments would"):
            await SectorSync(store).run(as_of=AS_OF, raw=NIFTY500)
        assert store.writes == 0
        assert store.stored == stored

    async def test_the_operator_can_accept_it(self) -> None:
        store = FakeStore(stored=_moved(MAX_RECLASSIFIED + 1))
        report = await SectorSync(store).run(
            as_of=AS_OF, raw=NIFTY500, accept_reclassifications=True
        )
        assert len(report.reclassified) == MAX_RECLASSIFIED + 1

    async def test_a_first_classification_is_not_a_reclassification(self) -> None:
        """500 names gaining a sector move none: the bound is about names that
        HAD one."""
        report = await SectorSync(FakeStore()).run(as_of=AS_OF, raw=NIFTY500)
        assert len(report.newly) == 500


class TestTheReport:
    def test_it_bounds_what_it_names(self) -> None:
        many = tuple((f"S{i:03d}", "Power", "Realty") for i in range(MAX_NAMED + 7))
        report = SectorReport(
            source="saved",
            classified=500,
            sectors=20,
            newly=(),
            reclassified=many,
            unresolved=tuple(f"U{i:03d}" for i in range(MAX_NAMED + 3)),
            placeholders=("DUMMYHEG",),
        )
        text = report.render()
        assert text.count("reclassified S") == MAX_NAMED
        assert "... and 7 more" in text
        assert "U019" in text and f"U{MAX_NAMED:03d}" not in text and "and 3 more" in text
        assert "Placeholders, not yet listed: DUMMYHEG" in text
        assert text.splitlines()[0] == (
            f"Sectors from saved: 500 instrument(s) in 20 sector(s); 0 newly classified, "
            f"{MAX_NAMED + 7} reclassified, {500 - MAX_NAMED - 7} unchanged"
        )
