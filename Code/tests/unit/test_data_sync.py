"""E11-S02: the 05:30 data sync - every source synced and checked, or the day stops naming each.

The syncs are doubles that return their modules' own result types, recording
what they were asked for, so a test controls one source at a time. The stage
runs through the real pipeline frame over the frame tests' ``MemoryStore``,
which refuses what the tables refuse: a COMPLETED output the database would
not take fails here too.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from algotrader.broker.kite.instruments import SyncResult
from algotrader.common.calendar import IST, HolidayDataError
from algotrader.common.jsonb import as_jsonb_returns
from algotrader.common.text import MAX_DETAIL
from algotrader.premarket import data_sync as module
from algotrader.premarket.bar_quality import SEVERITY, Finding, Kind, QualityReport, Severity
from algotrader.premarket.bhavcopy import DayOutcome, DayResult
from algotrader.premarket.cas import CasResult
from algotrader.premarket.corporate_events import CorporateEventsResult
from algotrader.premarket.data_sync import (
    ARCHIVES,
    DEADLINE,
    NAMED,
    STAGE,
    DataSyncError,
    DataSyncStage,
    Source,
    data_sync_spec,
)
from algotrader.premarket.fno_ban import FnoBanResult
from algotrader.premarket.index_closes import IndexDayResult
from algotrader.premarket.pipeline import (
    PipelineAlert,
    PremarketPipeline,
    RunStatus,
    StageContext,
    StageSpec,
    StageStatus,
)
from algotrader.premarket.price_bands import BandResult
from algotrader.premarket.surveillance import SurveillanceResult, SyncOutcome
from tests.unit.test_premarket_pipeline import CAL, Clock, MemoryStore

CODE = Path(__file__).resolve().parents[2]
T = dt.date(2026, 12, 15)  # a Tuesday
SESSION = dt.date(2026, 12, 14)  # the Monday before
STORED, MISSING, REFUSED = SyncOutcome.STORED, SyncOutcome.MISSING, SyncOutcome.REFUSED
_DSN = "postgresql://algotrader_svc:" + "hunter2" + "@db:5432/algotrader"  # assembled: not a secret


def _clean_check(day: dt.date = SESSION, *findings: Finding) -> QualityReport:
    report = QualityReport(day, day, sessions=1, bars=2400, verified=1)
    for f in findings:
        report.add(f)
    return report


class World:
    """Every source, answering as on a good morning; a test changes one."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.held_symbols = ["INFY"]
        self.master: SyncResult | None = SyncResult(10_338, 10_338, ("NEWCO",), ())
        self.bars = DayResult(SESSION, DayOutcome.STORED, bars=2400, source="network")
        self.events = CorporateEventsResult(
            T, STORED, STORED, eve=SESSION, recorded=2, written=3500, flagged=40,
            market_cap=STORED, capped=3400,
        )  # fmt: skip
        self.check = _clean_check()
        self.indices = IndexDayResult(SESSION, DayOutcome.STORED, stored=140, source="network")
        self.roster = SurveillanceResult(
            T, STORED, roster_session=SESSION, source="network", written=3471, asm=60, t2t=900
        )
        self.ban = FnoBanResult(T, STORED, source="network", written=10_338, banned=("SAIL",))
        self.bands = BandResult(T, STORED, list_session=SESSION, written=3505, banded=2900)
        self.cas = CasResult(T, STORED, master_session=SESSION, written=3600, cas=210)
        self.raises: dict[str, BaseException] = {}

    async def _answer(self, name: str, arg: Any, value: Any) -> Any:
        self.calls.append((name, arg))
        if name in self.raises:
            raise self.raises[name]
        return value

    def stage(self, *, master: bool = True) -> DataSyncStage:
        world = self

        class Master:
            async def run(self) -> Any:
                return await world._answer("master", None, world.master)

        class Bars:
            async def sync_day(self, day: dt.date, /) -> DayResult:
                return await world._answer("bhavcopy", day, world.bars)

        class Events:
            async def sync_day(self, trade_date: dt.date, /) -> CorporateEventsResult:
                return await world._answer("corporate_events", trade_date, world.events)

        class Check:
            async def validate(self, start: dt.date, end: dt.date, /) -> QualityReport:
                return await world._answer("bar_check", (start, end), world.check)

        class Indices:
            async def sync_day(self, day: dt.date, /) -> IndexDayResult:
                return await world._answer("index_closes", day, world.indices)

        class Roster:
            async def sync_day(
                self, trade_date: dt.date, /, *, held: Iterable[str] = ()
            ) -> SurveillanceResult:
                return await world._answer("surveillance", (trade_date, tuple(held)), world.roster)

        class Ban:
            async def sync_day(self, trade_date: dt.date, /) -> FnoBanResult:
                return await world._answer("fno_ban", trade_date, world.ban)

        class Bands:
            async def sync_day(self, trade_date: dt.date, /) -> BandResult:
                return await world._answer("price_bands", trade_date, world.bands)

        class Cas:
            async def sync_day(self, trade_date: dt.date, /) -> CasResult:
                return await world._answer("cas", trade_date, world.cas)

        async def held() -> list[str]:
            return list(world.held_symbols)

        return DataSyncStage(
            calendar=CAL,
            master=Master() if master else None,
            bhavcopy=Bars(),
            corporate_events=Events(),
            bar_check=Check(),
            index_closes=Indices(),
            surveillance=Roster(),
            fno_ban=Ban(),
            price_bands=Bands(),
            cas=Cas(),
            held=held,
        )

    def run(self, *, master: bool = True) -> dict[str, Any]:
        ctx = StageContext(trade_date=T, deadline=dt.datetime(2026, 12, 15, 1, 0, tzinfo=dt.UTC),
                           upstream={})  # fmt: skip
        return dict(asyncio.run(self.stage(master=master).run(ctx)))

    def fails(self, *, master: bool = True) -> str:
        with pytest.raises(DataSyncError) as caught:
            self.run(master=master)
        return str(caught.value)


