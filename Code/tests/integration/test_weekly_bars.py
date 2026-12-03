"""E03-S05 against the real schema: weekly bars read from the stored daily ones.

Raw daily bars go in through ``BarRepository.bulk_upsert``, a split is recorded
through ``CorporateActionRepository`` and its real ``recompute_factors``, and
the weeks come out of ``BarRepository.weekly_batch`` - adjusted, sealed, and
in a constant number of queries. Each test runs in one transaction that is
rolled back; it starts by clearing the daily bars inside it, so "where the
store begins" is the test's to set.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from algotrader.common.calendar import IST, MarketCalendar, load_holidays_with_status
from algotrader.common.db import engine as db_engine
from algotrader.common.db.corporate_actions import CorporateActionRepository
from algotrader.common.db.repositories import BarRepository, InstrumentRepository
from algotrader.common.enums import Timeframe
from algotrader.common.models.market import Bar
from algotrader.common.weekly import StoreGapError

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]
_STATUS = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
CAL = MarketCalendar(_STATUS.dates, covers_years=_STATUS.covers_years)
SYMBOLS = ("WKAAA", "WKBBB", "WKCCC")
FIRST, LAST = dt.date(2026, 1, 1), dt.date(2026, 2, 3)  # a Thursday, a Tuesday
SESSIONS = CAL.trading_days_between(FIRST, LAST)
FRIDAY = dt.date(2026, 1, 23)  # the split test's week ends


def _open(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(9, 15), tzinfo=IST).astimezone(dt.UTC)


def _raw(sid: int, day: dt.date, base: Decimal, volume: int = 1000) -> dict[str, Any]:
    """A day priced from ``base``: open base, high base+5, low base-5, close base+1."""
    return {
        "symbol_id": sid,
        "timeframe": "1d",
        "ts": _open(day),
        "open": base,
        "high": base + 5,
        "low": base - 5,
        "close": base + 1,
        "volume": volume,
        "trade_count": 10,
        "vwap": base,
        "synthetic": False,
    }


class _QueryCounter:
    def __init__(self, engine: AsyncEngine) -> None:
        self._sync_engine = engine.sync_engine
        self.count = 0

    def _on_execute(self, *_args: object, **_kw: object) -> None:
        self.count += 1

    def __enter__(self) -> _QueryCounter:
        self.count = 0
        event.listen(self._sync_engine, "before_cursor_execute", self._on_execute)
        return self

    def __exit__(self, *_exc: object) -> None:
        event.remove(self._sync_engine, "before_cursor_execute", self._on_execute)


@pytest.fixture
async def engine(migrated_database: str) -> AsyncIterator[AsyncEngine]:
    eng = db_engine.create_engine_from_url(migrated_database)
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    factory = db_engine.create_session_factory(engine)
    async with factory() as s:
        await s.execute(text("DELETE FROM ohlcv WHERE timeframe = '1d'"))
        yield s
        await s.rollback()


@pytest.fixture
async def instruments(session: AsyncSession) -> InstrumentRepository:
    repo = InstrumentRepository(session)
    await repo.upsert(
        [
            {
                "tradingsymbol": s,
                "exchange": "NSE",
                "broker_token": f"wk-{i}",
                "tick_size": Decimal("0.05"),
                "lot_size": 1,
            }
            for i, s in enumerate(SYMBOLS)
        ]
    )
    await session.flush()
    await repo.refresh_cache()
    return repo


@pytest.fixture
async def bars(session: AsyncSession, instruments: InstrumentRepository) -> BarRepository:
    """Every symbol on every session from Thu 1 Jan to Tue 3 Feb 2026, each
    day's base price its day of the year, so any bar names its own days."""
    repo = BarRepository(session, instruments)
    rows = []
    for i, symbol in enumerate(SYMBOLS):
        sid = await instruments.symbol_id(symbol)
        for day in SESSIONS:
            base = Decimal(100 * (i + 1) + day.timetuple().tm_yday)
            rows.append(_raw(sid, day, base))
    await repo.bulk_upsert(rows)
    await session.flush()
    return repo


def _sid(bars_: list[dict[str, Any]]) -> list[str]:
    return [b["open_ts"].astimezone(IST).date().isoformat() for b in bars_]


