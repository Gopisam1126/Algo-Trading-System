"""E07-S02 against the real schema: the hard filters read from the store, and
their verdicts stored where "why was this excluded" is one query.

The unit tests prove each filter on hand-built facts. This proves the seams:
``HardFilterReader`` composing the instrument master, the day's status rows
(one batch read) and the ADJUSTED daily bars of the 20 sessions before the
trade date (a split recorded through the real ``recompute_factors``, so a
stock whose raw volume would fail the floor passes on today's basis); a bar
ON the trade date is never read; a session the store lacks refuses the day;
``universe_filter`` stores the words and nothing else; and the command, as a
process under the services' login, prints the funnel and stores the day.

The rows are committed (the reader opens its own sessions, as production
does), so each fixture removes what it added, at both ends (QA-E15-28).
"""

from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from algotrader.common.calendar import IST, MarketCalendar, load_holidays_with_status
from algotrader.common.config import HardFilters
from algotrader.common.db import engine as db_engine
from algotrader.common.db.corporate_actions import CorporateActionRepository
from algotrader.common.db.repositories import (
    BarRepository,
    DailyStatusRepository,
    InstrumentRepository,
    UniverseFilterRepository,
)
from algotrader.common.enums import SurveillanceCategory
from algotrader.common.weekly import StoreGapError
from algotrader.premarket.hard_filters import (
    Exclusion,
    HardFilterError,
    HardFilterReader,
    apply_spreads,
    store_report,
    window,
)

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]
_STATUS = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
CAL = MarketCalendar(_STATUS.dates, covers_years=_STATUS.covers_years)
D = Decimal
CRORE = D(10) ** 7
T = dt.date(2026, 12, 11)
SESSIONS = window(CAL, T)
SPLIT_EX = SESSIONS[10]
GAP_DAY = SESSIONS[3]
FILTERS = HardFilters()

#: symbol -> (status for T or None, close, volume, range %); HFSPL's are its
#: raw values AFTER its 1:2 split (before it: twice the price, half the volume).
STOCKS: dict[str, tuple[dict[str, Any] | None, str, int, str]] = {
    "HFAAA": ({}, "250", 900_000, "3"),
    "HFBBB": ({"is_t2t": True}, "250", 900_000, "3"),
    "HFCCC": (None, "250", 900_000, "3"),
    "HFSPL": ({}, "200", 600_000, "3"),
    "HFGAP": ({}, "250", 900_000, "3"),
    "HFLOW": (
        {"is_asm": True, "asm_category": SurveillanceCategory.LONG_TERM},
        "250",
        100_000,
        "3",
    ),
}
UNLISTED = "HFZZZ"
EXPECTED: dict[str, tuple[str, ...]] = {
    "HFAAA": (),
    "HFBBB": ("exclude_t2t",),
    "HFCCC": (
        "exclude_t2t",
        "exclude_asm_gsm",
        "exclude_fno_ban",
        "exclude_earnings_today",
        "min_circuit_band_pct",
        "min_market_cap_cr",
    ),
    "HFSPL": (),
    "HFGAP": ("min_avg_volume_20d", "min_avg_daily_range_pct"),
    "HFLOW": ("exclude_asm_gsm", "min_avg_volume_20d"),
}


def _open(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(9, 15), tzinfo=IST).astimezone(dt.UTC)


