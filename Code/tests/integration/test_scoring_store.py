"""E07-S03 against the real schema: the Tradeability Score read from the store
(and E07-S04's shortlist cut from it).

The unit tests prove each component and the composite on hand-built inputs.
This proves the seams: ``TradeabilityReader`` composing the instrument
master, the ADJUSTED daily bars (a split recorded through the real
``recompute_factors``), the weekly bars derived from them, the hourly bars
(none), E06-S07's relative strength over stored index closes, and the
configured weights - and equalling the pure path over the same bars; a bar
after the session asked for is never read; a session the store lacks is a
gap, not a stale bar for everyone.

The rows are committed (the reader opens its own sessions, as production
does), so the fixture removes what it added, at both ends (QA-E15-28).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from algotrader.common.calendar import IST, MarketCalendar, load_holidays_with_status
from algotrader.common.config import load_config
from algotrader.common.db import engine as db_engine
from algotrader.common.db.corporate_actions import CorporateActionRepository
from algotrader.common.db.index_closes import IndexCloseRepository
from algotrader.common.db.models import DailyPlan, Instrument, PlanCandidate
from algotrader.common.db.repositories import BarRepository, InstrumentRepository
from algotrader.common.enums import Direction, Timeframe
from algotrader.common.models.market import Bar
from algotrader.common.weekly import StoreGapError
from algotrader.premarket.explain import Standing, compare, describe, explain, standings
from algotrader.premarket.relative_strength import (
    NOT_IN_MASTER,
    RelativeStrengthReader,
    window_bounds,
)
from algotrader.premarket.scoring import (
    Breakdown,
    BreakdownError,
    Component,
    TradeabilityReader,
    inputs_from_bars,
    tradeability,
)
from algotrader.premarket.shortlist import Shortlist, ShortlistError, shortlist

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]
_STATUS = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
CAL = MarketCalendar(_STATUS.dates, covers_years=_STATUS.covers_years)
WEIGHTS = load_config(CODE / "config" / "system.yaml").universe.scoring_weights
D = Decimal
THROUGH = dt.date(2026, 12, 2)
AFTER = dt.date(2026, 12, 3)  # a bar the reader must not see
SESSIONS = CAL.trading_days_between(dt.date(2026, 8, 3), THROUGH)
RS_START, RS_END = window_bounds(CAL, THROUGH)
#: E07-S05: the session before, scored for the day-over-day comparison.
PREV = CAL.previous_trading_day(THROUGH)
PREV_START, PREV_END = window_bounds(CAL, PREV)
#: The plans this file stores carry this config hash, and only they are removed.
PLAN_TAG = "e07-s05-test"
SPLIT_EX = dt.date(2026, 11, 2)
#: symbol -> (sector, a price path: day index -> close before any split)
STOCKS: dict[str, tuple[str, Any]] = {
    "TSAAA": ("Information Technology", lambda i: 100 + i * 0.8),  # a steady rise
    "TSBBB": ("Information Technology", lambda i: 300 - i * 0.9),  # a steady fall
    "TSCCC": ("Automobile and Auto Components", lambda i: 200 + (i % 9) * 2.5),  # a range
    "TSSPL": ("Automobile and Auto Components", lambda i: 1000 + i * 3),  # 1:2 split inside
}
UNLISTED = "TSZZZ"
INDICES = {"Nifty 50": ("100", "110"), "Nifty IT": ("200", "242"), "Nifty Auto": ("50", "49.5")}


def _open(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(9, 15), tzinfo=IST).astimezone(dt.UTC)


def _owner(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _raw_close(symbol: str, i: int, day: dt.date) -> Decimal:
    close = D(str(round(STOCKS[symbol][1](i), 2)))
    if symbol == "TSSPL" and day >= SPLIT_EX:
        close = (close / 2).quantize(D("0.01"))  # trades at half after the 1:2 split
    return close


def _row(sid: int, day: dt.date, close: Decimal, volume: int) -> dict[str, Any]:
    return {
        "symbol_id": sid,
        "timeframe": "1d",
        "ts": _open(day),
        "open": close,
        "high": close + close / 100,
        "low": close - close / 100,
        "close": close,
        "volume": volume,
        "trade_count": 10,
        "vwap": close,
        "synthetic": False,
    }


def _wipe(url: str) -> None:
    names = [*STOCKS]
    with psycopg.connect(_owner(url), autocommit=True) as conn:
        # A stored plan's candidates point at the instruments: they go first.
        conn.execute("DELETE FROM daily_plan WHERE config_hash = %s", (PLAN_TAG,))
        conn.execute(
            "DELETE FROM plan_candidate WHERE symbol_id IN "
            "(SELECT id FROM instruments WHERE tradingsymbol = ANY(%s))",
            (names,),
        )
        for table in ("ohlcv", "corporate_action"):
            conn.execute(
                f"DELETE FROM {table} WHERE symbol_id IN "
                "(SELECT id FROM instruments WHERE tradingsymbol = ANY(%s))",
                (names,),
            )
        conn.execute("DELETE FROM instruments WHERE tradingsymbol = ANY(%s)", (names,))
        conn.execute(
            "DELETE FROM index_close WHERE trade_date = ANY(%s)",
            ([RS_START, RS_END, PREV_START, PREV_END],),
        )


async def _seed(factory: async_sessionmaker[Any]) -> None:
    async with db_engine.unit_of_work(factory) as session:
        await InstrumentRepository(session).upsert(
            [
                {
                    "tradingsymbol": s,
                    "exchange": "NSE",
                    "broker_token": f"ts-{i}",
                    "tick_size": D("0.05"),
                    "lot_size": 1,
                }
                for i, s in enumerate(STOCKS)
            ]
        )
    async with db_engine.unit_of_work(factory) as session:
        await InstrumentRepository(session).set_sectors({s: v[0] for s, v in STOCKS.items()})
    async with db_engine.unit_of_work(factory) as session:
        instruments = InstrumentRepository(session)
        await instruments.refresh_cache()
        rows = []
        for symbol in STOCKS:
            sid = await instruments.symbol_id(symbol)
            for i, day in enumerate([*SESSIONS, AFTER]):
                close = _raw_close(symbol, i, day)
                if day == AFTER:
                    close = close * 3  # a wild bar after the session asked for
                volume = 1000 + (i % 5) * 100 + (900 if day == THROUGH else 0)
                rows.append(_row(sid, day, close, volume))
        await BarRepository(session, instruments).bulk_upsert(rows)
        actions = CorporateActionRepository(session)
        sid = await instruments.symbol_id("TSSPL")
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
    async with db_engine.unit_of_work(factory) as session:
        await IndexCloseRepository(session).upsert(
            [
                {
                    "index_name": name,
                    "trade_date": day,
                    "open": None,
                    "high": None,
                    "low": None,
                    "close": D(close),
                }
                for name, ends in INDICES.items()
                for day, close in zip((RS_START, RS_END), ends, strict=True)
            ]
        )


@pytest.fixture
async def store(
    migrated_database: str,
) -> AsyncIterator[tuple[str, AsyncEngine, async_sessionmaker[Any]]]:
    _wipe(migrated_database)
    engine = db_engine.create_engine_from_url(migrated_database)
    factory = db_engine.create_session_factory(engine)
    await _seed(factory)
    yield migrated_database, engine, factory
    await engine.dispose()
    _wipe(migrated_database)


def _adjusted(symbol: str) -> list[Bar]:
    """The bars the reader should see: through THROUGH only, the split's
    earlier days on today's basis (factor 1/2)."""
    out = []
    for i, day in enumerate(SESSIONS):
        close = _raw_close(symbol, i, day)
        row = _row(0, day, close, 1000 + (i % 5) * 100 + (900 if day == THROUGH else 0))
        factor = D("0.5") if symbol == "TSSPL" and day < SPLIT_EX else D(1)
        volume = row["volume"] * 2 if factor != 1 else row["volume"]
        out.append(
            Bar(
                symbol=symbol,
                timeframe=Timeframe.D1,
                open_ts=row["ts"],
                open=(row["open"] * factor).quantize(D("0.0001")),
                high=(row["high"] * factor).quantize(D("0.0001")),
                low=(row["low"] * factor).quantize(D("0.0001")),
                close=(row["close"] * factor).quantize(D("0.0001")),
                volume=volume,
            )
        )
    return out