class TestTheWeeksFromTheStore:
    async def test_sealed_weeks_only_and_never_the_half_week_the_store_begins_in(
        self, bars: BarRepository
    ) -> None:
        """Through Tue 3 Feb: the week of 2 Feb is in progress, the week of
        29 Dec is the store's first and half of it was never loaded."""
        weeks = await bars.weekly_batch(SYMBOLS, 52, calendar=CAL, through=LAST)
        assert set(weeks) == set(SYMBOLS)
        for series in weeks.values():
            assert _sid(series) == ["2026-01-05", "2026-01-12", "2026-01-19", "2026-01-27"]

    async def test_a_week_is_its_sessions_hand_checked(self, bars: BarRepository) -> None:
        """WKAAA, week of 12 Jan (Thursday 15 Jan was the Maharashtra election
        closure): days 12, 13, 14, 16 Jan - day-of-year 12, 13, 14, 16."""
        weeks = await bars.weekly_batch(["WKAAA"], 52, calendar=CAL, through=LAST)
        week = next(b for b in weeks["WKAAA"] if _sid([b]) == ["2026-01-12"])
        assert (week["open"], week["high"], week["low"], week["close"]) == (
            Decimal("112.0000"),  # 100 + 12
            Decimal("121.0000"),  # 100 + 16 + 5
            Decimal("107.0000"),  # 100 + 12 - 5
            Decimal("117.0000"),  # 100 + 16 + 1
        )
        assert week["volume"] == 4000
        assert week["vwap"] == Decimal("113.7500")  # (112 + 113 + 114 + 116) / 4
        assert week["timeframe"] == Timeframe.W1.value

    async def test_the_republic_day_week_is_stamped_tuesday(self, bars: BarRepository) -> None:
        weeks = await bars.weekly_batch(["WKBBB"], 1, calendar=CAL, through=dt.date(2026, 1, 30))
        (week,) = weeks["WKBBB"]
        assert week["open_ts"] == dt.datetime(2026, 1, 27, 3, 45, tzinfo=dt.UTC)
        assert week["volume"] == 4000
        assert (week["open"], week["close"]) == (Decimal("227.0000"), Decimal("231.0000"))

    async def test_every_bar_builds_the_model_the_warm_up_takes(self, bars: BarRepository) -> None:
        weeks = await bars.weekly_batch(SYMBOLS, 52, calendar=CAL, through=LAST)
        built = [Bar(**b) for series in weeks.values() for b in series]
        assert len(built) == 12 and {b.timeframe for b in built} == {Timeframe.W1}

    async def test_fewer_weeks_than_asked_is_the_history_there_is(
        self, bars: BarRepository
    ) -> None:
        weeks = await bars.weekly_batch(["WKCCC"], 2, calendar=CAL, through=LAST)
        assert _sid(weeks["WKCCC"]) == ["2026-01-19", "2026-01-27"]


class TestOnlyTheDailyBarsAreRead:
    async def test_intraday_bars_in_the_window_do_not_enter_a_week(
        self, bars: BarRepository, instruments: InstrumentRepository
    ) -> None:
        """Hourly bars inside the week of 12 Jan, priced far outside its days:
        the week is still its daily bars'."""
        sid = await instruments.symbol_id("WKAAA")
        hourly = [
            {
                **_raw(sid, dt.date(2026, 1, 13), Decimal(9000)),
                "timeframe": "1h",
                "ts": _open(dt.date(2026, 1, 13)) + dt.timedelta(hours=h),
            }
            for h in range(3)
        ]
        await bars.bulk_upsert(hourly)
        weeks = await bars.weekly_batch(["WKAAA"], 52, calendar=CAL, through=LAST)
        week = next(b for b in weeks["WKAAA"] if _sid([b]) == ["2026-01-12"])
        assert (week["high"], week["volume"]) == (Decimal("121.0000"), 4000)


class TestASplitInsideAWeek:
    async def test_the_week_is_on_one_basis_once_the_split_is_recorded(
        self, session: AsyncSession, instruments: InstrumentRepository
    ) -> None:
        """A 1:5 split effective Wednesday 21 Jan: the raw days before it are
        five times the days after. Unrecorded, the raw week spans both bases
        (the control); recorded, the week is on today's basis throughout."""
        repo = BarRepository(session, instruments)
        sid = await instruments.symbol_id("WKAAA")
        rows = [
            _raw(sid, d, Decimal(1000) if d < dt.date(2026, 1, 21) else Decimal(200))
            for d in CAL.trading_days_between(dt.date(2026, 1, 19), dt.date(2026, 1, 23))
        ]
        await repo.bulk_upsert(rows)
        await session.flush()

        (raw_week,) = (await repo.weekly_batch(["WKAAA"], 1, calendar=CAL, through=FRIDAY))["WKAAA"]
        assert (raw_week["high"], raw_week["low"]) == (Decimal("1005.0000"), Decimal("195.0000"))

        actions = CorporateActionRepository(session)
        await actions.upsert(
            [
                {
                    "symbol_id": sid,
                    "action_type": "SPLIT",
                    "ex_date": dt.date(2026, 1, 21),
                    "ratio_from": Decimal(1),
                    "ratio_to": Decimal(5),
                    "source": "test",
                }
            ]
        )
        assert await actions.recompute_factors(sid) > 0
        await session.flush()
        (week,) = (await repo.weekly_batch(["WKAAA"], 1, calendar=CAL, through=FRIDAY))["WKAAA"]
        assert (week["open"], week["high"], week["low"], week["close"]) == (
            Decimal("200.0000"),  # Monday's 1000, on today's basis
            Decimal("205.0000"),
            Decimal("195.0000"),
            Decimal("201.0000"),
        )
        # Volume on today's basis too: 2 days x 1000 x 5 + 3 days x 1000.
        assert week["volume"] == 13_000