def _owner(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _status(sid: int, over: dict[str, Any]) -> dict[str, Any]:
    return {
        "symbol_id": sid,
        "trade_date": T,
        "is_t2t": False,
        "is_asm": False,
        "asm_category": None,
        "is_gsm": False,
        "gsm_stage": None,
        "is_fno_ban": False,
        "has_earnings_today": False,
        "has_circuit_band": False,  # NSE's "No Band"
        "circuit_band_pct": None,
        "market_cap_rs": 12_000 * CRORE,
        **over,
    }


def _bar(sid: int, day: dt.date, close: Decimal, volume: int, range_pct: Decimal) -> dict:
    half = (close * range_pct / 200).quantize(D("0.0001"))
    return {
        "symbol_id": sid,
        "timeframe": "1d",
        "ts": _open(day),
        "open": close,
        "high": close + half,
        "low": close - half,
        "close": close,
        "volume": volume,
        "trade_count": 10,
        "vwap": close,
        "synthetic": False,
    }


def _wipe(owner: str) -> None:
    names = [*STOCKS]
    with psycopg.connect(_owner(owner), autocommit=True) as conn:
        for table in ("universe_filter", "instrument_daily_status", "ohlcv", "corporate_action"):
            conn.execute(
                f"DELETE FROM {table} WHERE symbol_id IN "
                "(SELECT id FROM instruments WHERE tradingsymbol = ANY(%s))",
                (names,),
            )
        conn.execute("DELETE FROM instruments WHERE tradingsymbol = ANY(%s)", (names,))


async def _seed(factory: async_sessionmaker[AsyncSession]) -> None:
    async with db_engine.unit_of_work(factory) as session:
        await InstrumentRepository(session).upsert(
            [
                {
                    "tradingsymbol": s,
                    "exchange": "NSE",
                    "broker_token": f"hf-{i}",
                    "tick_size": D("0.05"),
                    "lot_size": 1,
                }
                for i, s in enumerate(STOCKS)
            ]
        )
    async with db_engine.unit_of_work(factory) as session:
        instruments = InstrumentRepository(session)
        await instruments.refresh_cache()
        bars, statuses = [], []
        for symbol, (status, close, volume, range_pct) in STOCKS.items():
            sid = await instruments.symbol_id(symbol)
            if status is not None:
                statuses.append(_status(sid, status))
            for day in SESSIONS:
                if symbol == "HFGAP" and day == GAP_DAY:
                    continue
                c, v = D(close), volume
                if symbol == "HFSPL" and day < SPLIT_EX:
                    c, v = c * 2, v // 2  # before the 1:2 split: twice the price, half the shares
                bars.append(_bar(sid, day, c, v, D(range_pct)))
            # ON the trade date: a bar the filters must never read.
            bars.append(_bar(sid, T, D("50"), 0, D("0.1")))
        await BarRepository(session, instruments).bulk_upsert(bars)
        await DailyStatusRepository(session, instruments).upsert(statuses)
        actions = CorporateActionRepository(session)
        sid = await instruments.symbol_id("HFSPL")
        await actions.upsert(
            [
                {
                    "symbol_id": sid,
                    "action_type": "SPLIT",
                    "ex_date": SPLIT_EX,
                    "ratio_from": D(1),
                    "ratio_to": D(2),
                    "source": "test",
                }
            ]
        )
        assert await actions.recompute_factors(sid) > 0


async def _seeded(url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    _wipe(url)
    engine = db_engine.create_engine_from_url(url)
    factory = db_engine.create_session_factory(engine)
    await _seed(factory)
    try:
        yield factory
    finally:
        await engine.dispose()
        _wipe(url)


@pytest.fixture
async def store(migrated_database: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async for factory in _seeded(migrated_database):
        yield factory


_SET_HFAAA_MARKET_CAP = (
    "UPDATE instrument_daily_status SET market_cap_rs = %s::numeric "
    "WHERE trade_date = %s AND symbol_id = "
    "(SELECT id FROM instruments WHERE tradingsymbol = 'HFAAA')"
)


def _reader(factory: Any, filters: HardFilters = FILTERS) -> HardFilterReader:
    return HardFilterReader(factory, CAL, filters)


class TestTheReader:
    async def test_each_stock_fails_exactly_its_own_filters(self, store) -> None:
        report = await _reader(store).read([*STOCKS, UNLISTED], trade_date=T)
        assert {s: v.excluded_by for s, v in report.verdicts.items()} == EXPECTED
        assert report.session == SESSIONS[-1]
        assert report.survivors == ("HFAAA", "HFSPL")
        assert report.pending == ("max_spread_pct",)

    async def test_a_split_inside_the_window_is_read_on_today_s_basis(self, store) -> None:
        """Raw, HFSPL averaged 450,000 shares - below the floor. Adjusted, its
        pre-split sessions count twice the shares, and it averages 600,000."""
        report = await _reader(store, HardFilters(min_avg_volume_20d=600_000)).read(
            ["HFSPL"], trade_date=T
        )
        assert report.verdicts["HFSPL"].excluded == ()
        stricter = await _reader(store, HardFilters(min_avg_volume_20d=600_001)).read(
            ["HFSPL"], trade_date=T
        )
        assert stricter.verdicts["HFSPL"].excluded[0].detail == (
            "average volume 600,000 below 600,001"
        )

    async def test_a_bar_on_the_trade_date_is_never_read(self, store) -> None:
        """Each stock holds a bar ON T closing at 50 with no volume: read, it
        would fail the price floor and every average."""
        report = await _reader(store).read(["HFAAA"], trade_date=T)
        assert report.verdicts["HFAAA"].excluded == ()

    async def test_a_symbol_the_master_does_not_hold_is_named_and_not_judged(self, store) -> None:
        report = await _reader(store).read(["HFAAA", UNLISTED], trade_date=T)
        assert report.not_in_master == (UNLISTED,)
        assert UNLISTED not in report.verdicts
        assert UNLISTED not in report.survivors

    async def test_a_session_the_store_lacks_refuses_the_day(
        self, store, migrated_database
    ) -> None:
        with psycopg.connect(_owner(migrated_database), autocommit=True) as conn:
            conn.execute(
                "DELETE FROM ohlcv WHERE ts = %s AND symbol_id IN "
                "(SELECT id FROM instruments WHERE tradingsymbol = ANY(%s))",
                (_open(SESSIONS[5]), list(STOCKS)),
            )
            held = conn.execute(
                "SELECT count(*) FROM ohlcv WHERE timeframe = '1d' AND ts = %s",
                (_open(SESSIONS[5]),),
            ).fetchone()
        assert held == (0,), "another test left bars on this session; this one needs none"
        with pytest.raises(StoreGapError, match=SESSIONS[5].isoformat()):
            await _reader(store).read(list(STOCKS), trade_date=T)

    async def test_a_closed_day_is_not_a_trade_date(self, store) -> None:
        with pytest.raises(HardFilterError, match="2026-11-24 is not a trading day"):
            await _reader(store).read(list(STOCKS), trade_date=dt.date(2026, 11, 24))

    async def test_nothing_to_judge_is_refused_not_stored_as_nothing(self, store) -> None:
        """Stored, an empty report would replace the day's verdicts with none
        and read as a quiet success."""
        with pytest.raises(HardFilterError, match="no symbols to filter"):
            await _reader(store).read([], trade_date=T)
        with pytest.raises(HardFilterError, match=f"none of the 1 symbol.*first: {UNLISTED}"):
            await _reader(store).read([UNLISTED], trade_date=T)

    async def test_a_stored_nan_excludes_only_its_stock(self, store, migrated_database) -> None:
        """The premise of QA-SEC-62, probed: PostgreSQL's numeric(18,2) takes
        NaN through ``market_cap_positive`` (> 0: NaN sorts above every number).
        Read as a number, it crashed the whole day's filters."""
        with psycopg.connect(_owner(migrated_database), autocommit=True) as conn:
            conn.execute(_SET_HFAAA_MARKET_CAP, ("NaN", T))
        report = await _reader(store).read(list(STOCKS), trade_date=T)
        assert report.verdicts["HFAAA"].excluded == (
            Exclusion("min_market_cap_cr", "market cap not a finite number (NaN)"),
        )
        assert report.survivors == ("HFSPL",)  # the rest of the day is still judged

    def test_the_column_itself_refuses_infinity(self, store, migrated_database) -> None:
        """Half the premise was wrong: a numeric WITH a precision cannot hold
        an infinite value - so the filter's own guard is what stands between
        an unconstrained writer and a passing floor, not the schema."""
        with (
            psycopg.connect(_owner(migrated_database), autocommit=True) as conn,
            pytest.raises(psycopg.errors.NumericValueOutOfRange, match="infinite"),
        ):
            conn.execute(_SET_HFAAA_MARKET_CAP, ("Infinity", T))


class TestTheStatusBatch:
    async def test_it_answers_what_one_symbol_at_a_time_answers(self, store) -> None:
        async with db_engine.read_only(store) as db:
            instruments = InstrumentRepository(db)
            await instruments.refresh_cache()
            repo = DailyStatusRepository(db, instruments)
            batch = await repo.for_symbols([*STOCKS], T)
            singles = {s: await repo.for_symbol(s, T) for s in STOCKS}
        assert set(batch) == {s for s, v in STOCKS.items() if v[0] is not None}
        assert "HFCCC" not in batch  # absent - never a row of defaults
        assert singles["HFCCC"] is None
        for symbol, row in batch.items():
            assert row == singles[symbol]
        assert batch["HFLOW"]["asm_category"] == SurveillanceCategory.LONG_TERM

    async def test_it_reads_the_trade_date_and_the_symbols_asked_for_only(self, store) -> None:
        """HFCCC has a row for the session BEFORE T and none for T; asked for
        one symbol, the batch answers one."""
        async with db_engine.unit_of_work(store) as db:
            instruments = InstrumentRepository(db)
            await instruments.refresh_cache()
            sid = await instruments.symbol_id("HFCCC")
            await DailyStatusRepository(db, instruments).upsert(
                [{"symbol_id": sid, "trade_date": SESSIONS[-1], "is_t2t": False}]
            )
        async with db_engine.read_only(store) as db:
            instruments = InstrumentRepository(db)
            await instruments.refresh_cache()
            repo = DailyStatusRepository(db, instruments)
            assert "HFCCC" not in await repo.for_symbols([*STOCKS], T)
            assert set(await repo.for_symbols(["HFAAA"], T)) == {"HFAAA"}
            assert set(await repo.for_symbols(["HFCCC"], SESSIONS[-1])) == {"HFCCC"}  # control
            assert await repo.for_symbols([], T) == {}


async def _stored(factory: Any) -> dict[str, dict[str, Any]]:
    async with db_engine.read_only(factory) as db:
        instruments = InstrumentRepository(db)
        await instruments.refresh_cache()
        return await UniverseFilterRepository(db, instruments).for_day(T)


class TestTheVerdictsAreQueryable:
    async def test_why_a_stock_was_excluded_is_one_row(self, store) -> None:
        report = await _reader(store).read(list(STOCKS), trade_date=T)
        assert await store_report(store, report) == len(STOCKS)
        async with db_engine.read_only(store) as db:
            instruments = InstrumentRepository(db)
            await instruments.refresh_cache()
            why = await UniverseFilterRepository(db, instruments).why("HFLOW", T)
            never = await UniverseFilterRepository(db, instruments).why("HFLOW", SESSIONS[0])
        assert why is not None
        assert why["excluded_by"] == ("exclude_asm_gsm", "min_avg_volume_20d")
        assert why["reasons"] == ("ASM LONG_TERM", "average volume 100,000 below 500,000")
        assert why["pending"] == ("max_spread_pct",)
        assert never is None  # the filters never judged that day

    async def test_the_stored_day_is_the_report(self, store) -> None:
        report = await _reader(store).read(list(STOCKS), trade_date=T)
        await store_report(store, report)
        stored = await _stored(store)
        assert {s: r["excluded_by"] for s, r in stored.items()} == EXPECTED
        assert {s: (r["excluded_by"], r["reasons"], r["pending"]) for s, r in stored.items()} == {
            row["symbol"]: (row["excluded_by"], row["reasons"], row["pending"])
            for row in report.rows()
        }

    async def test_a_run_again_replaces_the_day(self, store) -> None:
        await store_report(store, await _reader(store).read(list(STOCKS), trade_date=T))
        again = await _reader(store).read(["HFAAA"], trade_date=T)
        assert await store_report(store, again) == 1
        assert set(await _stored(store)) == {"HFAAA"}

    async def test_a_run_replaces_its_own_day_and_no_other(self, store) -> None:
        other = SESSIONS[-1]
        async with db_engine.unit_of_work(store) as db:
            instruments = InstrumentRepository(db)
            await instruments.refresh_cache()
            await UniverseFilterRepository(db, instruments).replace_day(
                other,
                [
                    {
                        "symbol": "HFBBB",
                        "excluded_by": ("exclude_t2t",),
                        "reasons": ("trade-for-trade (T2T) series",),
                        "pending": (),
                    }
                ],
            )
        await store_report(store, await _reader(store).read(["HFAAA"], trade_date=T))
        assert set(await _stored(store)) == {"HFAAA"}  # T's rows only
        async with db_engine.read_only(store) as db:
            instruments = InstrumentRepository(db)
            await instruments.refresh_cache()
            kept = await UniverseFilterRepository(db, instruments).for_day(other)
        assert set(kept) == {"HFBBB"}
        assert kept["HFBBB"]["excluded_by"] == ("exclude_t2t",)

    async def test_the_pre_open_resolves_what_was_pending(self, store) -> None:
        report = await _reader(store).read(list(STOCKS), trade_date=T)
        not_before = dt.datetime.combine(T, dt.time(9, 0), tzinfo=IST)
        final = apply_spreads(report, {}, filters=FILTERS, not_before=not_before)
        await store_report(store, final)
        stored = await _stored(store)
        assert all(r["pending"] == () for r in stored.values())
        assert stored["HFAAA"]["excluded_by"] == ("max_spread_pct",)
        assert stored["HFAAA"]["reasons"] == ("no quote at the pre-open",)
        assert stored["HFBBB"]["excluded_by"] == ("exclude_t2t",)  # needed no quote


class TestTheTableStoresTheWordsAndNothingElse:
    @pytest.mark.parametrize(
        ("excluded_by", "reasons", "pending", "constraint"),
        [
            pytest.param(["exclude_penny"], ["x"], [], "excluded_by_known", id="unknown-filter"),
            pytest.param([], [], ["min_pric"], "pending_known", id="unknown-pending"),
            pytest.param(["min_price"], [], [], "a_reason_each", id="no-reason"),
            pytest.param(["min_price"], ["a", "b"], [], "a_reason_each", id="two-reasons"),
            pytest.param(["min_price"], [""], [], "reasons_said", id="empty-reason"),
            pytest.param(["min_price"], ["x"], ["min_price"], "excluded_or_pending", id="both"),
        ],
    )
    def test_it_refuses(self, migrated_database, excluded_by, reasons, pending, constraint) -> None:
        with psycopg.connect(_owner(migrated_database)) as conn:
            sid = conn.execute(
                "INSERT INTO instruments (tradingsymbol, exchange, broker_token, tick_size, "
                "lot_size) VALUES ('HFCHK', 'NSE', 'hf-chk', 0.05, 1) RETURNING id"
            ).fetchone()[0]
            with pytest.raises(psycopg.errors.CheckViolation, match=constraint):
                conn.execute(
                    "INSERT INTO universe_filter (trade_date, symbol_id, excluded_by, reasons, "
                    "pending) VALUES (%s, %s, %s, %s, %s)",
                    (T, sid, excluded_by, reasons, pending),
                )
            conn.rollback()

    def test_the_control_a_real_verdict_is_stored(self, migrated_database) -> None:
        with psycopg.connect(_owner(migrated_database)) as conn:
            sid = conn.execute(
                "INSERT INTO instruments (tradingsymbol, exchange, broker_token, tick_size, "
                "lot_size) VALUES ('HFCHK', 'NSE', 'hf-chk', 0.05, 1) RETURNING id"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO universe_filter (trade_date, symbol_id, excluded_by, reasons, "
                "pending) VALUES (%s, %s, %s, %s, %s)",
                (T, sid, ["exclude_t2t", "min_price"], ["T2T", "below"], ["max_spread_pct"]),
            )
            stored = conn.execute(
                "SELECT excluded_by, reasons, pending FROM universe_filter "
                "WHERE trade_date = %s AND symbol_id = %s",
                (T, sid),
            ).fetchone()
            assert stored == (["exclude_t2t", "min_price"], ["T2T", "below"], ["max_spread_pct"])
            conn.rollback()


# ---------------------------------------------------------------------------
# The command, as an operator runs it
# ---------------------------------------------------------------------------


@pytest.fixture
async def deployed(deployed_database: dict[str, str]) -> AsyncIterator[dict[str, str]]:
    async for _factory in _seeded(deployed_database["owner"]):
        yield deployed_database


def _config(tmp_path: Path, symbols: list[str]) -> Path:
    path = tmp_path / "system.yaml"
    listed = ", ".join(symbols)
    path.write_text(f"universe:\n  base: custom\n  custom_symbols: [{listed}]\n", encoding="utf-8")
    return path


def _run(url: str, *argv: str) -> subprocess.CompletedProcess[str]:
    script = CODE / "scripts" / "filter_universe.py"
    return subprocess.run(  # a fixed command: this interpreter, this repository's script
        [sys.executable, str(script), *argv],
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def _rows(owner: str) -> dict[str, list[str]]:
    with psycopg.connect(_owner(owner)) as conn:
        return {
            name: list(excluded)
            for name, excluded in conn.execute(
                "SELECT i.tradingsymbol, f.excluded_by FROM universe_filter f "
                "JOIN instruments i ON i.id = f.symbol_id WHERE f.trade_date = %s",
                (T,),
            ).fetchall()
        }


class TestTheCommand:
    def test_the_services_login_prints_the_funnel_and_stores_the_day(
        self, deployed, tmp_path
    ) -> None:
        config = _config(tmp_path, list(STOCKS))
        done = _run(deployed["svc"], "--date", T.isoformat(), "--config", str(config))
        assert done.returncode == 0, done.stderr[-2000:]
        out = done.stdout
        assert "base universe custom: 6 symbols" in out
        assert "2 of 6 survive, spread pending until the pre-open" in out
        assert re.search(r"^  exclude_t2t +applied +excludes +2  leaves 4$", out, re.M)
        assert re.search(r"^  max_spread_pct +pending +excludes +-  leaves 2$", out, re.M)
        assert "  EXCLUDED HFBBB: exclude_t2t: trade-for-trade (T2T) series" in out
        assert "6 verdict(s) stored for 2026-12-11" in out
        assert "ALERT" not in out
        assert _rows(deployed["owner"]) == {s: list(e) for s, e in EXPECTED.items()}

    def test_why_reads_one_stored_verdict(self, deployed, tmp_path) -> None:
        config = _config(tmp_path, list(STOCKS))
        assert (
            _run(deployed["svc"], "--date", T.isoformat(), "--config", str(config)).returncode == 0
        )
        done = _run(deployed["svc"], "--date", T.isoformat(), "--why", "HFLOW")
        assert done.returncode == 0, done.stderr[-2000:]
        assert "HFLOW 2026-12-11: EXCLUDED" in done.stdout
        decided = re.search(r"\(decided (\d{4}-\d\d-\d\d \d\d:\d\d) IST\)", done.stdout)
        assert decided is not None, done.stdout
        with psycopg.connect(_owner(deployed["owner"])) as conn:
            at = conn.execute(
                "SELECT decided_at FROM universe_filter f JOIN instruments i ON i.id = f.symbol_id "
                "WHERE i.tradingsymbol = 'HFLOW' AND f.trade_date = %s",
                (T,),
            ).fetchone()[0]
        assert decided[1] == f"{at.astimezone(IST):%Y-%m-%d %H:%M}"  # the clock, in IST
        assert "  exclude_asm_gsm: ASM LONG_TERM" in done.stdout
        assert "  min_avg_volume_20d: average volume 100,000 below 500,000" in done.stdout
        assert "  max_spread_pct: pending until the pre-open" in done.stdout
        nothing = _run(deployed["svc"], "--date", SESSIONS[0].isoformat(), "--why", "HFLOW")
        assert nothing.returncode == 1
        assert "no verdict" in nothing.stdout

    def test_too_few_survivors_is_an_alert_and_exit_1(self, deployed, tmp_path) -> None:
        config = _config(tmp_path, ["HFAAA", "HFBBB", "HFCCC", "HFGAP", "HFLOW"])
        done = _run(deployed["svc"], "--date", T.isoformat(), "--config", str(config))
        assert done.returncode == 1, done.stderr[-2000:]
        assert "ALERT: 1 survivors is fewer than 2" in done.stdout
        assert len(_rows(deployed["owner"])) == 5  # the verdicts are true, and stored

    def test_a_login_that_could_rewrite_the_record_is_refused(self, deployed, tmp_path) -> None:
        config = _config(tmp_path, list(STOCKS))
        done = _run(deployed["owner"], "--date", T.isoformat(), "--config", str(config))
        assert done.returncode == 2, done.stderr[-2000:]
        assert "refused:" in done.stderr and "algotrader_svc" in done.stderr
        assert _rows(deployed["owner"]) == {}

    def test_a_closed_day_is_refused_and_nothing_is_written(self, deployed, tmp_path) -> None:
        config = _config(tmp_path, list(STOCKS))
        done = _run(deployed["svc"], "--date", "2026-11-24", "--config", str(config))
        assert done.returncode == 1
        assert "refused: 2026-11-24 is not a trading day" in done.stderr
        assert _rows(deployed["owner"]) == {}
