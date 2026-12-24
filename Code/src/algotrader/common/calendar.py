"""NSE session calendar, market-hours logic, and square-off deadlines.

This module encodes constraint C5 from LOW_LEVEL_ARCHITECTURE.md §1.1:

    Every intraday position must be closed on our own schedule, before the
    broker's per-stock auto square-off.

The subtlety that makes this non-trivial: since NSE's Closing Auction Session
went live on 2026-08-03, **the square-off deadline is per-stock, not global**.
This system squares off CAS stocks at 15:10, everything else at 15:20 and F&O
at 15:25 - each earlier than Zerodha's published MIS times (15:12 / 15:25 /
15:26, read 20 Nov 2026; see ``SQUAREOFF_*``).  A system with one global exit
time will have positions force-closed by the broker at whatever price happens
to be there — a silent, recurring source of slippage.

Holidays are not in this module: they are loaded from
``config/nse_holidays.yaml`` (:func:`load_holidays_with_status`), which records
whether it was checked against NSE's circular and which years it covers.  The
2026 list was verified on 24 Aug 2026 (blocker B3) and 2027's on 24 Dec 2026
(E04-S07).  ``doctor`` warns while a file is unverified, and warns and then
fails as its last covered year runs out (E04-S14), so the file must be renewed
each December, when NSE publishes the next year's list.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UTC = ZoneInfo("UTC")

# ---------------------------------------------------------------------------
# Session timings (IST) — see INDIA_FEATURES_AND_CONFIG.md §2.1
# ---------------------------------------------------------------------------

BLOCK_DEAL_MORNING_START = time(8, 45)
BLOCK_DEAL_MORNING_END = time(9, 0)

PRE_OPEN_START = time(9, 0)
PRE_OPEN_ORDER_END = time(9, 8)  # order collection closes
PRE_OPEN_MATCH_END = time(9, 12)  # matching completes
PRE_OPEN_END = time(9, 15)

MARKET_OPEN = time(9, 15)
MARKET_CLOSE = time(15, 30)


@dataclass(frozen=True, slots=True)
class CasSession:
    """NSE's closing-auction schedule for CAS-scope stocks, from ``effective``
    until the next entry of :data:`CAS_SCHEDULE` takes over."""

    effective: date
    continuous_end: time  # a CAS stock's continuous trading ends here
    auction_end: time


#: The closing-auction schedule, oldest first. **Dated, not a constant**
#: (E04-S08): NSE changed it on 7 Dec 2026, and a replay of an earlier day must
#: use that day's rules - a bar built from 4 Dec's 15:16 auction print is as
#: wrong as one that drops 7 Dec's 15:16 trade.
#:
#: - Before 3 Aug 2026 there was no CAS: every stock traded to 15:30.
#: - From 3 Aug 2026 CAS-scope stocks stopped continuous trading at 15:15, and
#:   the auction ran to 15:35.
#: - From 7 Dec 2026 (NSE's two circulars of 6 Nov 2026; BSE notice
#:   20261117-35) they trade continuously to 15:30, and the auction runs
#:   15:30-15:40; its reference price is the 15:15-15:30 VWAP. Read 21 Nov 2026
#:   from broker and press summaries - the circular PDFs were not readable from
#:   this host, so re-read them on the rendered page.
#:
#: Checked at import (below): an entry out of date order, or one whose session
#: could not be real, does not load. The square-off deadlines do not depend on
#: it - 15:10 precedes every continuous end here.
CAS_SCHEDULE: tuple[CasSession, ...] = (
    CasSession(effective=date(2026, 8, 3), continuous_end=time(15, 15), auction_end=time(15, 35)),
    CasSession(effective=date(2026, 12, 7), continuous_end=time(15, 30), auction_end=time(15, 40)),
)


def cas_session_on(day: date) -> CasSession | None:
    """The CAS schedule in force on the IST date ``day``; ``None`` before CAS."""
    current: CasSession | None = None
    for entry in CAS_SCHEDULE:
        if entry.effective <= day:
            current = entry
    return current


#: The square-off times every deadline is computed back from - per stock class,
#: and at or before the BROKER's auto square-off, which is the property that
#: matters: we exit before we are force-closed. They were Zerodha's own times
#: when written. Zerodha has since moved its MIS square-off LATER (support FAQ
#: "intraday auto square-off timings", read 20 Nov 2026: CAS stocks 3:12 PM,
#: non-CAS 3:25 PM, F&O contracts 3:26 PM - Z-Connect 26 Dec 2025 and
#: 10 Aug 2026), so each now precedes it by 2, 5 and 1 minutes and they are
#: kept: later times are a choice to trade longer, not a correction (audit
#: ENG-020). ``tests/unit/test_calendar.py`` holds them below Zerodha's published
#: times as independent literals. Zerodha says it may change them at short
#: notice; NSE moves CAS stocks' continuous session to 15:30 on 7 Dec 2026.
SQUAREOFF_CAS_STOCKS = time(15, 10)
SQUAREOFF_NON_CAS = time(15, 20)
SQUAREOFF_FNO = time(15, 25)


def _check_cas_schedule(schedule: tuple[CasSession, ...]) -> None:
    """Refuse a schedule that cannot be NSE's - at import, not at 15:15."""
    days = [entry.effective for entry in schedule]
    if days != sorted(set(days)):
        raise ValueError(f"CAS_SCHEDULE must be in strictly increasing date order: {days}")
    for entry in schedule:
        if not SQUAREOFF_CAS_STOCKS < entry.continuous_end <= MARKET_CLOSE:
            raise ValueError(
                f"CAS schedule from {entry.effective}: continuous trading must end after the "
                f"CAS square-off ({SQUAREOFF_CAS_STOCKS}) and by {MARKET_CLOSE}, "
                f"not at {entry.continuous_end}"
            )
        if not entry.auction_end > entry.continuous_end:
            raise ValueError(
                f"CAS schedule from {entry.effective}: the auction ends before it starts"
            )


