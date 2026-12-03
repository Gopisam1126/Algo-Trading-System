"""Weekly bars, derived on read from the adjusted daily store (E03-S05).

The pre-market's multi-timeframe stage reads weekly, daily and hourly state
(``LOW_LEVEL_ARCHITECTURE.md §5.5``, E11-S04). Kite has no weekly candles
(minute to day only, read 23 Nov 2026), the tick path refuses a week (it is
not a fixed span once holidays exist - ``ingest/bars.py``), and the daily
store holds NSE's bhavcopy (E03-S01). The week is built from the days.

## The design record

**The decision.** A weekly bar is computed when it is read, from the ADJUSTED
daily bars of its ISO week (Monday to Sunday, IST), for weeks that are over and
wholly inside the stored history - and is never stored. It is stamped at
09:15 IST of the week's first CALENDAR session, so every symbol's bar for a
week carries the same stamp and series align across symbols.

**The alternatives rejected.**

* *Store ``1w`` bars in ``ohlcv``.* The store keeps RAW prices with a factor
  per bar (BR-15), and a week with an ex-date in it has no raw OHLC: MCX's 1:5
  split took effect on Friday 2 Jan 2026, and a raw week would carry a 10,989
  high beside a 2,216 close. Restating a stored week after a later corporate
  action needs its days anyway. ``BarRepository`` refuses ``1w`` on write and
  on its stored-bar reads, so the choice cannot be undone by accident.
* *The week in progress as a bar.* It changes every session. An indicator
  folds a bar once - the strategy loop refuses a bar not newer than the last -
  so Monday's partial week would be the one it kept. Only sealed weeks are
  emitted, as only sealed intraday bars are published.
* *A week stamped Monday.* A week whose Monday is a holiday (Republic Day,
  26 Jan 2026) opened on Tuesday; the stamp says when its first price formed,
  as the daily stamp does (09:15 IST).

**The failure it prevents.** A weekly trend read from a series that mixes
price bases (the split week), that includes the half week before the store's
history begins (1 Jan 2026 was a Thursday), or that quietly lacks a session the
store never loaded - each produces a plausible weekly bar that is wrong.

**What would make this wrong.** A weekend session the calendar trades: none is
(the Budget and Muhurat Sundays are stood down and the store holds neither); one
would belong to the ISO week ending that Sunday. A consumer that needs the
forming week (it should read the days). Monthly bars: no ``Timeframe`` exists
for them and no stage reads one.

**What it does not check.** That the daily store is complete for each symbol:
a stock absent from a session did not trade (the bhavcopy lists only what
traded), and a session lost for some symbols is E03-S04's MISSING finding. A
session with NO bars at all is checked here, because that is the store, not a
stock, and every week across it would be wrong.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final, Protocol

from algotrader.common.calendar import IST, MARKET_OPEN
from algotrader.common.enums import Timeframe

__all__ = [
    "StoreGapError",
    "Week",
    "WeekCalendar",
    "sealed_weeks",
    "weekly_bar",
    "weekly_bars",
]

_DAYS_IN_WEEK: Final = 7
#: A derived VWAP is quantised as the store quantises an adjusted price
#: (``repositories._adjust``): ``Price`` allows four decimal places, and a
#: weighted mean has as many as the division gives it.
_PRICE_QUANTUM: Final = Decimal("0.0001")


class WeekCalendar(Protocol):
    """What a week plan needs of ``MarketCalendar``."""

    def covers(self, d: dt.date) -> bool: ...

    def is_trading_day(self, d: dt.date) -> bool: ...

    def trading_days_between(self, start: dt.date, end: dt.date) -> list[dt.date]: ...


class StoreGapError(ValueError):
    """The store holds no daily bars for a session the calendar trades, inside
    a week asked for. Every symbol's bar for that week would be wrong."""


def monday_of(day: dt.date) -> dt.date:
    return day - dt.timedelta(days=day.weekday())


def ist_date(moment: dt.datetime) -> dt.date:
    if moment.tzinfo is None:
        raise ValueError("a bar's open_ts must be timezone-aware")
    return moment.astimezone(IST).date()


@dataclass(frozen=True)
class Week:
    """One ISO week and the sessions the calendar trades in it (never none)."""

    monday: dt.date
    sessions: tuple[dt.date, ...]

    def __post_init__(self) -> None:
        if self.monday.weekday() != 0:
            raise ValueError(f"{self.monday} is not a Monday")
        if not self.sessions:
            raise ValueError(f"the week of {self.monday} has no session")
        if list(self.sessions) != sorted(set(self.sessions)) or not all(
            self.monday <= d <= self.sunday for d in self.sessions
        ):
            raise ValueError(f"the week of {self.monday} lists sessions outside it or out of order")

    @property
    def sunday(self) -> dt.date:
        return self.monday + dt.timedelta(days=_DAYS_IN_WEEK - 1)

    @property
    def open_ts(self) -> dt.datetime:
        """09:15 IST of the week's first session, in UTC."""
        return dt.datetime.combine(self.sessions[0], MARKET_OPEN, tzinfo=IST).astimezone(dt.UTC)

    @property
    def end_ts(self) -> dt.datetime:
        """The midnight (IST) after the week's last session, in UTC - an
        exclusive bound for reading the week's daily bars."""
        after = self.sessions[-1] + dt.timedelta(days=1)
        return dt.datetime.combine(after, dt.time(0, 0), tzinfo=IST).astimezone(dt.UTC)