class TestTheReader:
    async def test_the_store_equals_the_pure_path_over_the_same_bars(self, store) -> None:
        _url, _engine, factory = store
        got = await TradeabilityReader(factory, CAL, WEIGHTS).read(
            [*STOCKS, UNLISTED], through=THROUGH
        )
        strengths = await RelativeStrengthReader(factory, CAL).read(list(STOCKS), through=THROUGH)
        want = tradeability(
            {s: inputs_from_bars(s, _adjusted(s)) for s in STOCKS},
            session=THROUGH,
            weights=WEIGHTS,
            strengths=strengths,
        )
        for symbol in STOCKS:
            g, w = got[symbol], want[symbol]
            assert (g.score, g.direction, g.missing, g.dropped, g.timeframes) == (
                w.score,
                w.direction,
                w.missing,
                w.dropped,
                w.timeframes,
            ), symbol
            assert {c: r.value for c, r in g.readings.items()} == {
                c: r.value for c, r in w.readings.items()
            }, symbol
        assert got[UNLISTED].score is None and got[UNLISTED].reason == NOT_IN_MASTER

    async def test_what_the_store_cannot_give_is_dropped_and_named(self, store) -> None:
        """~17 sealed weeks (no weekly EMA50) and no hourly bars: the trend is
        the daily's; nothing reads news: the catalyst is dropped."""
        _url, _engine, factory = store
        got = await TradeabilityReader(factory, CAL, WEIGHTS).read(list(STOCKS), through=THROUGH)
        rising, falling = got["TSAAA"], got["TSBBB"]
        assert rising.timeframes == (Timeframe.D1,) and rising.dropped == (Component.CATALYST_NEWS,)
        assert (rising.direction, falling.direction) == (Direction.LONG, Direction.SHORT)
        assert all(s.score is not None and D(0) <= s.score <= D(100) for s in got.values())

    async def test_the_split_is_read_on_one_basis(self, store) -> None:
        """Unrecorded, the 1:2 split would be a 50% one-day fall: an ATR far
        past the band and a falling trend. Recorded, the rise is a rise."""
        _url, _engine, factory = store
        got = await TradeabilityReader(factory, CAL, WEIGHTS).read(["TSSPL"], through=THROUGH)
        split = got["TSSPL"]
        assert split.direction is Direction.LONG
        assert split.readings[Component.VOLATILITY_FITNESS].value is not None
        assert "daily ATR" in split.readings[Component.VOLATILITY_FITNESS].why
        atr_pct = D(split.readings[Component.VOLATILITY_FITNESS].why.split()[2].rstrip("%"))
        # ~2.0% on one basis; the unrecorded split's one-day TR leaves ~3.4%.
        assert atr_pct < D("2.5")

    async def test_a_bar_after_the_session_is_never_read(self, store) -> None:
        """3 Dec's bars are in the store at three times the price: read as of
        2 Dec, the last session is 2 Dec's, its volume against the 20 before."""
        _url, _engine, factory = store
        as_of = await TradeabilityReader(factory, CAL, WEIGHTS).read(["TSAAA"], through=THROUGH)
        volumes = [b.volume for b in _adjusted("TSAAA")]
        ratio = D(volumes[-1]) / (D(sum(volumes[-21:-1])) / 20)
        why = as_of["TSAAA"].readings[Component.VOLUME_EXPANSION].why
        assert why == f"the last session traded {ratio.quantize(D('0.01'))}x its average"

    async def test_a_session_the_store_lacks_is_a_gap(self, store) -> None:
        _url, _engine, factory = store
        with pytest.raises(StoreGapError, match="no daily bars for 2026-12-07"):
            await TradeabilityReader(factory, CAL, WEIGHTS).read(
                list(STOCKS), through=dt.date(2026, 12, 7)
            )

    async def test_the_queries_do_not_grow_with_the_symbols(self, store) -> None:
        _url, engine, factory = store
        counted: list[int] = []

        def count(*_a: object, **_k: object) -> None:
            counted[-1] += 1

        event.listen(engine.sync_engine, "before_cursor_execute", count)
        try:
            for symbols in (["TSAAA"], [*STOCKS, UNLISTED]):
                counted.append(0)
                await TradeabilityReader(factory, CAL, WEIGHTS).read(symbols, through=THROUGH)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", count)
        assert counted[0] == counted[1], counted