_check_cas_schedule(CAS_SCHEDULE)

#: Weekly market holidays (Sat/Sun).  0 = Monday.
WEEKEND = {5, 6}

#: How far ``next_trading_day`` / ``previous_trading_day`` will search before
#: concluding the holiday data is wrong.
#:
#: NSE's longest genuine closure is a weekend abutting two or three holidays —
#: about five days. Ten leaves room for an unusual cluster while still catching
#: a malformed list, which is the real hazard: an unbounded search does not
#: hang, it silently returns a date months away and every caller believes it.
MAX_CONSECUTIVE_NON_TRADING_DAYS = 10


class HolidayDataError(ValueError):
    """The holiday list is internally implausible, not merely incomplete.

    Distinct from "unverified" (see :class:`HolidayCalendarStatus`): that means
    nobody has checked it against the circular yet, which ``doctor`` warns about.
    This means the data cannot be right.
    """


# ---------------------------------------------------------------------------
# Holidays
# ---------------------------------------------------------------------------

#: ⚠️  PLACEHOLDER — verify against the official NSE holiday circular before
#: live trading.  Getting this wrong means the system tries to trade on a
#: closed exchange (harmless but noisy) or stands down on an open one
#: (costly).  Load the real list via ``load_holidays()``.
_FALLBACK_HOLIDAYS_2026: frozenset[date] = frozenset()