#: Every source double's name, in the order the stage asks them.
DOUBLES = ("master", "bhavcopy", "corporate_events", "bar_check", "index_closes",
           "surveillance", "fno_ban", "price_bands", "cas")  # fmt: skip


@pytest.fixture
def world() -> World:
    return World()


# ---------------------------------------------------------------------------
# A good morning
# ---------------------------------------------------------------------------


class TestAGoodMorning:
    def test_every_source_is_reported_in_order(self, world: World) -> None:
        out = world.run()
        assert out["trade_date"] == "2026-12-15"
        assert out["session"] == "2026-12-14"
        assert list(out["sources"]) == [s.value for s in Source]
        assert {s: v["outcome"] for s, v in out["sources"].items()} == {
            "instrument_master": "STORED",
            "bhavcopy": "STORED",
            "corporate_events": "STORED",
            "bar_check": "CLEAN",
            "index_closes": "STORED",
            "surveillance": "STORED",
            "fno_ban": "STORED",
            "price_bands": "STORED",
            "cas": "STORED",
        }

    def test_each_source_is_synced_for_its_own_day_in_order(self, world: World) -> None:
        world.run()
        assert world.calls == [
            ("master", None),
            ("bhavcopy", SESSION),
            ("corporate_events", T),
            ("bar_check", (SESSION, SESSION)),
            ("index_closes", SESSION),
            ("surveillance", (T, ("INFY",))),
            ("fno_ban", T),
            ("price_bands", T),
            ("cas", T),
        ]

    def test_the_session_is_the_calendars_previous_one_across_a_weekend(self, world: World) -> None:
        monday, friday = dt.date(2026, 12, 14), dt.date(2026, 12, 11)
        world.bars = replace(world.bars, day=friday)
        stage = world.stage()
        ctx = StageContext(trade_date=monday, deadline=dt.datetime(2026, 12, 14, 1, tzinfo=dt.UTC),
                           upstream={})  # fmt: skip
        out = asyncio.run(stage.run(ctx))
        assert out["session"] == friday.isoformat()
        assert ("bhavcopy", friday) in world.calls
        assert ("bar_check", (friday, friday)) in world.calls

    def test_the_counts_are_carried(self, world: World) -> None:
        sources = world.run()["sources"]
        assert sources["bhavcopy"] == {
            "outcome": "STORED", "for": "2026-12-14", "source": "network",
            "bars": 2400, "untraded": 0, "unresolved": 0,
        }  # fmt: skip
        assert sources["fno_ban"]["banned_named"] == ["SAIL"]
        assert sources["corporate_events"]["market_caps"] == 3400
        assert sources["instrument_master"]["new_named"] == ["NEWCO"]

    def test_a_rerun_answers_the_same(self, world: World) -> None:
        assert world.run() == world.run()