class TestWarmUpBefore:
    async def test_bars_at_or_after_before_are_not_read(self, store) -> None:
        _url, _engine, factory = store
        async with factory() as session:
            instruments = InstrumentRepository(session)
            await instruments.refresh_cache()
            bars = BarRepository(session, instruments)
            everything = await bars.warm_up_batch(["TSAAA"], Timeframe.D1, 5)
            bounded = await bars.warm_up_batch(["TSAAA"], Timeframe.D1, 5, before=_open(AFTER))
        assert everything["TSAAA"][-1]["open_ts"] == _open(AFTER)
        assert bounded["TSAAA"][-1]["open_ts"] == _open(THROUGH)
        assert len(bounded["TSAAA"]) == 5

    async def test_a_naive_bound_is_refused(self, store) -> None:
        _url, _engine, factory = store
        async with factory() as session:
            bars = BarRepository(session, InstrumentRepository(session))
            with pytest.raises(ValueError, match="timezone-aware"):
                await bars.warm_up_batch(
                    ["TSAAA"], Timeframe.D1, 5, before=dt.datetime(2026, 12, 3)
                )


class TestTheShortlist:
    """E07-S04 at its seam: the reader's scores, for the survivors the hard
    filters pass, ranked and cut by ``shortlist`` with the configured size."""

    async def test_the_readers_scores_rank_in_score_order(self, store) -> None:
        _url, _engine, factory = store
        survivors = [*STOCKS, UNLISTED]
        scores = await TradeabilityReader(factory, CAL, WEIGHTS).read(survivors, through=THROUGH)
        size = load_config(CODE / "config" / "system.yaml").universe.shortlist_size
        out = shortlist(scores, survivors=survivors, size=size)
        # Independently: every scored stock with a direction, highest first.
        want = sorted(
            (s for s in scores.values() if s.score is not None and s.direction is not None),
            key=lambda s: (-(s.score or D(0)), len(s.missing), s.symbol),
        )
        assert [r.symbol for r in out.ranked] == [s.symbol for s in want]
        assert len(out.ranked) >= 3  # the rise, the fall and the split all have a direction
        assert out.excluded[UNLISTED] == NOT_IN_MASTER
        assert out.shortfall == size - len(out.ranked)
        assert [r.rank for r in out.ranked] == list(range(1, len(out.ranked) + 1))

    async def test_a_cut_of_one_takes_the_top_score(self, store) -> None:
        _url, _engine, factory = store
        scores = await TradeabilityReader(factory, CAL, WEIGHTS).read(list(STOCKS), through=THROUGH)
        out = shortlist(scores, survivors=list(STOCKS), size=1)
        best = max(
            (s for s in scores.values() if s.direction is not None),
            key=lambda s: s.score or D(0),
        )
        assert [r.symbol for r in out.shortlisted] == [best.symbol]

    async def test_scores_read_beyond_the_survivors_are_refused(self, store) -> None:
        """A stock the hard filters dropped must not reach the shortlist
        because the scorer was asked about it."""
        _url, _engine, factory = store
        scores = await TradeabilityReader(factory, CAL, WEIGHTS).read(list(STOCKS), through=THROUGH)
        with pytest.raises(ShortlistError, match="not survivors"):
            shortlist(scores, survivors=["TSAAA", "TSBBB"], size=15)


