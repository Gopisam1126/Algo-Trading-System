"""E11-S03: the 06:30 universe - the base list, its sectors and its hard filters.

The base universe and the sector sync are the REAL modules over NSE's own
constituent files of 22 Nov 2026 and the master of that day
(``tests/fixtures/universe``); the fetch, the sector store, the filter reader,
the verdict store and the last universe are doubles that record what they were
asked, so a test controls one input at a time. The stage runs on its own and
through the real pipeline frame over the frame tests' ``MemoryStore``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from algotrader.common.calendar import IST
from algotrader.common.config import UniverseConfig
from algotrader.common.weekly import StoreGapError
from algotrader.premarket import universe_stage as module
from algotrader.premarket.data_sync import STAGE as DATA_SYNC
from algotrader.premarket.hard_filters import (
    FILTERS,
    PRE_OPEN,
    Exclusion,
    FilterReport,
    HardFilterError,
    HardFilterReader,
    Verdict,
    report_for,
)
from algotrader.premarket.pipeline import (
    AlertKind,
    PipelineAlert,
    PipelineError,
    PremarketPipeline,
    RunStatus,
    StageContext,
    StageSpec,
    StageStatus,
)
from algotrader.premarket.sectors import MAX_RECLASSIFIED, classify
from algotrader.premarket.universe import (
    SOURCES,
    UniverseSourceError,
    load_base_universe,
    parse_constituents,
)
from algotrader.premarket.universe_stage import (
    DEADLINE,
    NAMED,
    STAGE,
    UniverseStage,
    UniverseStageError,
    build_universe_stage,
    once,
    universe_spec,
)
from tests.unit.test_premarket_pipeline import CAL, Clock, MemoryStore
from tests.unit.test_sectors import FakeStore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "universe"
MASTER = frozenset(
    line
    for line in (FIXTURES / "nse_eq_symbols_20261122.txt").read_text("utf-8").splitlines()
    if line and not line.startswith("#")
)
T = dt.date(2026, 12, 15)  # a Tuesday
SESSION = dt.date(2026, 12, 14)
EARLIER = dt.date(2026, 12, 14)
HTML = b"<!DOCTYPE html><html><body>Access Denied</body></html>"
SPREAD = tuple(name for name in FILTERS if name in PRE_OPEN)


def _file(base: str) -> bytes:
    return (FIXTURES / f"ind_{base}list.csv").read_bytes()


def _nfo() -> list[dict[str, Any]]:
    import csv

    with (FIXTURES / "nfo_futures_20261122.csv").open(encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _oracle(base: str, **kw: Any) -> tuple[str, ...]:
    """The base universe as E07-S01's loader builds it, alone."""
    config = UniverseConfig(base=base, **kw)  # type: ignore[arg-type]
    return load_base_universe(
        config, as_of=T, master=MASTER, fetch=lambda b, _s: _file(b), nfo_rows=_nfo
    ).symbols


def _moved_sectors(n: int) -> dict[str, str]:
    """``n`` stored sectors the Nifty 500 file would each move."""
    real = classify(parse_constituents(_file("nifty500"), base="nifty500"), master=MASTER,
                    as_of=T).sectors  # fmt: skip
    return {s: ("Power" if real[s] == "Realty" else "Realty") for s in sorted(real)[:n]}


def _synced(shifts: Iterable[str] = (), counted: int | None = None) -> dict[str, Any]:
    named = list(shifts)
    return {
        "trade_date": T.isoformat(),
        "session": SESSION.isoformat(),
        "level_shifts": named,
        "sources": {"bar_check": {"outcome": "CLEAN", "level_shifts": counted or len(named)}},
    }


class Fetcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.html: set[tuple[str, str]] = set()
        self.raises: dict[tuple[str, str], Exception] = {}

    def __call__(self, base: str, source: str) -> bytes:
        self.calls.append((base, source))
        if (base, source) in self.raises:
            raise self.raises[(base, source)]
        if (base, source) in self.html:
            return HTML
        return _file(base)