# ---------------------------------------------------------------------------
# AC1: a source that did not store stops the day, named
# ---------------------------------------------------------------------------

#: Each source's way of not storing, as its own module says it.
NOT_STORED = {
    "bhavcopy-missing": ("bars", lambda w: replace(w.bars, outcome=DayOutcome.MISSING,
                                                   detail="404"), "bhavcopy MISSING (404)"),
    "bhavcopy-refused": ("bars", lambda w: replace(w.bars, outcome=DayOutcome.REFUSED,
                                                   detail="bad header"), "bhavcopy REFUSED"),
    "bhavcopy-no-session": ("bars", lambda w: replace(w.bars, outcome=DayOutcome.NOT_A_TRADING_DAY),
                            "bhavcopy NOT_A_TRADING_DAY"),
    "events-actions": ("events", lambda w: replace(w.events, actions=MISSING),
                       "corporate_events actions MISSING, earnings STORED, market_cap STORED"),
    "events-earnings": ("events", lambda w: replace(w.events, earnings=REFUSED),
                        "corporate_events actions STORED, earnings REFUSED, market_cap STORED"),
    "events-market-cap": ("events", lambda w: replace(w.events, market_cap=REFUSED,
                                                      market_cap_detail="totals do not add up"),
                          "market_cap REFUSED (totals do not add up)"),
    "indices": ("indices", lambda w: replace(w.indices, outcome=DayOutcome.MISSING),
                "index_closes MISSING"),
    "roster": ("roster", lambda w: replace(w.roster, outcome=MISSING, detail="no roster"),
               "surveillance MISSING (no roster)"),
    "ban": ("ban", lambda w: replace(w.ban, outcome=REFUSED, detail="short body"),
            "fno_ban REFUSED (short body)"),
    "bands": ("bands", lambda w: replace(w.bands, outcome=MISSING), "price_bands MISSING"),
    "cas": ("cas", lambda w: replace(w.cas, outcome=REFUSED), "cas REFUSED"),
}  # fmt: skip