class TestTheStoresGaps:
    async def test_a_session_the_store_lacks_is_refused_by_date(
        self, session: AsyncSession, bars: BarRepository
    ) -> None:
        await session.execute(
            text("DELETE FROM ohlcv WHERE timeframe = '1d' AND ts = :ts"),
            {"ts": _open(dt.date(2026, 1, 14))},
        )
        with pytest.raises(StoreGapError, match="2026-01-14"):
            await bars.weekly_batch(SYMBOLS, 52, calendar=CAL, through=LAST)

    async def test_a_stock_absent_from_a_session_is_a_stock_that_did_not_trade(
        self, session: AsyncSession, bars: BarRepository, instruments: InstrumentRepository
    ) -> None:
        """The control: one symbol missing a day is not a gap in the store."""
        sid = await instruments.symbol_id("WKCCC")
        await session.execute(
            text("DELETE FROM ohlcv WHERE timeframe = '1d' AND ts = :ts AND symbol_id = :sid"),
            {"ts": _open(dt.date(2026, 1, 14)), "sid": sid},
        )
        weeks = await bars.weekly_batch(SYMBOLS, 52, calendar=CAL, through=LAST)
        week = next(b for b in weeks["WKCCC"] if _sid([b]) == ["2026-01-12"])
        assert week["volume"] == 3000
        other = next(b for b in weeks["WKAAA"] if _sid([b]) == ["2026-01-12"])
        assert other["volume"] == 4000

    async def test_an_empty_store_is_no_weeks(
        self, session: AsyncSession, instruments: InstrumentRepository
    ) -> None:
        repo = BarRepository(session, instruments)
        assert await repo.first_daily_session() is None
        assert await repo.weekly_batch(SYMBOLS, 4, calendar=CAL, through=LAST) == {
            s: [] for s in SYMBOLS
        }

    async def test_a_store_younger_than_any_sealed_week_has_none(
        self, session: AsyncSession, instruments: InstrumentRepository
    ) -> None:
        """Monday and Tuesday of the week in progress: no week is over."""
        repo = BarRepository(session, instruments)
        sid = await instruments.symbol_id("WKAAA")
        await repo.bulk_upsert([_raw(sid, d, Decimal(100)) for d in SESSIONS[-2:]])
        await session.flush()
        assert await repo.weekly_batch(["WKAAA"], 4, calendar=CAL, through=LAST) == {"WKAAA": []}

    async def test_weeks_below_one_is_refused(self, bars: BarRepository) -> None:
        with pytest.raises(ValueError, match="at least 1"):
            await bars.weekly_batch(SYMBOLS, 0, calendar=CAL, through=LAST)

    async def test_the_store_begins_where_its_first_daily_bar_is(self, bars: BarRepository) -> None:
        assert await bars.first_daily_session() == FIRST


class TestOneReadForTheUniverse:
    async def test_the_query_count_does_not_grow_with_the_symbols(
        self, engine: AsyncEngine, bars: BarRepository
    ) -> None:
        """As ``warm_up_batch``: the 07:30 stage reads the whole eligible
        universe, and a per-symbol loop is what would miss its deadline."""
        with _QueryCounter(engine) as one:
            await bars.weekly_batch(SYMBOLS[:1], 52, calendar=CAL, through=LAST)
        with _QueryCounter(engine) as many:
            await bars.weekly_batch(SYMBOLS, 52, calendar=CAL, through=LAST)
        assert many.count == one.count == 3

    async def test_no_symbols_is_no_query(self, engine: AsyncEngine, bars: BarRepository) -> None:
        with _QueryCounter(engine) as none:
            assert await bars.weekly_batch([], 52, calendar=CAL, through=LAST) == {}
        assert none.count == 0


class TestAWeekIsNeverStored:
    async def test_a_weekly_row_is_refused_on_write(
        self, bars: BarRepository, instruments: InstrumentRepository
    ) -> None:
        sid = await instruments.symbol_id("WKAAA")
        row = {**_raw(sid, dt.date(2026, 1, 5), Decimal(100)), "timeframe": "1w"}
        with pytest.raises(ValueError, match="never stored"):
            await bars.bulk_upsert([row])

    @pytest.mark.parametrize("read", ["latest_n", "warm_up_batch", "range"])
    async def test_a_weekly_read_of_the_store_is_refused(self, bars: BarRepository, read) -> None:
        """Until E03-S05 each answered an empty list: an indicator that never
        warms, with nothing to say why."""
        calls = {
            "latest_n": lambda tf: bars.latest_n("WKAAA", tf, 5),
            "warm_up_batch": lambda tf: bars.warm_up_batch(["WKAAA"], tf, 5),
            "range": lambda tf: bars.range("WKAAA", tf, _open(FIRST), _open(LAST)),
        }
        with pytest.raises(ValueError, match="weekly_batch"):
            await calls[read](Timeframe.W1)
        assert await calls[read](Timeframe.D1)  # the control: daily reads answer