def sealed_weeks(
    calendar: WeekCalendar, *, through: dt.date, store_first: dt.date, count: int
) -> list[Week]:
    """The last ``count`` weeks that are over by ``through`` and wholly inside
    the stored history, oldest first.

    Over: the week's last session is on or before ``through``. The week that
    contains ``through`` and has a session after it is in progress, and so is
    one whose end lies in a year the calendar does not cover (its last session
    cannot be known). Wholly inside: no session of the week falls before
    ``store_first``, the first session the store holds; the walk back stops at
    the first week that has one, and at a week the calendar cannot answer for.

    ``through`` itself must be in a year the calendar covers - asking about one
    it does not is refused, as every calendar question is.
    """
    if count < 1:
        raise ValueError(f"count must be at least 1, not {count}")
    calendar.is_trading_day(through)  # HolidayDataError for an uncovered year
    found: list[Week] = []
    monday = monday_of(through)
    while len(found) < count:
        days = [monday + dt.timedelta(days=i) for i in range(_DAYS_IN_WEEK)]
        if days[-1] < store_first:
            break
        if not all(calendar.covers(d) for d in days):
            if days[-1] > through:
                monday -= dt.timedelta(days=_DAYS_IN_WEEK)  # its end cannot be known yet
                continue
            break  # an earlier year the calendar does not cover: the edge of what is known
        sessions = tuple(calendar.trading_days_between(days[0], days[-1]))
        if sessions and sessions[0] < store_first:
            break  # the store begins inside this week: half a week is not a week
        if sessions and sessions[-1] <= through:
            found.append(Week(monday, sessions))
        monday -= dt.timedelta(days=_DAYS_IN_WEEK)
    found.reverse()
    return found


def _check_series(daily: Sequence[Mapping[str, Any]]) -> None:
    symbols = {str(b["symbol"]) for b in daily}
    if len(symbols) > 1:
        raise ValueError(f"one symbol's daily bars at a time, not {len(symbols)}")
    if any(str(b["timeframe"]) != Timeframe.D1.value for b in daily):
        raise ValueError("a weekly bar is built from 1d bars only")
    days = [ist_date(b["open_ts"]) for b in daily]
    if days != sorted(set(days)):
        raise ValueError("daily bars must be in time order, one per session")


def weekly_bar(week: Week, daily: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """One symbol's bar for ``week`` from its ADJUSTED daily bars in it, or
    ``None`` when it traded in none of the week's sessions.

    Open is the first day's open and close the last day's close; high and low
    the week's extremes; volume and trade count the sums (an unknown trade
    count makes the week's unknown); VWAP the volume-weighted mean of the days'
    VWAPs (unknown if any day's is, or nothing traded). Synthetic only if every
    day was. A daily bar on a day the calendar does not trade is refused: the
    week's sessions are the calendar's.
    """
    _check_series(daily)
    days = [b for b in daily if week.monday <= ist_date(b["open_ts"]) <= week.sunday]
    return _aggregate(week, days) if days else None


def _aggregate(week: Week, days: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """``days``: one symbol's daily bars inside ``week``, in order, not empty."""
    sessions = set(week.sessions)
    off = [ist_date(b["open_ts"]) for b in days if ist_date(b["open_ts"]) not in sessions]
    if off:
        raise ValueError(
            f"a daily bar on {off[0]}, which the calendar does not trade, inside the week "
            f"of {week.monday}"
        )
    volume = sum(int(b["volume"]) for b in days)
    counts = [b["trade_count"] for b in days]
    vwaps = [b["vwap"] for b in days]
    vwap: Decimal | None = None
    if volume > 0 and all(v is not None for v in vwaps):
        weighted = sum(
            (Decimal(v) * int(b["volume"]) for v, b in zip(vwaps, days, strict=True)), Decimal(0)
        )
        vwap = (weighted / volume).quantize(_PRICE_QUANTUM, rounding=ROUND_HALF_UP)
    return {
        "symbol": days[0]["symbol"],
        "timeframe": Timeframe.W1.value,
        "open_ts": week.open_ts,
        "open": days[0]["open"],
        "high": max(b["high"] for b in days),
        "low": min(b["low"] for b in days),
        "close": days[-1]["close"],
        "volume": volume,
        "trade_count": None if any(c is None for c in counts) else sum(int(c) for c in counts),
        "vwap": vwap,
        "synthetic": all(bool(b["synthetic"]) for b in days),
    }


def weekly_bars(daily: Sequence[Mapping[str, Any]], weeks: Iterable[Week]) -> list[dict[str, Any]]:
    """One symbol's weekly bars for ``weeks``, oldest first. A week it did not
    trade in has no bar; daily bars outside every week are not read."""
    _check_series(daily)
    by_monday: dict[dt.date, list[Mapping[str, Any]]] = {}
    for bar in daily:
        by_monday.setdefault(monday_of(ist_date(bar["open_ts"])), []).append(bar)
    return [_aggregate(week, by_monday[week.monday]) for week in weeks if week.monday in by_monday]