async def _seed_previous_window(factory: async_sessionmaker[Any]) -> None:
    """The index closes the session before needs for its own 20-session
    window (``_wipe`` removes them)."""
    async with db_engine.unit_of_work(factory) as session:
        await IndexCloseRepository(session).upsert(
            [
                {
                    "index_name": name,
                    "trade_date": day,
                    "open": None,
                    "high": None,
                    "low": None,
                    "close": D(close),
                }
                for name, ends in INDICES.items()
                for day, close in zip((PREV_START, PREV_END), ends, strict=True)
            ]
        )


async def _store_plan(
    factory: async_sessionmaker[Any], trade_date: dt.date, day: Shortlist
) -> None:
    """What E11-S08 will do: the plan, and each ranked candidate with its
    ``breakdown()`` in ``plan_candidate.score_breakdown`` - through the ORM."""
    async with db_engine.unit_of_work(factory) as session:
        instruments = InstrumentRepository(session)
        await instruments.refresh_cache()
        plan = DailyPlan(
            trade_date=trade_date,
            generated_at=dt.datetime.combine(trade_date, dt.time(8, 45), tzinfo=IST),
            config_hash=PLAN_TAG,
            market_thesis={},
            macro_snapshot={},
        )
        session.add(plan)
        await session.flush()
        for r in day.ranked:
            session.add(
                PlanCandidate(
                    plan_id=plan.id,
                    symbol_id=await instruments.symbol_id(r.symbol),
                    rank=r.rank,
                    tradeability_score=r.score.score,
                    score_breakdown=r.score.breakdown(),
                    direction_bias=r.score.direction,
                    status="ACTIVE",
                )
            )