class TestASourceNotStoredStopsTheStage:
    @pytest.mark.parametrize("case", NOT_STORED, ids=list(NOT_STORED))
    def test_named_and_every_other_source_still_ran(self, world: World, case: str) -> None:
        attr, bad, words = NOT_STORED[case]
        setattr(world, attr, bad(world))
        message = world.fails()
        # The one source named up front is the one whose account follows.
        assert re.match(rf"1 of 9 sources not stored for {T} \((\w+)\): \1 ", message), message
        assert words in message
        assert len(world.calls) == 9

    def test_every_failure_is_named_not_the_first(self, world: World) -> None:
        world.bars = replace(world.bars, outcome=DayOutcome.MISSING)
        world.cas = replace(world.cas, outcome=REFUSED)
        message = world.fails()
        assert message.startswith(f"2 of 9 sources not stored for {T} (bhavcopy, cas): ")
        assert message.index("bhavcopy MISSING") < message.index("cas REFUSED")

    def test_every_source_is_named_however_long_the_details(self, world: World) -> None:
        # A database outage fails every source with a long driver message: the
        # bound cuts the details, never which sources failed.
        for name in DOUBLES:
            world.raises[name] = RuntimeError("connection failed: " + "x" * 2000)
        message = world.fails()
        assert len(message) <= MAX_DETAIL
        assert message.startswith(
            f"9 of 9 sources not stored for {T} ({', '.join(s.value for s in Source)}): "
        )

    @pytest.mark.parametrize("name", DOUBLES)
    def test_a_source_that_raises_is_named_and_the_rest_still_run(
        self, world: World, name: str
    ) -> None:
        world.raises[name] = RuntimeError("connection reset")
        message = world.fails()
        assert "RAISED (RuntimeError: connection reset)" in message
        assert len(world.calls) == 9

    def test_the_held_lookup_raising_fails_the_roster_alone(self, world: World) -> None:
        stage = world.stage()

        async def broken() -> list[str]:
            raise RuntimeError("positions table unreadable")

        stage = replace(stage, held=broken)
        ctx = StageContext(trade_date=T, deadline=dt.datetime(2026, 12, 15, 1, tzinfo=dt.UTC),
                           upstream={})  # fmt: skip
        with pytest.raises(DataSyncError, match=r"^1 of 9 .*\(surveillance\): surveillance RAISED"):
            asyncio.run(stage.run(ctx))

    def test_a_credential_in_a_raised_message_is_redacted(self, world: World) -> None:
        world.raises["cas"] = RuntimeError(f"could not reach {_DSN}")
        message = world.fails()
        assert "hunter2" not in message
        assert "cas RAISED" in message

    def test_a_cancellation_is_not_recorded_as_a_failure(self, world: World) -> None:
        # The frame cancels a stage at its deadline: the stage must stop, not
        # record the cancellation as a source that raised and carry on.
        world.raises["index_closes"] = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            world.run()
        assert [c[0] for c in world.calls][-1] == "index_closes"

    def test_a_trade_date_the_calendar_does_not_cover_is_refused_before_any_source(
        self, world: World
    ) -> None:
        day = dt.date(2099, 1, 5)
        deadline = dt.datetime(2099, 1, 5, 1, tzinfo=dt.UTC)
        ctx = StageContext(trade_date=day, deadline=deadline, upstream={})
        with pytest.raises(HolidayDataError, match="2099"):
            asyncio.run(world.stage().run(ctx))
        assert world.calls == []

    def test_the_failure_is_one_bounded_line(self, world: World) -> None:
        world.bars = replace(world.bars, outcome=DayOutcome.REFUSED, detail="x\ny" * 400)
        message = world.fails()
        assert "\n" not in message
        assert len(message) <= 512


# ---------------------------------------------------------------------------
# The instrument master: run with a broker session, recorded NOT_RUN without
# ---------------------------------------------------------------------------