class Filters:
    """The filter reader: every stock survives unless ``excluded`` names it."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], dt.date]] = []
        self.excluded: dict[str, str] = {}
        self.raises: Exception | None = None

    async def read(self, symbols: Iterable[str], *, trade_date: dt.date) -> FilterReport:
        names = tuple(symbols)
        self.calls.append((names, trade_date))
        if self.raises is not None:
            raise self.raises
        verdicts = {
            s: Verdict(
                s,
                (Exclusion("min_price", self.excluded[s]),) if s in self.excluded else (),
                SPREAD,
            )
            for s in names
        }
        return report_for(trade_date, SESSION, verdicts, UniverseConfig().hard_filters)


@dataclass
class World:
    config: UniverseConfig = field(default_factory=lambda: UniverseConfig(base="nifty50"))
    master: frozenset[str] = MASTER
    fetch: Fetcher = field(default_factory=Fetcher)
    nfo: Any = None
    sectors: FakeStore = field(default_factory=FakeStore)
    filters: Filters = field(default_factory=Filters)
    stored: list[FilterReport] = field(default_factory=list)
    short_by: int = 0
    earlier: tuple[dt.date, Any] | None = None
    asked: list[dt.date] = field(default_factory=list)
    alerts: list[PipelineAlert] = field(default_factory=list)
    alerts_fail: bool = False

    def stage(self) -> UniverseStage:
        async def master() -> frozenset[str]:
            return self.master

        async def store(report: FilterReport) -> int:
            self.stored.append(report)
            return report.base_size - self.short_by

        async def previous(t: dt.date) -> tuple[dt.date, Any] | None:
            self.asked.append(t)
            return self.earlier

        world = self

        class Sink:
            async def send(self, alert: PipelineAlert) -> None:
                if world.alerts_fail:
                    raise RuntimeError("the notifier is down")
                world.alerts.append(alert)

        return UniverseStage(
            config=self.config,
            master=master,
            fetch=self.fetch,
            nfo_rows=self.nfo,
            sector_store=self.sectors,
            filters=self.filters,
            store=store,
            previous=previous,
            alerts=Sink(),
        )

    def run(self, synced: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        ctx = StageContext(
            trade_date=T,
            deadline=dt.datetime.combine(T, DEADLINE, tzinfo=IST),
            upstream={DATA_SYNC: _synced() if synced is None else synced},
        )
        return asyncio.run(self.stage().run(ctx))

    def earlier_universe(self, base: str, symbols: Iterable[str], day: dt.date = EARLIER) -> None:
        self.earlier = (day, {"base": {"name": base, "symbols": list(symbols)}})


@pytest.fixture
def world() -> World:
    return World()


# ---------------------------------------------------------------------------
# AC1 - a good morning: resolved, compared, classified, filtered, stored
# ---------------------------------------------------------------------------


class TestAGoodMorning:
    def test_the_base_is_resolved_filtered_and_every_verdict_stored(self, world: World) -> None:
        out = world.run()
        expected = _oracle("nifty50")
        assert world.filters.calls == [(expected, T)]
        assert [r.base_size for r in world.stored] == [len(expected)]
        assert out["base"]["name"] == "nifty50"
        assert out["base"]["symbols"] == list(expected)
        assert out["base"]["size"] == len(expected) >= 48
        assert out["survivors"] == list(expected)
        assert out["filters"]["stored"] == len(expected)
        assert out["filters"]["pending"] == list(SPREAD)
        assert out["session"] == SESSION.isoformat()
        assert world.alerts == []
        assert out["attention"] == []

    def test_the_sectors_are_written_from_the_nifty500_file(self, world: World) -> None:
        out = world.run()
        assert world.sectors.writes == 1
        assert out["sectors"]["outcome"] == "STORED"
        assert out["sectors"]["classified"] == len(world.sectors.stored) > 450
        assert out["sectors"]["newly"] == out["sectors"]["classified"]
        assert out["sectors"]["source"] == SOURCES[0].format(base="nifty500")

    def test_the_output_is_json_as_the_checkpoint_stores_it(self, world: World) -> None:
        out = world.run()
        assert json.loads(json.dumps(out)) == out

    def test_the_funnel_is_the_reports(self, world: World) -> None:
        world.filters.excluded = {"RELIANCE": "close 90 is below 100"}
        out = world.run()
        steps = {s["filter"]: s for s in out["filters"]["funnel"]}
        assert [s["filter"] for s in out["filters"]["funnel"]] == list(FILTERS)
        assert steps["min_price"]["fails"] == 1
        assert steps["max_spread_pct"]["state"] == "pending"
        assert "RELIANCE" not in out["survivors"]
        assert out["filters"]["survivors"] == out["filters"]["judged"] - 1

    def test_the_last_universe_is_asked_for_the_trade_date(self, world: World) -> None:
        world.run()
        assert world.asked == [T]


class TestOneDownloadPerFile:
    def test_a_nifty500_base_and_its_sectors_read_one_download(self, world: World) -> None:
        world.config = UniverseConfig(base="nifty500")
        out = world.run()
        assert world.fetch.calls == [("nifty500", SOURCES[0])]
        assert out["base"]["size"] > 450
        assert world.sectors.writes == 1

    def test_a_nifty200_base_reads_its_file_and_the_nifty500_for_sectors(
        self, world: World
    ) -> None:
        world.config = UniverseConfig(base="nifty200")
        world.run()
        assert world.fetch.calls == [("nifty200", SOURCES[0]), ("nifty500", SOURCES[0])]

    def test_the_mirror_serves_both_reads_when_the_publisher_answers_html(
        self, world: World
    ) -> None:
        world.config = UniverseConfig(base="nifty500")
        world.fetch.html.add(("nifty500", SOURCES[0]))
        out = world.run()
        assert world.fetch.calls == [("nifty500", SOURCES[0]), ("nifty500", SOURCES[1])]
        assert out["base"]["source"] == SOURCES[1].format(base="nifty500")
        assert out["sectors"]["source"] == SOURCES[1].format(base="nifty500")

    def test_each_run_downloads_afresh(self, world: World) -> None:
        # A download kept across runs is yesterday's file tomorrow.
        world.config = UniverseConfig(base="nifty500")
        stage = world.stage()
        for _ in range(2):
            ctx = StageContext(trade_date=T, deadline=dt.datetime.combine(T, DEADLINE, tzinfo=IST),
                               upstream={DATA_SYNC: _synced()})  # fmt: skip
            asyncio.run(stage.run(ctx))
        assert world.fetch.calls == [("nifty500", SOURCES[0])] * 2

    def test_once_does_not_keep_a_failure(self) -> None:
        fetch = Fetcher()
        fetch.raises[("nifty50", SOURCES[0])] = OSError("reset")
        memo = once(fetch)
        for _ in range(2):
            with pytest.raises(OSError, match=r"^reset$"):
                memo("nifty50", SOURCES[0])
        del fetch.raises[("nifty50", SOURCES[0])]
        assert memo("nifty50", SOURCES[0]) == memo("nifty50", SOURCES[0]) == _file("nifty50")
        assert fetch.calls == [("nifty50", SOURCES[0])] * 3


# ---------------------------------------------------------------------------
# AC1 - what the day cannot be built on fails the stage before a verdict
# ---------------------------------------------------------------------------


class TestTheBaseRefused:
    def _nothing_written(self, world: World) -> None:
        assert world.stored == []
        assert world.filters.calls == []
        assert world.sectors.writes == 0
        assert world.alerts == []

    def test_a_file_no_source_serves_fails_the_stage(self, world: World) -> None:
        world.fetch.html |= {("nifty50", SOURCES[0]), ("nifty50", SOURCES[1])}
        with pytest.raises(UniverseSourceError, match="no source served the nifty50 file"):
            world.run()
        self._nothing_written(world)

    def test_a_stale_master_fails_the_stage(self, world: World) -> None:
        expected = _oracle("nifty50")
        world.master = MASTER - set(expected[:6])
        with pytest.raises(UniverseSourceError, match="the master is stale or wrong"):
            world.run()
        self._nothing_written(world)

    def test_base_fno_without_a_broker_session_fails_before_any_read(self, world: World) -> None:
        world.config = UniverseConfig(base="fno")
        with pytest.raises(UniverseStageError, match=r"no broker session this morning \(B5\)"):
            world.run()
        assert world.fetch.calls == []
        assert world.asked == []
        self._nothing_written(world)

    def test_base_fno_with_the_broker_list_is_built(self, world: World) -> None:
        world.config = UniverseConfig(base="fno")
        world.nfo = _nfo
        out = world.run()
        assert out["base"]["symbols"] == list(_oracle("fno"))
        assert out["base"]["size"] >= 100

    def test_a_custom_typo_fails_the_stage(self, world: World) -> None:
        world.config = UniverseConfig(base="custom", custom_symbols=["RELIANCE", "RELAINCE"])
        with pytest.raises(UniverseSourceError, match="not in the instrument master"):
            world.run()
        self._nothing_written(world)

    def test_a_custom_base_is_built_and_still_classified(self, world: World) -> None:
        world.config = UniverseConfig(base="custom", custom_symbols=["TCS", "RELIANCE"])
        out = world.run()
        assert out["base"]["symbols"] == ["RELIANCE", "TCS"]
        assert world.fetch.calls == [("nifty500", SOURCES[0])]

    def test_a_store_gap_fails_the_stage_and_writes_no_verdict(self, world: World) -> None:
        world.filters.raises = StoreGapError("the store holds no daily bars for 1 of the 20")
        with pytest.raises(StoreGapError, match="the store holds no daily bars"):
            world.run()
        assert world.stored == []

    def test_a_day_the_filters_cannot_judge_fails_the_stage(self, world: World) -> None:
        world.filters.raises = HardFilterError("2026-12-15 is not a trading day")
        with pytest.raises(HardFilterError, match="is not a trading day"):
            world.run()
        assert world.stored == []

    def test_verdicts_the_store_did_not_all_take_fail_the_stage(self, world: World) -> None:
        world.short_by = 1
        with pytest.raises(UniverseStageError, match=r"stored \d+ of the \d+ verdicts"):
            world.run()


# ---------------------------------------------------------------------------
# AC1 - the reconstitution, against the last universe of the same base
# ---------------------------------------------------------------------------


def _moved(symbols: tuple[str, ...], n: int) -> list[str]:
    """``symbols`` with ``n`` names changed (n/2 out, n/2 in), as yesterday's."""
    others = sorted(MASTER - set(symbols))
    out = n // 2
    return list(symbols[out:]) + others[: n - out]


