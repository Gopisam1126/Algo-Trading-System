"""Relative strength: a stock against its sector's NSE index, the sector against
the Nifty 50, and a 0-1 score (E06-S07).

The Tradeability score's relative-strength component (20%, E07-S03):
"Stock vs. its sector index, and sector vs. Nifty. Rewards leaders in leading
sectors" (INDIA_FEATURES_AND_CONFIG.md 5.3).

## The design record

**The decision.** Over ``WINDOW`` sessions (20, about a month - the morning
plan picks intraday candidates from multi-day leadership, not one day's move):

* stock vs sector = (the stock's adjusted close ratio over the window) /
  (its sector index's close ratio) - 1;
* sector vs benchmark = (the sector index's ratio) / (the Nifty 50's) - 1.

Each becomes a 0-1 score by its RANK among what was scored that day - the
stock's percentile among the stocks, the sector's among the sectors (ties
share a rank) - and the score is their mean: a leader in a leading sector is
near 1, a laggard in a lagging one near 0 (a short-side reading is the
scorer's: 1 - score).

**The alternatives rejected.** *z-scores* - an unrecorded split (-80%, of
which E03-S04 found ~100 in 2026's store) would dominate every z-score of its
day; a rank moves one place. *Raw returns* - not relative to anything.
*Sector strength from our own constituents* - see ``premarket/index_closes.py``.

**The failure it prevents.** A plausible middle score for what is unknown: a
stock with no sector, a sector with no NSE index (Textiles, Forest Materials,
Utilities, Diversified), an index whose history does not reach the window's
start (six were launched in November 2026), a stock that did not trade on an
end of the window. Each is ``None`` with its reason - never 0.5, never 0 -
and the scorer decides what a missing component means. A gap in the STORE is
not one of these: a window end with no bars or no index file at all raises
(``RelativeStrengthReader``), because read per symbol it would look like a
market in which nothing traded.

**What would make this wrong.** The sector-to-index map (judgment, in
``common/sectors.py``), NSE renaming an index (the map then names one the
file lacks and every stock in that sector reads unknown, with its reason),
and the store's unrecorded corporate actions until E04-S06 records them - a
split inside the window moves the stock's ratio by its factor.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final, Protocol

from algotrader.common.sectors import BENCHMARK_INDEX, SECTOR_INDEX
from algotrader.common.text import one_safe_line

__all__ = [
    "NOT_IN_MASTER",
    "WINDOW",
    "RelativeStrengthReader",
    "Strength",
    "StrengthCalendar",
    "percentiles",
    "relative_strength",
    "window_bounds",
]

#: Sessions in the window.
WINDOW: Final = 20
_SCORE_PLACES: Final = Decimal("0.0001")
_RATIO_PLACES: Final = Decimal("0.000001")


@dataclass(frozen=True)
class Strength:
    symbol: str
    sector: str | None
    index: str | None
    #: The stock's window ratio over its sector index's, less one.
    stock_vs_sector: Decimal | None
    #: Its sector index's window ratio over the Nifty 50's, less one.
    sector_vs_benchmark: Decimal | None
    stock_score: Decimal | None
    sector_score: Decimal | None
    #: The mean of the two scores, 0 to 1; None when either is unknown.
    score: Decimal | None
    #: Why something is unknown; empty when nothing is.
    reason: str = ""


class StrengthCalendar(Protocol):
    def is_trading_day(self, d: dt.date) -> bool: ...

    def previous_trading_day(self, d: dt.date) -> dt.date: ...


def window_bounds(
    calendar: StrengthCalendar, through: dt.date, window: int = WINDOW
) -> tuple[dt.date, dt.date]:
    """(start, end): ``end`` is ``through`` if it is a session, else the one
    before; ``start`` is ``window`` sessions before ``end``."""
    if window < 1:
        raise ValueError(f"window must be at least 1, not {window}")
    end = through if calendar.is_trading_day(through) else calendar.previous_trading_day(through)
    start = end
    for _ in range(window):
        start = calendar.previous_trading_day(start)
    return start, end


def percentiles(values: Mapping[str, Decimal]) -> dict[str, Decimal]:
    """Each key's rank among the values, 0 (lowest) to 1 (highest); ties share
    the mean of their positions. Fewer than two values rank nothing."""
    if len(values) < 2:
        return {}
    ordered = sorted(values.values())
    n = len(ordered)
    out: dict[str, Decimal] = {}
    for key, value in values.items():
        below = sum(1 for v in ordered if v < value)
        equal = sum(1 for v in ordered if v == value)
        position = Decimal(below) + Decimal(equal - 1) / 2
        out[key] = (position / (n - 1)).quantize(_SCORE_PLACES, rounding=ROUND_HALF_UP)
    return out


def _ratio(series: Mapping[dt.date, Decimal], start: dt.date, end: dt.date) -> Decimal | None:
    first, last = series.get(start), series.get(end)
    if first is None or last is None or first <= 0:
        return None
    return last / first


def relative_strength(
    *,
    sectors: Mapping[str, str | None],
    stock_closes: Mapping[str, Mapping[dt.date, Decimal]],
    index_closes: Mapping[str, Mapping[dt.date, Decimal]],
    start: dt.date,
    end: dt.date,
    sector_index: Mapping[str, str | None] = SECTOR_INDEX,
    benchmark: str = BENCHMARK_INDEX,
) -> dict[str, Strength]:
    """Every symbol in ``sectors`` (symbol -> NSE sector, or None), scored.

    ``stock_closes`` are ADJUSTED daily closes by session; ``index_closes``
    NSE's index closes by session. Pure: no I/O, no clock.
    """
    if start >= end:
        raise ValueError(f"the window's start {start} is not before its end {end}")
    bench = _ratio(index_closes.get(benchmark, {}), start, end)
    sector_rs: dict[str, Decimal] = {}
    sector_why: dict[str, str] = {}
    for name in sorted({s for s in sectors.values() if s is not None}):
        own_index = sector_index.get(name)
        if own_index is None:
            sector_why[name] = f"NSE publishes no index for {name}"
            continue
        ratio = _ratio(index_closes.get(own_index, {}), start, end)
        if ratio is None:
            sector_why[name] = f"{own_index} has no close on {start} or {end}"
            continue
        if bench is None:
            sector_why[name] = f"{benchmark} has no close on {start} or {end}"
            continue
        sector_rs[name] = (ratio / bench - 1).quantize(_RATIO_PLACES, rounding=ROUND_HALF_UP)
    sector_scores = percentiles(sector_rs)

    stock_rs: dict[str, Decimal] = {}
    stock_why: dict[str, str] = {}
    for symbol, sector in sectors.items():
        if sector is None:
            stock_why[symbol] = "no sector"
            continue
        its_index = sector_index.get(sector)
        if its_index is None:
            stock_why[symbol] = sector_why.get(sector, f"no index for {sector}")
            continue
        index_ratio = _ratio(index_closes.get(its_index, {}), start, end)
        if index_ratio is None:
            stock_why[symbol] = f"{its_index} has no close on {start} or {end}"
            continue
        own = _ratio(stock_closes.get(symbol, {}), start, end)
        if own is None:
            stock_why[symbol] = f"{symbol} did not trade on {start} or {end}"
            continue
        stock_rs[symbol] = (own / index_ratio - 1).quantize(_RATIO_PLACES, rounding=ROUND_HALF_UP)
    stock_scores = percentiles(stock_rs)

    out: dict[str, Strength] = {}
    for symbol, sector in sectors.items():
        stock_score = stock_scores.get(symbol)
        sector_score = sector_scores.get(sector) if sector is not None else None
        reasons = [r for r in (stock_why.get(symbol), _sector_reason(sector, sector_why)) if r]
        if not reasons and (stock_score is None or sector_score is None):
            reasons.append("fewer than two stocks or sectors to rank against")
        score = (
            ((stock_score + sector_score) / 2).quantize(_SCORE_PLACES, rounding=ROUND_HALF_UP)
            if stock_score is not None and sector_score is not None
            else None
        )
        out[symbol] = Strength(
            symbol=symbol,
            sector=sector,
            index=sector_index.get(sector) if sector is not None else None,
            stock_vs_sector=stock_rs.get(symbol),
            sector_vs_benchmark=sector_rs.get(sector) if sector is not None else None,
            stock_score=stock_score,
            sector_score=sector_score,
            score=score,
            # A symbol or sector is interpolated, and the reason will reach a log
            # and the decision log (E07-S03): one line, bounded (QA-SEC-38).
            reason=one_safe_line("; ".join(dict.fromkeys(reasons))),
        )
    return out


def _sector_reason(sector: str | None, why: Mapping[str, str]) -> str:
    return why.get(sector, "") if sector is not None else ""


def _dates(days: Sequence[dt.date]) -> str:
    return " and ".join(d.isoformat() for d in days)


#: Why a symbol the instrument master does not list has no strength.
NOT_IN_MASTER: Final = "not in the instrument master"


class RelativeStrengthReader:
    """The store's view: sectors from the instrument master, adjusted closes
    from the daily bars, NSE's index closes - a fixed number of queries for any
    number of symbols.

    A session at either end of the window that the store holds NOTHING for -
    no daily bar of any stock, or no index file - raises
    :class:`~algotrader.common.weekly.StoreGapError` (as the weekly bars do):
    read per symbol, it would say every stock "did not trade" and every index
    "has no close", a store's gap passed off as the market's. ``through`` is
    the last session whose files are in: the morning run's previous session.
    """

    def __init__(self, factory: Any, calendar: StrengthCalendar, window: int = WINDOW) -> None:
        self._factory = factory
        self._calendar = calendar
        self._window = window

    async def read(self, symbols: Iterable[str], *, through: dt.date) -> dict[str, Strength]:
        from algotrader.common.db.engine import read_only
        from algotrader.common.db.index_closes import IndexCloseRepository
        from algotrader.common.db.repositories import BarRepository, InstrumentRepository
        from algotrader.common.weekly import StoreGapError

        names: Sequence[str] = sorted(set(symbols))
        start, end = window_bounds(self._calendar, through, self._window)
        async with read_only(self._factory) as session:
            instruments = InstrumentRepository(session)
            await instruments.refresh_cache()
            sectors = await instruments.sectors_of(names)
            known = [s for s in names if s in sectors]
            bars = BarRepository(session, instruments)
            index_store = IndexCloseRepository(session)
            no_bars = sorted({start, end} - await bars.daily_sessions_held([start, end]))
            if no_bars:
                raise StoreGapError(
                    f"the store holds no daily bars for {_dates(no_bars)}, at the ends of the "
                    f"relative-strength window {start}..{end}; sync the bhavcopy first"
                )
            no_file = sorted({start, end} - await index_store.sessions_held(start, end))
            if no_file:
                raise StoreGapError(
                    f"the store holds no index values for {_dates(no_file)}, at the ends of the "
                    f"relative-strength window {start}..{end}; sync the index files first"
                )
            closes = await bars.daily_closes(known, [start, end])
            wanted = {i for i in SECTOR_INDEX.values() if i is not None} | {BENCHMARK_INDEX}
            indices = await index_store.closes(wanted, start, end)
        out = relative_strength(
            sectors={s: sectors[s] for s in known},
            stock_closes=closes,
            index_closes={k: dict(v) for k, v in indices.items()},
            start=start,
            end=end,
        )
        for symbol in names:
            if symbol not in out:
                out[symbol] = Strength(
                    symbol=symbol,
                    sector=None,
                    index=None,
                    stock_vs_sector=None,
                    sector_vs_benchmark=None,
                    stock_score=None,
                    sector_score=None,
                    score=None,
                    reason=NOT_IN_MASTER,
                )
        return out