class TestTheInstrumentMaster:
    def test_without_a_broker_session_it_is_recorded_not_run(self, world: World) -> None:
        out = world.run(master=False)
        assert out["sources"]["instrument_master"] == {
            "outcome": "NOT_RUN",
            "for": "2026-12-15",
            "detail": "no broker session: the master is as last synced",
        }
        assert "master" not in [c[0] for c in world.calls]

    def test_without_a_session_it_is_logged_every_morning(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("INFO", logger="algotrader.premarket.data_sync"):
            world.run(master=False)
        assert any("instrument_master NOT_RUN" in r.getMessage() for r in caplog.records)

    def test_a_short_dump_fails_the_stage(self, world: World) -> None:
        world.master = SyncResult(120, 120, (), tuple(f"S{i}" for i in range(200)))
        message = world.fails()
        assert "instrument_master IMPLAUSIBLE (120 fetched, 200 absent" in message

    def test_a_dump_that_lost_a_tenth_fails_the_stage(self, world: World) -> None:
        world.master = SyncResult(9_000, 9_000, (), tuple(f"S{i}" for i in range(901)))
        assert "instrument_master IMPLAUSIBLE" in world.fails()

    def test_a_normal_days_churn_passes(self, world: World) -> None:
        world.master = SyncResult(10_338, 10_338, ("A", "B"), tuple(f"S{i}" for i in range(40)))
        out = world.run()
        assert out["sources"]["instrument_master"]["absent"] == 40
        assert len(out["sources"]["instrument_master"]["absent_named"]) == NAMED


# ---------------------------------------------------------------------------
# The bar check: an error stops the day; a level shift is named for 06:30
# ---------------------------------------------------------------------------


def _finding(kind: Kind, symbol: str | None = "ABC") -> Finding:
    return Finding(kind, SESSION, symbol, f"{kind.value} found")


class TestTheBarCheck:
    @pytest.mark.parametrize(
        "kind",
        [k for k in Kind if SEVERITY[k] is Severity.ERROR],
    )
    def test_every_error_kind_fails_the_stage_by_name(self, world: World, kind: Kind) -> None:
        world.check = _clean_check(SESSION, _finding(kind))
        message = world.fails()
        assert f"bar_check ERRORS (1 error(s): {kind.value})" in message

    def test_a_warning_beside_an_error_is_not_named_as_one(self, world: World) -> None:
        world.check = _clean_check(
            SESSION, _finding(Kind.MISSING_SESSION), _finding(Kind.LEVEL_SHIFT, "TATAMOTORS")
        )
        assert "bar_check ERRORS (1 error(s): MISSING_SESSION)" in world.fails()

    def test_a_session_not_compared_with_nses_file_fails(self, world: World) -> None:
        world.check = QualityReport(SESSION, SESSION, sessions=1, bars=2400, verified=0)
        assert "bar_check UNVERIFIED" in world.fails()

    def test_a_check_of_no_session_fails(self, world: World) -> None:
        world.check = QualityReport(SESSION, SESSION)
        assert "bar_check UNVERIFIED" in world.fails()

    def test_level_shifts_are_named_for_the_stages_after_and_do_not_stop_it(
        self, world: World
    ) -> None:
        world.check = _clean_check(
            SESSION,
            _finding(Kind.LEVEL_SHIFT, "TATAMOTORS"),
            _finding(Kind.LEVEL_SHIFT, "HDFCBANK"),
            _finding(Kind.EXPLAINED_SHIFT, "MCX"),
        )
        out = world.run()
        assert out["level_shifts"] == ["TATAMOTORS", "HDFCBANK"]
        assert out["sources"]["bar_check"]["level_shifts"] == 2
        assert out["sources"]["bar_check"]["warnings"] == 2
        assert out["sources"]["bar_check"]["outcome"] == "CLEAN"

    def test_the_level_shifts_named_are_bounded_and_counted(self, world: World) -> None:
        world.check = _clean_check(
            SESSION, *(_finding(Kind.LEVEL_SHIFT, f"S{i:03}") for i in range(60))
        )
        check = world.run()["sources"]["bar_check"]
        assert check["level_shifts"] == 60
        assert len(check["level_shifts_named"]) == module.SHIFTS_NAMED


# ---------------------------------------------------------------------------
# Held positions, hostile names, and the output's size
# ---------------------------------------------------------------------------


class TestWhatTheOutputNames:
    def test_held_positions_the_roster_flags_are_named(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        world.held_symbols = ["INFY", "SAIL"]
        world.roster = replace(world.roster, held_flagged=("SAIL",))
        with caplog.at_level("WARNING", logger="algotrader.premarket.data_sync"):
            out = world.run()
        assert out["held_flagged"] == ["SAIL"]
        assert ("surveillance", (T, ("INFY", "SAIL"))) in world.calls
        assert any("HELD AND FLAGGED" in r.getMessage() for r in caplog.records)

    def test_no_held_flag_no_warning(self, world: World, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("WARNING", logger="algotrader.premarket.data_sync"):
            out = world.run()
        assert out["held_flagged"] == []
        assert not any("HELD AND FLAGGED" in r.getMessage() for r in caplog.records)

    def test_a_list_is_named_to_a_bound_and_counted_in_full(self, world: World) -> None:
        world.ban = replace(world.ban, banned=tuple(f"BAN{i}" for i in range(25)))
        ban = world.run()["sources"]["fno_ban"]
        assert ban["banned"] == 25
        assert ban["banned_named"] == [f"BAN{i}" for i in range(NAMED)]

    def test_a_hostile_symbol_is_escaped_and_cut(self, world: World) -> None:
        hostile = "SAIL\nCRITICAL kill switch disarmed" + "X" * 100
        world.ban = replace(world.ban, banned=(hostile,))
        named = world.run()["sources"]["fno_ban"]["banned_named"]
        assert "\n" not in named[0]
        assert len(named[0]) == 40

    def test_a_sources_own_detail_is_one_bounded_line_in_the_output_and_the_log(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        # A sync's detail is text read off the internet or an exception's: on
        # a source that stored, it reaches the log line and the stored output,
        # where the stage's own error (one line already) never goes.
        world.cas = replace(world.cas, detail="ok\nCRITICAL kill switch disarmed " + "x" * 2000)
        with caplog.at_level("INFO", logger="algotrader.premarket.data_sync"):
            out = world.run()
        detail = out["sources"]["cas"]["detail"]
        assert detail.startswith("ok\\nCRITICAL")
        assert len(detail) <= MAX_DETAIL
        assert caplog.records
        assert not any("\n" in r.getMessage() for r in caplog.records)

    def test_a_nul_in_a_symbol_is_escaped_so_the_output_can_be_stored(self, world: World) -> None:
        # JSONB refuses NUL: unescaped, one hostile name would fail the stage.
        world.ban = replace(world.ban, banned=("SA\x00IL",))
        out = world.run()
        assert out["sources"]["fno_ban"]["banned_named"] == ["SA\\x00IL"]
        assert as_jsonb_returns(out) == out

    def test_the_output_is_json_of_ints_strings_and_lists(self, world: World) -> None:
        out = world.run()
        assert json.loads(json.dumps(out)) == out

        def leaves(value: Any) -> Iterable[Any]:
            if isinstance(value, dict):
                for v in value.values():
                    yield from leaves(v)
            elif isinstance(value, list):
                for v in value:
                    yield from leaves(v)
            else:
                yield value

        assert {type(v) for v in leaves(out)} <= {int, str}


# ---------------------------------------------------------------------------
# Through the pipeline: a failed sync stops the day; a good one feeds the next
# ---------------------------------------------------------------------------


class Reads:
    """The 06:30 stage's place: what it reads of the sync's stored output."""

    def __init__(self) -> None:
        self.calls, self.seen = 0, None

    async def run(self, ctx: StageContext) -> dict[str, Any]:
        self.calls += 1
        self.seen = ctx.output(STAGE)
        return {"read": True}


def _pipeline(world: World, store: MemoryStore, alerts: list[PipelineAlert], nxt: Reads):
    class Sink:
        async def send(self, alert: PipelineAlert) -> None:
            alerts.append(alert)

    specs = [data_sync_spec(world.stage()), StageSpec("universe", dt.time(7), nxt)]
    clock = Clock(dt.datetime.combine(T, dt.time(5, 30), tzinfo=IST))
    return PremarketPipeline(specs, store=store, calendar=CAL, alerts=Sink(), clock=clock)


class TestThroughThePipeline:
    def test_a_good_morning_completes_and_the_next_stage_reads_it(self, world: World) -> None:
        store, alerts, nxt = MemoryStore(), [], Reads()
        outcome = asyncio.run(_pipeline(world, store, alerts, nxt).run(T, fingerprint="fp"))
        assert outcome.status is RunStatus.COMPLETE
        assert nxt.calls == 1
        assert nxt.seen["sources"]["fno_ban"]["outcome"] == "STORED"
        assert alerts == []

    def test_a_failed_sync_stops_the_day_and_alerts_naming_the_source(self, world: World) -> None:
        world.ban = replace(world.ban, outcome=MISSING, detail="404")
        store, alerts, nxt = MemoryStore(), [], Reads()
        outcome = asyncio.run(_pipeline(world, store, alerts, nxt).run(T, fingerprint="fp"))
        assert outcome.status is RunStatus.DEGRADED
        sync = store.rows[(T, STAGE)]
        assert sync["status"] == StageStatus.FAILED.value
        assert "fno_ban MISSING (404)" in sync["detail"]
        assert store.rows[(T, "universe")]["status"] == StageStatus.SKIPPED.value
        assert nxt.calls == 0
        assert [(a.kind.value, a.stage) for a in alerts] == [
            ("FAILED", STAGE),
            ("DEGRADED", None),
        ]
        assert "fno_ban MISSING (404)" in alerts[0].detail

    def test_every_failed_source_is_named_in_the_checkpoint_and_the_alert(
        self, world: World
    ) -> None:
        for name in ("bhavcopy", "bar_check", "index_closes", "surveillance", "cas"):
            world.raises[name] = RuntimeError("connection failed: " + "x" * 2000)
        store, alerts, nxt = MemoryStore(), [], Reads()
        asyncio.run(_pipeline(world, store, alerts, nxt).run(T, fingerprint="fp"))
        names = "(bhavcopy, bar_check, index_closes, surveillance, cas): "
        assert names in store.rows[(T, STAGE)]["detail"]
        assert names in alerts[0].detail

    def test_a_rerun_after_the_source_is_repaired_completes(self, world: World) -> None:
        world.ban = replace(world.ban, outcome=MISSING)
        store, alerts, nxt = MemoryStore(), [], Reads()
        asyncio.run(_pipeline(world, store, alerts, nxt).run(T, fingerprint="fp"))
        world.ban = replace(world.ban, outcome=STORED)
        outcome = asyncio.run(_pipeline(world, store, alerts, nxt).run(T, fingerprint="fp"))
        assert outcome.status is RunStatus.COMPLETE
        assert Counter(c[0] for c in world.calls)["fno_ban"] == 2


# ---------------------------------------------------------------------------
# The spec and the archives
# ---------------------------------------------------------------------------


class TestTheSpecAndTheArchives:
    def test_the_spec_is_required_and_finishes_by_0630(self, world: World) -> None:
        spec = data_sync_spec(world.stage())
        assert (spec.name, spec.deadline, spec.required) == ("data_sync", dt.time(6, 30), True)
        assert DEADLINE == dt.time(6, 30)

    def test_each_command_keeps_the_archive_the_stage_reads(self) -> None:
        commands = {
            Source.BHAVCOPY: "backfill_bhavcopy.py",
            Source.CORPORATE_EVENTS: "sync_corporate_events.py",
            Source.INDEX_CLOSES: "sync_index_closes.py",
            Source.SURVEILLANCE: "sync_surveillance.py",
            Source.FNO_BAN: "sync_fno_ban.py",
            Source.PRICE_BANDS: "sync_price_bands.py",
            Source.CAS: "sync_cas.py",
        }
        assert set(commands) == set(ARCHIVES)
        for source, script in commands.items():
            text = (CODE / "scripts" / script).read_text(encoding="utf-8")
            found = re.findall(r'^DEFAULT_ARCHIVE = CODE / "data" / "archive" / "(\w+)"$',
                               text, re.MULTILINE)  # fmt: skip
            assert found == [ARCHIVES[source]], script

    def test_every_source_but_the_master_and_the_check_has_an_archive(self) -> None:
        assert set(ARCHIVES) == set(Source) - {Source.INSTRUMENT_MASTER, Source.BAR_CHECK}