async def _stored(factory: async_sessionmaker[Any], trade_date: dt.date) -> list[tuple[Any, ...]]:
    async with db_engine.read_only(factory) as session:
        result = await session.execute(
            select(Instrument.tradingsymbol, PlanCandidate.rank, PlanCandidate.score_breakdown)
            .join(Instrument, Instrument.id == PlanCandidate.symbol_id)
            .join(DailyPlan, DailyPlan.id == PlanCandidate.plan_id)
            .where(DailyPlan.trade_date == trade_date, DailyPlan.config_hash == PLAN_TAG)
            .order_by(PlanCandidate.rank)
        )
        return [tuple(row) for row in result.all()]


class TestTheExplanation:
    """E07-S05 at its seams: the record written into the real JSONB column
    and read back is the record made this morning; a day's ranks read back
    from the store explain against the next day's live ones."""

    async def test_the_stored_record_is_the_record(self, store) -> None:
        _url, _engine, factory = store
        scores = await TradeabilityReader(factory, CAL, WEIGHTS).read(list(STOCKS), through=THROUGH)
        day = shortlist(scores, survivors=list(STOCKS), size=15)
        await _store_plan(factory, AFTER, day)
        rows = await _stored(factory, AFTER)
        assert [(s, r) for s, r, _ in rows] == [(r.symbol, r.rank) for r in day.ranked]
        for symbol, _rank, stored in rows:
            written = scores[symbol].breakdown()
            # The hazard is real: JSONB hands the keys back in its own order.
            assert list(stored) != list(written)
            assert list(stored["components"]) != [c.value for c in Component]
            record = Breakdown.parse(stored)
            assert record == Breakdown.of(scores[symbol])
            assert record.to_json() == written  # string for string
            assert explain(symbol, record) == explain(symbol, Breakdown.of(scores[symbol]))
            parts = [p.points for p in record.parts.values() if p.points is not None]
            assert sum(parts, D(0)) == record.score == scores[symbol].score

    async def test_yesterdays_stored_ranks_explain_against_todays(self, store) -> None:
        _url, _engine, factory = store
        await _seed_previous_window(factory)
        reader = TradeabilityReader(factory, CAL, WEIGHTS)
        yesterday = shortlist(
            await reader.read(list(STOCKS), through=PREV), survivors=list(STOCKS), size=15
        )
        await _store_plan(factory, THROUGH, yesterday)
        before = {
            symbol: Standing(rank, Breakdown.parse(stored))
            for symbol, rank, stored in await _stored(factory, THROUGH)
        }
        today = shortlist(
            await reader.read(list(STOCKS), through=THROUGH), survivors=list(STOCKS), size=15
        )
        change = compare(before, standings(today.ranked), excluded=today.excluded)
        assert change.moves and not change.composition_changed
        for m in change.moves:
            assert m.score_change == sum((p.delta for p in m.parts), D(0)), m.symbol
            assert m.rank_change == len(m.overtaken_by) + len(m.new_above) - len(m.passed) - len(
                m.gone_above
            ), m.symbol
        # THROUGH's volume spike (seeded) moves the volume part, read from the store.
        moved = {p.component for m in change.moves for p in m.movers}
        assert Component.VOLUME_EXPANSION in moved
        lines = describe(change)
        assert len(lines) == len(change.moves) + len(change.entered) + len(change.left)
        assert all("\n" not in line for line in lines)

    async def test_an_altered_row_is_refused(self, store) -> None:
        url, _engine, factory = store
        scores = await TradeabilityReader(factory, CAL, WEIGHTS).read(list(STOCKS), through=THROUGH)
        await _store_plan(factory, AFTER, shortlist(scores, survivors=list(STOCKS), size=15))
        with psycopg.connect(_owner(url), autocommit=True) as conn:
            conn.execute(
                "UPDATE plan_candidate SET score_breakdown = "
                "jsonb_set(score_breakdown, '{score}', '\"99.99\"') "
                "WHERE plan_id = (SELECT id FROM daily_plan WHERE config_hash = %s) AND rank = 1",
                (PLAN_TAG,),
            )
        (_symbol, _rank, stored), *_ = await _stored(factory, AFTER)
        with pytest.raises(BreakdownError, match=r"not the score 99\.99"):
            Breakdown.parse(stored)