class MarketCalendar:
    """Session-aware calendar for NSE/BSE.

    All public methods take and return timezone-aware datetimes.  Internally
    everything converts to IST for market-hours logic, because exchange
    sessions are defined in local time, then back to UTC for storage.
    """

    def __init__(
        self,
        holidays: frozenset[date] | None = None,
        *,
        covers_years: frozenset[int] | None = None,
        allow_uncovered: bool = False,
    ) -> None:
        self._holidays = holidays if holidays is not None else _FALLBACK_HOLIDAYS_2026
        #: Years the holiday list actually describes.
        self._covers_years = covers_years or frozenset()
        #: A hand-built calendar that answers for EVERY year. Tests only.
        #:
        #: CHANGED 16 Nov 2026 (audit ENG-024): an empty ``covers_years`` used
        #: to mean "covers everything", so a calendar built without it - as
        #: doctor.py built its own - answered for 2027 with no 2027 holidays.
        #: Undeclared coverage now covers nothing, and every trading-day
        #: question raises HolidayDataError; a test that wants the old
        #: behaviour says so by name. Production builds through
        #: :meth:`from_file`.
        self._allow_uncovered = allow_uncovered

    @classmethod
    def from_file(cls, path: str | None = None) -> MarketCalendar:
        """THE way to build the production calendar: the file, with its years.

        Refuses a missing file and a file that names no year, rather than
        degrading to an empty, unverified list that treats every holiday as a
        trading day.
        """
        path = path or DEFAULT_HOLIDAY_FILE
        status = load_holidays_with_status(path)
        if status.path is None or status.source.startswith("file not found"):
            raise HolidayDataError(f"holiday file {path!r} was not found; refusing to guess")
        if not status.covers_years:
            raise HolidayDataError(f"holiday file {path!r} declares and implies no year")
        return cls(status.dates, covers_years=status.covers_years)

    # -- Trading days -------------------------------------------------------

    def covers(self, d: date) -> bool:
        return self._allow_uncovered or d.year in self._covers_years

    def is_trading_day(self, d: date) -> bool:
        """Whether the market is open on ``d``.

        Raises when asked about a year the loaded holiday list does not cover.
        The holiday list is published one year at a time, so a 2026 file knows
        nothing about 2027 — and answering "no holidays in 2027" is a calendar
        that looks entirely healthy right up to the moment it schedules a
        pre-market run on Republic Day.
        """
        if not self.covers(d):
            raise HolidayDataError(
                f"the loaded holiday list covers "
                f"{sorted(self._covers_years)} and was asked about {d}. "
                f"Publish the NSE circular for {d.year} into "
                f"{DEFAULT_HOLIDAY_FILE} before trading that year."
            )
        return d.weekday() not in WEEKEND and d not in self._holidays

    def next_trading_day(self, d: date) -> date:
        """The next trading day after ``d``.

        Bounded: see :data:`MAX_CONSECUTIVE_NON_TRADING_DAYS`.
        """
        return self._walk(d, step=1)

    def previous_trading_day(self, d: date) -> date:
        """The most recent trading day before ``d``.

        Bounded: see :data:`MAX_CONSECUTIVE_NON_TRADING_DAYS`.
        """
        return self._walk(d, step=-1)

    def _walk(self, d: date, *, step: int) -> date:
        """Search for the nearest trading day, refusing to search absurdly far.

        The bound is the point. An unbounded search does not hang on bad holiday
        data — it silently returns a *wrong answer*, which is worse. With a
        malformed list covering six months, ``previous_trading_day`` was observed
        walking back 166 days and reporting 2025-12-31 as the day before
        2026-06-15. Nothing raises; a caller fetching "yesterday's close" simply
        gets a price from another season and computes indicators on it.

        That input is not hypothetical: ``config/nse_holidays.yaml`` is
        hand-transcribed from the NSE circular and is currently flagged
        incomplete (blocker B3), so a paste or format error is a live risk.

        NSE's longest real closure is a weekend abutting two or three holidays.
        Anything past the bound means the data is wrong, and saying so beats
        answering confidently.
        """
        cursor = d
        for _ in range(MAX_CONSECUTIVE_NON_TRADING_DAYS):
            cursor += timedelta(days=step)
            if self.is_trading_day(cursor):
                return cursor
        direction = "after" if step > 0 else "before"
        raise HolidayDataError(
            f"no trading day found within {MAX_CONSECUTIVE_NON_TRADING_DAYS} days "
            f"{direction} {d.isoformat()}. NSE never closes for that long, so the "
            f"holiday list is almost certainly wrong — check "
            f"{DEFAULT_HOLIDAY_FILE} for a date-format or paste error."
        )

    def trading_days_between(self, start: date, end: date) -> list[date]:
        """Trading days in ``[start, end]``, inclusive.

        An inverted range raises rather than returning ``[]``. A backfill handed
        reversed dates would otherwise report success having fetched nothing,
        and a silent gap in market data is permanent — it cannot be re-derived.
        """
        if start > end:
            raise ValueError(
                f"start {start.isoformat()} is after end {end.isoformat()}; "
                f"an inverted range would silently select no days"
            )
        out: list[date] = []
        cur = start
        while cur <= end:
            if self.is_trading_day(cur):
                out.append(cur)
            cur += timedelta(days=1)
        return out

    # -- Session state ------------------------------------------------------

    def _ist(self, moment: datetime) -> datetime:
        if moment.tzinfo is None:
            raise ValueError("moment must be timezone-aware")
        return moment.astimezone(IST)

    def is_pre_open(self, moment: datetime) -> bool:
        ist = self._ist(moment)
        return self.is_trading_day(ist.date()) and PRE_OPEN_START <= ist.time() < PRE_OPEN_END

    def is_market_open(self, moment: datetime) -> bool:
        """True during continuous trading (09:15–15:30).

        Note this is the general session.  CAS-scope stocks stopped continuous
        trading at 15:15 from 3 Aug to 4 Dec 2026 — use :meth:`is_continuous_for`
        for a per-stock answer on a given day (:data:`CAS_SCHEDULE`).
        """
        ist = self._ist(moment)
        return self.is_trading_day(ist.date()) and MARKET_OPEN <= ist.time() < MARKET_CLOSE

    def is_continuous_for(self, moment: datetime, *, is_cas_stock: bool) -> bool:
        """Per-stock continuous-trading check, under the rules of ``moment``'s
        own IST day (:func:`cas_session_on`) - so a replay of an earlier session
        is judged as that session was traded."""
        ist = self._ist(moment)
        if not self.is_trading_day(ist.date()):
            return False
        cas = cas_session_on(ist.date()) if is_cas_stock else None
        end = cas.continuous_end if cas is not None else MARKET_CLOSE
        return MARKET_OPEN <= ist.time() < end

    # -- Square-off deadlines (constraint C5) -------------------------------

    def broker_squareoff_time(self, *, is_cas_stock: bool, is_fno: bool = False) -> time:
        """The time the BROKER will force-close an intraday position.

        A CAS-scope instrument gets the CAS time whatever else it is - the
        earliest that could apply. Until 20 Nov 2026 ``is_fno`` was checked
        first, so a CAS stock flagged F&O got 15:25: thirteen minutes after
        Zerodha force-closes CAS stocks (15:12) and a deadline the broker would
        always beat. Nothing sets ``is_fno`` yet - the system trades cash
        equity - so it was latent; found by testing the deadline against
        Zerodha's published times instead of these constants (audit ENG-020).
        """
        if is_cas_stock:
            return SQUAREOFF_CAS_STOCKS
        return SQUAREOFF_FNO if is_fno else SQUAREOFF_NON_CAS

    def squareoff_deadline(
        self,
        trade_date: date,
        *,
        is_cas_stock: bool,
        is_fno: bool = False,
        buffer_minutes: int = 5,
    ) -> datetime:
        """OUR deadline — the broker's, minus a safety buffer.

        Exiting on our own terms a few minutes early costs a little edge;
        being force-closed at market by the broker costs slippage on every
        position, every day, silently.  The buffer is cheap insurance.

        Returns a timezone-aware UTC datetime.
        """
        broker_time = self.broker_squareoff_time(is_cas_stock=is_cas_stock, is_fno=is_fno)
        deadline_ist = datetime.combine(trade_date, broker_time, tzinfo=IST)
        return (deadline_ist - timedelta(minutes=buffer_minutes)).astimezone(UTC)

    def deadline_for(
        self,
        trade_date: date,
        *,
        is_cas_stock: bool | None,
        buffer_minutes: int = 5,
    ) -> datetime:
        """Our deadline when the CAS classification may be unknown.

        Unknown is treated as CAS - the EARLIEST broker deadline - so a missing
        classification moves the exit earlier, never later. The execution
        service (the deadline it puts on a position) and the signal loop (the
        bars it counts until square-off) both read the deadline through this,
        so the two cannot name different instants for one symbol (E13-S01).
        """
        return self.squareoff_deadline(
            trade_date,
            is_cas_stock=True if is_cas_stock is None else is_cas_stock,
            buffer_minutes=buffer_minutes,
        )

    def minutes_to_squareoff(
        self,
        moment: datetime,
        *,
        is_cas_stock: bool,
        is_fno: bool = False,
        buffer_minutes: int = 5,
    ) -> float:
        ist = self._ist(moment)
        deadline = self.squareoff_deadline(
            ist.date(),
            is_cas_stock=is_cas_stock,
            is_fno=is_fno,
            buffer_minutes=buffer_minutes,
        )
        return (deadline - moment).total_seconds() / 60.0

    # -- Bar alignment ------------------------------------------------------

    def bar_open_time(self, moment: datetime, interval_seconds: int) -> datetime:
        """Align a moment to its bar's open time.

        Bars align to the SESSION START (09:15 IST), not to wall-clock hours.
        So a 15-minute bar runs 09:15–09:30, never 09:00–09:15.  Getting this
        wrong shifts every indicator by an offset that is hard to spot and
        makes backtests disagree with live.

        CHANGED 16 Nov 2026 (audit TRD-013): a moment outside 09:15-15:30 IST
        RAISES. It used to be clamped to 09:15, which put a pre-open print into
        the first 5m bar - the bar the opening range is built from - and a
        post-close print into a 15:45 bar. No such instant belongs to any bar.
        """
        ist = self._ist(moment)
        session_start = datetime.combine(ist.date(), MARKET_OPEN, tzinfo=IST)
        session_end = datetime.combine(ist.date(), MARKET_CLOSE, tzinfo=IST)
        if not session_start <= ist < session_end:
            raise ValueError(
                f"{ist.isoformat()} is outside the continuous session "
                f"({MARKET_OPEN.isoformat()}-{MARKET_CLOSE.isoformat()} IST) and belongs to no bar"
            )
        elapsed = int((ist - session_start).total_seconds())
        aligned = session_start + timedelta(
            seconds=(elapsed // interval_seconds) * interval_seconds
        )
        return aligned.astimezone(UTC)

    def session_bounds(self, d: date) -> tuple[datetime, datetime]:
        """(open, close) for a trading day, in UTC."""
        return (
            datetime.combine(d, MARKET_OPEN, tzinfo=IST).astimezone(UTC),
            datetime.combine(d, MARKET_CLOSE, tzinfo=IST).astimezone(UTC),
        )


def bar_close_time(open_ts: datetime, interval_seconds: int) -> datetime:
    """When a bar that opened at ``open_ts`` closes: open + interval, capped at the
    session close.

    THE definition (audit ENG-022, 16 Nov 2026). There were two: one said the
    day's last hourly bar (opening 15:15) closes at 15:30 with the market, the
    other at 16:15 - and the execution reader then refused that bar's ATR as
    "from the future" for 45 minutes. ``Bar.close_ts``, the bar publisher and
    the indicator snapshot all read this one.

    A weekly span is not capped: it ends with the week's LAST session, which only
    the holiday calendar knows, and nothing in the intraday path reads it.
    """
    if open_ts.tzinfo is None:
        raise ValueError("open_ts must be timezone-aware")
    nominal = open_ts + timedelta(seconds=interval_seconds)
    if interval_seconds > 86_400:
        return nominal
    session_close = datetime.combine(
        open_ts.astimezone(IST).date(), MARKET_CLOSE, tzinfo=IST
    ).astimezone(open_ts.tzinfo)
    return min(nominal, session_close)


DEFAULT_HOLIDAY_FILE = "config/nse_holidays.yaml"


class HolidayCalendarStatus:
    """Where the holiday list came from and whether it can be trusted.

    Returned alongside the dates so callers — notably ``doctor.py`` — can warn
    when the calendar is incomplete.  An incomplete list is a *silent* failure:
    the system treats a market holiday as a normal trading day and runs a
    pre-market cycle against data that will never arrive.
    """

    __slots__ = ("count", "covers_years", "dates", "path", "source", "verified")

    def __init__(
        self,
        dates: frozenset[date],
        *,
        verified: bool,
        source: str,
        path: str | None,
        covers_years: frozenset[int] = frozenset(),
    ) -> None:
        self.dates = dates
        self.verified = verified
        self.source = source
        self.path = path
        self.count = len(dates)
        #: Which calendar years this file actually describes. A holiday list is
        #: published one year at a time, so a 2026 file says NOTHING about
        #: 2027 — and an empty answer for 2027 is indistinguishable from "no
        #: holidays that year", which is a working-looking calendar that trades
        #: on Republic Day.
        #:
        #: Inferred from the dates when not declared - the loader's own rule -
        #: and EMPTY covers nothing (audit ENG-024, 16 Nov 2026): this used to
        #: read an empty set as "every year", the fail-open MarketCalendar had.
        self.covers_years = covers_years or frozenset(d.year for d in dates)

    def covers(self, d: date) -> bool:
        """Whether this list has anything to say about ``d``'s year."""
        return d.year in self.covers_years

    @property
    def is_trustworthy(self) -> bool:
        """True only when the file declares itself checked against NSE."""
        return self.verified and self.count > 0

    def __repr__(self) -> str:
        state = "verified" if self.is_trustworthy else "INCOMPLETE"
        return f"HolidayCalendarStatus({self.count} dates, {state}, {self.source!r})"


def _reject_unimplemented_special_sessions(entries: list[Any], path: str) -> None:
    """Refuse to start if the file asks for a session this code cannot run.

    ``special_sessions`` describes days that are otherwise closed but carry a
    real session — Muhurat trading, on Diwali: a Sunday in 2026, Friday
    29 October in 2027. The file carries a ``trade:`` flag per entry, and the
    recorded decision (SPRINT02 Q5, ADR-0001) is to stand down: one ceremonial
    hour has different liquidity and different spreads from every session the
    strategies were validated against.

    Standing down is what happens, but only because ``is_trading_day`` sees a
    weekend or a listed holiday (:func:`_require_special_sessions_closed`
    holds the file to that). It never reads this block. So an operator who
    flipped ``trade: true`` — a field that sits right there and describes
    itself — would change nothing at all, and would have no way to discover
    that.

    That is the "configuring a limit means the limit is enforced" mistake this
    project has already made once, with two exposure caps that were configured
    and binding on nothing. A config field that lies about its own effect is
    worse than no field: it invites a decision it cannot carry out.

    So the flag is honest in the only way it can be until a Muhurat session is
    actually supported — asking for it stops the system at load, in the
    pre-market, with a message saying why, rather than silently not happening.
    """
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("trade"):
            when = entry.get("date", "?")
            raise HolidayDataError(
                f"{path} asks to TRADE the special session on {when} "
                f"({entry.get('name', 'unnamed')}), and that is not implemented. "
                f"The calendar treats the day as closed (a weekend, or a date in "
                f"`holidays`), so setting `trade: true` would change nothing while "
                f"reading as though it had. Standing down is the recorded decision "
                f"(SPRINT02 Q5, ADR-0001); to trade it, the session's hours have to "
                f"be modelled first."
            )


def _require_special_sessions_closed(
    entries: list[Any], holidays: frozenset[date], path: str
) -> None:
    """Refuse a special session on a day the calendar would trade (E04-S07).

    **The decision.** Every ``special_sessions`` date must already be closed: a
    weekend, or a date in ``holidays``. An entry with no readable date is
    refused too, because it cannot be checked.

    **The failure it prevents.** ``is_trading_day`` never reads
    ``special_sessions``. While Muhurat fell on a Sunday that did not matter.
    In 2027 it falls on a Friday, and a file listing it only here would have
    the system trade Diwali as a full session, against ADR-0001, with
    ``trade: false`` written beside the date.

    **The alternative rejected.** Closing the day from this block. It is as
    safe, but it hides a file that disagrees with NSE's circular, which lists
    the day among its holidays.

    **What would make it wrong.** The owner choosing to trade Muhurat, once
    its hours are modelled (ADR-0001).
    """
    for entry in entries:
        when = entry.get("date") if isinstance(entry, dict) else None
        try:
            day = when if isinstance(when, date) else date.fromisoformat(str(when))
        except ValueError:
            raise HolidayDataError(
                f"{path} has a special session with no readable date: {entry!r:.120}. "
                f"Write it as `date: YYYY-MM-DD`; without one nothing can check that "
                f"the calendar closes the day."
            ) from None
        if day.weekday() not in WEEKEND and day not in holidays:
            raise HolidayDataError(
                f"{path} lists a special session on {day:%A %d %B %Y} that `holidays` "
                f"does not close, so the calendar would trade it as a full session. "
                f"Add {day} to `holidays` as NSE's circular does; standing down is the "
                f"recorded decision (ADR-0001)."
            )


def load_holidays_with_status(path: str | None = None) -> HolidayCalendarStatus:
    """Load the NSE holiday list, reporting whether it can be trusted.

    The file declares ``meta.verified_against_nse_circular``.  Until that is
    set to true, the list is treated as incomplete and callers should surface
    a warning rather than silently proceeding.
    """
    if path is None:
        return HolidayCalendarStatus(
            _FALLBACK_HOLIDAYS_2026,
            verified=False,
            source="built-in fallback (empty)",
            path=None,
        )

    import yaml

    try:
        with open(path, encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
    except FileNotFoundError:
        return HolidayCalendarStatus(
            _FALLBACK_HOLIDAYS_2026,
            verified=False,
            source=f"file not found: {path}",
            path=path,
        )

    parsed: set[date] = set()
    for entry in raw.get("holidays") or []:
        parsed.add(entry if isinstance(entry, date) else date.fromisoformat(str(entry)))

    special = raw.get("special_sessions") or []
    _reject_unimplemented_special_sessions(special, path)
    _require_special_sessions_closed(special, frozenset(parsed), path)

    meta = raw.get("meta") or {}
    covers = frozenset(int(y) for y in (meta.get("covers_years") or []))
    if not covers and parsed:
        # Infer from the data rather than assuming universal coverage. A file
        # that forgot to declare its years still must not imply it covers all
        # of them.
        covers = frozenset(d.year for d in parsed)
    return HolidayCalendarStatus(
        frozenset(parsed),
        verified=bool(meta.get("verified_against_nse_circular", False)),
        source=str(meta.get("source", path)),
        path=path,
        covers_years=covers,
    )


def load_holidays(path: str | None = None) -> frozenset[date]:
    """Load the NSE holiday list from a YAML file.

    Convenience wrapper over :func:`load_holidays_with_status` for callers
    that only need the dates.  **Prefer the status-returning version** where
    the completeness of the calendar matters — which is anywhere near a
    trading decision.
    """
    return load_holidays_with_status(path).dates