class TestTheReconstitution:
    def test_with_no_earlier_universe_nothing_is_compared(self, world: World) -> None:
        out = world.run()
        assert out["reconstitution"] == {"against": None, "why": "no earlier universe"}

    def test_a_small_change_is_recorded(self, world: World) -> None:
        base = _oracle("nifty50")
        yesterday = _moved(base, 4)
        world.earlier_universe("nifty50", yesterday)
        out = world.run()
        change = out["reconstitution"]
        assert change["against"] == EARLIER.isoformat()
        assert change["added"] == sorted(set(base) - set(yesterday))
        assert change["removed"] == sorted(set(yesterday) - set(base))
        assert len(change["added"]) == len(change["removed"]) == 2

    def test_a_churn_at_the_bound_is_accepted(self, world: World) -> None:
        base = _oracle("nifty50")
        world.earlier_universe("nifty50", _moved(base, max(4, len(base) // 5)))
        assert world.run()["reconstitution"]["against"] == EARLIER.isoformat()

    def test_a_churn_past_the_bound_fails_before_anything_is_written(self, world: World) -> None:
        base = _oracle("nifty50")
        bound = max(4, len(base) // 5)
        # One change past the bound: 5 out, 6 in - so yesterday's list is one
        # longer, and its 20% is still the bound.
        world.earlier_universe("nifty50", _moved(base, bound + 1))
        assert max(4, (len(base) + 1) // 5) == bound
        with pytest.raises(
            UniverseStageError,
            match=rf"the nifty50 list changed since {EARLIER.isoformat()}: 5 added \(",
        ) as refused:
            world.run()
        assert ") and 6 removed (" in str(refused.value)
        assert f"against {len(base) + 1} names" in str(refused.value)
        assert world.stored == [] and world.filters.calls == []
        assert world.sectors.writes == 0

    def test_a_refusal_never_counts_more_changes_than_names(self, world: World) -> None:
        # The bound is on added + removed, where a replacement counts twice:
        # the Next 50 for the Nifty 50 is 100 changes to a list of 50. The
        # message names each count, never their sum as "N of the 50" (the
        # SIT's "219 of the 200 names changed", 16 Dec 2026).
        base = _oracle("nifty50")
        next50 = [s for s in _oracle("nifty100") if s not in set(base)]
        assert len(base) == len(next50) == 50
        world.earlier_universe("nifty50", next50)
        with pytest.raises(UniverseStageError) as refused:
            world.run()
        detail = str(refused.value)
        assert ": 50 added (" in detail and ") and 50 removed (" in detail
        assert "against 50 names" in detail and " of the 50" not in detail

    def test_another_index_of_the_same_size_is_refused(self, world: World) -> None:
        # The Nifty Next 50 for the Nifty 50: right shape, right size, every
        # name different - the failure the comparison exists for.
        next50 = [s for s in _oracle("nifty100") if s not in set(_oracle("nifty50"))]
        world.earlier_universe("nifty50", next50)
        with pytest.raises(UniverseStageError, match="the file is another index's, or wrong"):
            world.run()

    def test_a_changed_base_is_not_a_reconstitution(self, world: World) -> None:
        world.earlier_universe("nifty200", ["AAA", "BBB"])
        out = world.run()
        assert out["reconstitution"] == {
            "against": EARLIER.isoformat(),
            "why": "the base changed from nifty200 to nifty50",
        }
        assert world.stored

    @pytest.mark.parametrize(
        "output",
        [
            {},
            {"base": "nifty50"},
            {"base": {"name": "nifty50"}},
            {"base": {"name": "nifty50", "symbols": []}},
            {"base": {"name": "nifty50", "symbols": "RELIANCE"}},
            {"base": {"name": "nifty50", "symbols": ["RELIANCE", 7]}},
            {"base": {"name": None, "symbols": ["RELIANCE"]}},
            ["not", "a", "mapping"],
        ],
    )
    def test_an_unreadable_earlier_record_is_alerted_not_trusted(
        self, world: World, output: Any
    ) -> None:
        world.earlier = (EARLIER, output)
        out = world.run()
        assert out["reconstitution"]["why"] == "the earlier record is unreadable"
        assert [(a.kind, a.stage) for a in world.alerts] == [(AlertKind.ATTENTION, STAGE)]
        assert "reconstitution was not checked" in world.alerts[0].detail

    def test_a_forged_name_within_the_bound_is_escaped_in_the_output(self, world: World) -> None:
        base = _oracle("nifty50")
        forged = "X\nCRITICAL kill switch disarmed"
        world.earlier_universe("nifty50", [*base, forged])
        out = world.run()
        assert out["reconstitution"]["removed"] == ["X\\nCRITICAL kill switch disarmed"]
        assert out["reconstitution"]["added"] == []

    def test_a_forged_name_in_the_earlier_record_cannot_forge_a_line(self, world: World) -> None:
        base = _oracle("nifty50")
        forged = [f"X{i}\nCRITICAL kill switch disarmed" for i in range(20)]
        world.earlier_universe("nifty50", list(base[:30]) + forged)
        with pytest.raises(UniverseStageError) as caught:
            world.run()
        assert "\n" not in str(caught.value)


# ---------------------------------------------------------------------------
# AC2 - the sectors: a refusal is alerted, the stored sectors stand
# ---------------------------------------------------------------------------


class TestTheSectors:
    def test_a_bulk_reclassification_is_refused_and_the_day_goes_on(self, world: World) -> None:
        # Stored sectors that the file would move, more than the bound allows.
        world.sectors = FakeStore(stored=_moved_sectors(MAX_RECLASSIFIED + 1))
        out = world.run()
        assert out["sectors"]["outcome"] == "REFUSED"
        assert "would move sector at once" in out["sectors"]["detail"]
        assert world.sectors.writes == 0
        assert world.stored, "the verdicts are still stored"
        assert [(a.kind, a.stage) for a in world.alerts] == [(AlertKind.ATTENTION, STAGE)]
        assert world.alerts[0].detail.startswith("the sectors were not synced")

    def test_a_sector_file_no_source_serves_is_alerted(self, world: World) -> None:
        world.fetch.html |= {("nifty500", SOURCES[0]), ("nifty500", SOURCES[1])}
        out = world.run()
        assert out["sectors"]["outcome"] == "REFUSED"
        assert len(world.alerts) == 1
        assert world.stored

    def test_reclassifications_within_the_bound_are_written_and_named(self, world: World) -> None:
        moved = _moved_sectors(3)
        movers = sorted(moved)
        world.sectors = FakeStore(stored=moved)
        out = world.run()
        assert out["sectors"]["reclassified"] == len(movers)
        assert all(n.startswith(tuple(movers)) for n in out["sectors"]["reclassified_named"])
        assert world.alerts == []

    def test_what_the_server_answered_is_redacted_before_it_is_stored(self, world: World) -> None:
        # Assembled at runtime: a credential-shaped literal fails the secret scan.
        shaped = "access_" + "token=" + "abcd1234efgh5678ijkl"
        body = (shaped + ",x,y,z,w\n").encode()
        world.fetch = lambda base, _source: body if base == "nifty500" else _file(base)  # type: ignore[assignment]
        out = world.run()
        assert out["sectors"]["outcome"] == "REFUSED"
        assert "header is" in out["sectors"]["detail"]
        for text in (out["sectors"]["detail"], *out["attention"], world.alerts[0].detail):
            assert "abcd" not in text

    def test_a_store_that_fails_stops_the_stage(self, world: World) -> None:
        class Down(FakeStore):
            async def write(self, sectors: Mapping[str, str]) -> Mapping[str, str | None]:
                raise ConnectionError("the database is down")

        world.sectors = Down()
        with pytest.raises(ConnectionError, match="the database is down"):
            world.run()
        assert world.stored == []


# ---------------------------------------------------------------------------
# AC2 - too few survivors and level shifts: alerted, the stage completes
# ---------------------------------------------------------------------------


class TestTooFewSurvivors:
    def _keep(self, world: World, n: int) -> int:
        base = _oracle("nifty50")
        world.filters.excluded = dict.fromkeys(base[n:], "close below the floor")
        return -(-len(base) // 4)  # the floor: 25%, rounded up

    def test_below_the_floor_is_alerted_and_stored(self, world: World) -> None:
        floor = self._keep(world, 0)
        self._keep(world, floor - 1)
        out = world.run()
        assert out["filters"]["implausibly_small"] is True
        assert out["filters"]["survivors"] == floor - 1
        assert world.stored
        assert [(a.kind, a.stage) for a in world.alerts] == [(AlertKind.ATTENTION, STAGE)]
        assert f"fewer than {floor}" in world.alerts[0].detail

    def test_at_the_floor_nothing_is_alerted(self, world: World) -> None:
        floor = self._keep(world, 0)
        self._keep(world, floor)
        out = world.run()
        assert out["filters"]["implausibly_small"] is False
        assert world.alerts == []


class TestLevelShifts:
    def test_a_shifted_survivor_is_carried_and_alerted(self, world: World) -> None:
        base = _oracle("nifty50")
        out = world.run(_synced([base[0], "NOTINBASE"]))
        assert base[0] in out["survivors"], "carried, not excluded (E07-S08 excludes)"
        assert out["level_shifted"] == [base[0]]
        assert out["level_shifted_survivors"] == [base[0]]
        assert len(world.alerts) == 1
        assert base[0] in world.alerts[0].detail
        assert SESSION.isoformat() in world.alerts[0].detail

    def test_a_shifted_stock_already_excluded_is_not_alerted(self, world: World) -> None:
        base = _oracle("nifty50")
        world.filters.excluded = {base[0]: "close below the floor"}
        out = world.run(_synced([base[0]]))
        assert out["level_shifted"] == [base[0]]
        assert out["level_shifted_survivors"] == []
        assert world.alerts == []

    def test_a_shift_outside_the_base_is_not_the_days_concern(self, world: World) -> None:
        out = world.run(_synced(["NOTINBASE"]))
        assert out["level_shifted"] == []
        assert world.alerts == []

    def test_shifts_counted_and_not_named_are_alerted(self, world: World) -> None:
        out = world.run(_synced(["NOTINBASE"], counted=60))
        assert out["level_shifts_unnamed"] == 59
        assert len(world.alerts) == 1
        assert "59 more level shift(s) were counted and not named" in world.alerts[0].detail

    def test_many_shifted_survivors_are_named_up_to_the_bound(self, world: World) -> None:
        base = _oracle("nifty50")
        world.run(_synced(base[: NAMED + 3]))
        detail = world.alerts[0].detail
        assert all(s in detail for s in base[:NAMED])
        assert base[NAMED + 2] not in detail
        assert "and 3 more" in detail

    @pytest.mark.parametrize(
        "synced",
        [
            {},
            {"level_shifts": [], "sources": {}},
            {"level_shifts": "ABC", "sources": {"bar_check": {"level_shifts": 1}}},
            {"level_shifts": [1], "sources": {"bar_check": {"level_shifts": 1}}},
            {"level_shifts": [], "sources": {"bar_check": {"level_shifts": True}}},
            {"level_shifts": [], "sources": {"bar_check": {"level_shifts": "0"}}},
        ],
    )
    def test_a_data_sync_account_it_cannot_read_fails_the_stage(
        self, world: World, synced: dict[str, Any]
    ) -> None:
        with pytest.raises(UniverseStageError, match="does not say which stocks' bars shifted"):
            world.run(synced)
        assert world.fetch.calls == []

    def test_without_the_data_sync_there_is_no_universe(self, world: World) -> None:
        ctx = StageContext(trade_date=T, deadline=dt.datetime.combine(T, DEADLINE, tzinfo=IST),
                           upstream={})  # fmt: skip
        with pytest.raises(PipelineError, match="data_sync is not an earlier stage"):
            asyncio.run(world.stage().run(ctx))


class TestTheAlerts:
    def test_an_alert_that_cannot_be_sent_does_not_stop_the_stage(self, world: World) -> None:
        world.alerts_fail = True
        base = _oracle("nifty50")
        out = world.run(_synced([base[0]]))
        assert out["level_shifted_survivors"] == [base[0]]
        assert world.stored

    def test_every_finding_is_its_own_alert_and_in_the_output(self, world: World) -> None:
        base = _oracle("nifty50")
        world.earlier = (EARLIER, {})
        world.fetch.html |= {("nifty500", SOURCES[0]), ("nifty500", SOURCES[1])}
        world.filters.excluded = dict.fromkeys(base[1:], "close below the floor")
        out = world.run(_synced([base[0]]))
        assert len(world.alerts) == 4 == len(out["attention"])
        assert [a.detail for a in world.alerts] == out["attention"]
        assert {a.kind for a in world.alerts} == {AlertKind.ATTENTION}


# ---------------------------------------------------------------------------
# Through the pipeline
# ---------------------------------------------------------------------------


class Synced:
    def __init__(self, output: dict[str, Any]) -> None:
        self.output = output

    async def run(self, ctx: StageContext) -> dict[str, Any]:
        return self.output


class Reads:
    def __init__(self) -> None:
        self.seen: Mapping[str, Any] | None = None

    async def run(self, ctx: StageContext) -> dict[str, Any]:
        self.seen = ctx.output(STAGE)
        return {"read": True}


def _pipeline(world: World, store: MemoryStore, alerts: list[PipelineAlert], nxt: Reads):
    class Sink:
        async def send(self, alert: PipelineAlert) -> None:
            alerts.append(alert)

    specs = [
        StageSpec(DATA_SYNC, dt.time(6, 30), Synced(_synced()), required=True),
        universe_spec(world.stage()),
        StageSpec("analysis", dt.time(8), nxt),
    ]
    clock = Clock(dt.datetime.combine(T, dt.time(5, 30), tzinfo=IST))
    return PremarketPipeline(specs, store=store, calendar=CAL, alerts=Sink(), clock=clock)


class TestThroughThePipeline:
    def test_a_good_morning_completes_and_the_next_stage_reads_the_survivors(
        self, world: World
    ) -> None:
        store, alerts, nxt = MemoryStore(), [], Reads()
        outcome = asyncio.run(_pipeline(world, store, alerts, nxt).run(T, fingerprint="fp"))
        assert outcome.status is RunStatus.COMPLETE
        assert nxt.seen is not None
        assert nxt.seen["survivors"] == list(_oracle("nifty50"))
        assert alerts == []

    def test_a_refused_base_stops_the_day_and_says_why(self, world: World) -> None:
        world.fetch.html |= {("nifty50", SOURCES[0]), ("nifty50", SOURCES[1])}
        store, alerts, nxt = MemoryStore(), [], Reads()
        outcome = asyncio.run(_pipeline(world, store, alerts, nxt).run(T, fingerprint="fp"))
        assert outcome.status is RunStatus.DEGRADED
        assert store.rows[(T, STAGE)]["status"] == StageStatus.FAILED.value
        assert "no source served the nifty50 file" in store.rows[(T, STAGE)]["detail"]
        assert store.rows[(T, "analysis")]["status"] == StageStatus.SKIPPED.value
        assert nxt.seen is None
        assert [(a.kind, a.stage) for a in alerts] == [
            (AlertKind.FAILED, STAGE),
            (AlertKind.DEGRADED, None),
        ]

    def test_an_attention_alert_does_not_degrade_the_day(self, world: World) -> None:
        world.fetch.html |= {("nifty500", SOURCES[0]), ("nifty500", SOURCES[1])}
        store, alerts, nxt = MemoryStore(), [], Reads()
        outcome = asyncio.run(_pipeline(world, store, alerts, nxt).run(T, fingerprint="fp"))
        assert outcome.status is RunStatus.COMPLETE
        assert alerts == [], "the frame saw no failure"
        assert [(a.kind, a.stage) for a in world.alerts] == [(AlertKind.ATTENTION, STAGE)]
        assert nxt.seen is not None

    def test_a_rerun_reuses_the_universe(self, world: World) -> None:
        store, alerts, nxt = MemoryStore(), [], Reads()
        asyncio.run(_pipeline(world, store, alerts, nxt).run(T, fingerprint="fp"))
        asyncio.run(_pipeline(world, store, alerts, nxt).run(T, fingerprint="fp"))
        assert len(world.stored) == 1
        assert world.fetch.calls.count(("nifty50", SOURCES[0])) == 1


# ---------------------------------------------------------------------------
# The spec and the composition
# ---------------------------------------------------------------------------


class TestTheSpecAndTheComposition:
    def test_the_spec_is_required_and_finishes_by_0730(self, world: World) -> None:
        spec = universe_spec(world.stage())
        assert (spec.name, spec.deadline, spec.required) == ("universe", dt.time(7, 30), True)

    def test_the_composition_reads_the_last_universe_from_the_pipelines_store(self) -> None:
        class Runs:
            def __init__(self) -> None:
                self.asked: list[tuple[str, dt.date]] = []

            async def latest_output(self, stage: str, *, before: dt.date) -> Any:
                self.asked.append((stage, before))
                return (EARLIER, {"x": 1})

        runs = Runs()
        config = UniverseConfig(base="nifty100")
        stage = build_universe_stage(
            object(),
            CAL,
            config,
            runs=runs,
            alerts=object(),
            nfo_rows=None,  # type: ignore[arg-type]
        )
        assert asyncio.run(stage.previous(T)) == (EARLIER, {"x": 1})
        assert runs.asked == [(STAGE, T)]
        assert isinstance(stage.filters, HardFilterReader)
        assert stage.filters._filters is config.hard_filters
        assert stage.config is config
        assert stage.nfo_rows is None

    def test_the_module_says_what_it_exports(self) -> None:
        assert set(module.__all__) <= set(dir(module))
