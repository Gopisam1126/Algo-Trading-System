"""The hard filters: the day's universe without the stocks it cannot trade (E07-S02).

``INDIA_FEATURES_AND_CONFIG.md 5.2``: ten binary exclusions, applied to the
base universe (E07-S01) before anything is scored (E07-S03), each a key of
``universe.hard_filters``. A stock that fails any one is out of the day's
universe; nothing downstream sees it - the shortlist refuses a score for a
symbol that is not a survivor (E07-S04), so a T2T stock injected after this
stage cannot reach a watchlist either.

## The design record

**The decision.** Every configured filter is evaluated for every stock, and
EVERY filter a stock fails is recorded with its reason - not the first. The
order of :data:`FILTERS` (cheapest first: the day's status row, then the
bars) is the order of the funnel - how many survive each filter, in turn -
and of a stock's reasons, never a short-circuit. **Unknown fails**: a stock
with no status row for the day, a flag its source has not reported (NULL),
no close on the last session or fewer than 20 sessions of bars is excluded
by each filter that needed the fact, and the reason says which fact was
missing. ``exclude_*`` filters switched off in configuration are reported as
DISABLED, by name, every run - ``exclude_t2t`` cannot be (config refuses it).
The spread filter reads a live quote at the pre-open (``checked at
pre-open``, 5.2), so at 06:30 it is PENDING, by name, and no verdict is
final until :func:`apply_spreads` has run (E11-S07 calls it). What is not a
filter cannot be configured as one: :data:`FILTERS` and :data:`PARAMETERS`
are checked against ``HardFilters``'s fields at import, so a key added to
the config without a filter here stops the process from starting.

* **Price, volume and range** are read from the ADJUSTED daily bars of the
  20 sessions before the trade date (``BarRepository``; adjustment is the
  repository's): the last close is the close of the LAST session - a stock
  that did not trade then has none; the averages are over all 20 sessions -
  a stock that missed one has no 20-session average. The range is the mean
  of each session's high minus low over its close, in percent.
* **Market cap** is NSE's figure in rupees (E04-S12) against the floor in
  crores: ``market_cap_rs >= min_market_cap_cr x 10^7``, in Decimal.
* **The price band** passes NSE's "No Band" (``has_circuit_band`` false - the
  widest of all: stocks with derivatives and ETFs) and a band at or above the
  floor; NULL is unknown.
* **The flags** - T2T, ASM/GSM (every stage, GSM 0 included), the F&O ban,
  earnings - fail on anything but ``False``: ``restrictions_from``'s rule
  (``execution/session_context.py``), and a test holds the two to the same
  answers.

**The alternatives rejected.**

* *The first failing filter only, cheapest first* (the story's own task 1,
  and its build concern): "why was this excluded" would depend on the order,
  and a stock both in T2T and illiquid would read as T2T alone - so relaxing
  the T2T rule would appear to readmit it. Evaluating all ten costs two reads
  for the whole universe, not two per filter.
* *Averages over the sessions a stock traded*: a stock that traded on 12 of
  20 sessions would average twelve days of volume as if it were twenty -
  liquidity overstated, by the filter whose job is liquidity.
* *Treat the spread as passing until the pre-open*: a filter configured and
  not applied is the defect class ``test_config_honesty.py`` exists for.
* *A missing fact passes*: a NULL flag read as clean is the defect E04-S01
  removed from the schema (migration ``9c2f4e6a1b70``).

**The failure it prevents.** A stock no thesis can trade reaching the
shortlist and the AI's attention: delivery-only (T2T), under surveillance,
too illiquid to exit, too thin a band to move, results due - and, quieter,
a source that did not report today read as "nothing to report".

**What would make this wrong.** NSE redefining a series, a band or the PR
file's market cap (each source refuses a file it cannot read); the 20-session
window being too short or long for the volume floor's intent; and the
implausibility floor (:data:`MIN_SURVIVOR_SHARE`), which is judgment,
calibrated on the Nifty 200 in December 2026 (the SIT records it).

## What is not here

The pipeline stage (06:30) is E11-S03's: it calls :class:`HardFilterReader`
and stores the report. The spread at the pre-open is E11-S07's: it calls
:func:`apply_spreads` with the live quotes. Execution refuses a restricted
symbol at entry on its own (``restrictions_from``), filters or no filters.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Final, Protocol

from algotrader.common.calendar import IST
from algotrader.common.config import HardFilters
from algotrader.common.enums import Timeframe
from algotrader.common.text import one_safe_line

__all__ = [
    "FILTERS",
    "PARAMETERS",
    "PRE_OPEN",
    "STATUS_NOT_READ",
    "STATUS_READ",
    "WINDOW",
    "BarFacts",
    "Exclusion",
    "FilterReport",
    "HardFilterError",
    "HardFilterReader",
    "TopOfBook",
    "Verdict",
    "apply_spreads",
    "bar_facts",
    "evaluate",
    "spread_exclusion",
    "store_report",
]

#: The ten filters, by their ``universe.hard_filters`` key, cheapest first:
#: the day's status row (one read), then the bars (one read), then the live
#: quote (the pre-open). The order of the funnel and of a stock's reasons.
FILTERS: Final[tuple[str, ...]] = (
    "exclude_t2t",
    "exclude_asm_gsm",
    "exclude_fno_ban",
    "exclude_earnings_today",
    "min_circuit_band_pct",
    "min_market_cap_cr",
    "min_price",
    "min_avg_volume_20d",
    "min_avg_daily_range_pct",
    "max_spread_pct",
)

#: Applied at the pre-open from a live quote, and pending until then.
PRE_OPEN: Final[frozenset[str]] = frozenset({"max_spread_pct"})

#: ``HardFilters`` fields that tune a filter's PRODUCER, not filters: the
#: earnings window ``has_earnings_today`` is written with (E04-S06).
PARAMETERS: Final[frozenset[str]] = frozenset(
    {"earnings_sessions_before", "earnings_sessions_after"}
)

#: The status columns a filter reads, and those it deliberately does not.
#: Together they are every column ``DailyStatusRepository`` returns - a test
#: holds them to ``STATUS_COLUMNS``, so a new hazard column (E04-S10's ESM and
#: insolvency flags) fails it until it is read here or listed as not a filter.
STATUS_READ: Final[frozenset[str]] = frozenset(
    {
        "is_t2t",
        "is_asm",
        "asm_category",
        "is_gsm",
        "gsm_stage",
        "is_fno_ban",
        "has_earnings_today",
        "has_circuit_band",
        "circuit_band_pct",
        "market_cap_rs",
    }
)
STATUS_NOT_READ: Final[Mapping[str, str]] = {
    "is_cas_stock": "the square-off deadline's input, not an exclusion",
    "upper_circuit": "the day's limits are the live quote's (E14-S14)",
    "lower_circuit": "the day's limits are the live quote's (E14-S14)",
    "prev_close": "the price floor reads the adjusted bar, on today's basis",
}

#: Sessions the volume and range averages are taken over (5.2: "20-day").
WINDOW: Final = 20

#: Rupees in a crore: ``min_market_cap_cr`` is in crores, the stored figure
#: in rupees (E04-S12, QA-SEC-60).
CRORE: Final = Decimal(10) ** 7

#: Fewer survivors than this share of the base universe is implausible - an
#: alert, not a refusal: the verdicts are still true. Judgment, calibrated in
#: the SIT on the Nifty 200 (December 2026).
MIN_SURVIVOR_SHARE: Final = Decimal("0.25")

_HUNDRED: Final = Decimal(100)
_CENT: Final = Decimal("0.01")


def _check_the_filters_are_the_config() -> None:
    """At import: every ``HardFilters`` field is a filter here or a parameter,
    and every filter here is a field. A key added to the config with no filter
    behind it would read as a control and be none."""
    fields = set(HardFilters.model_fields)
    named = set(FILTERS) | PARAMETERS
    if len(set(FILTERS)) != len(FILTERS) or named != fields or not PRE_OPEN <= set(FILTERS):
        raise RuntimeError(
            "universe.hard_filters and premarket/hard_filters.py disagree: "
            f"config only {sorted(fields - named)}, filters only {sorted(named - fields)}"
        )


_check_the_filters_are_the_config()


class HardFilterError(ValueError):
    """The filters cannot be judged for the day at all - not a session, a
    symbol the master does not hold. Nothing is written."""

    def __init__(self, message: str) -> None:
        super().__init__(one_safe_line(message))


def _finite(value: Any) -> Decimal | None:
    """``value`` as a finite Decimal, or ``None``. PostgreSQL's ``numeric``
    holds NaN, which passes a ``> 0`` CHECK there (it sorts above every
    number); a numeric with a precision refuses Infinity, one without holds
    it. Every producer here admits only digits, so either is a hand edit or a
    new writer - and read as a number, a NaN crashed the whole day's filters
    and an infinite market cap passed its floor (QA-SEC-62). Unreadable is
    unknown, for that stock alone."""
    if value is None:
        return None
    number = Decimal(value)
    return number if number.is_finite() else None


# ---------------------------------------------------------------------------
# What a stock's bars say
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BarFacts:
    """What the filters read from a stock's daily bars. A value is ``None``
    when the bars cannot give it, and the matching ``no_*`` says why."""

    last_close: Decimal | None
    avg_volume: Decimal | None
    avg_range_pct: Decimal | None
    no_close: str = ""
    no_history: str = ""


def _ist_date(value: Any) -> dt.date:
    if not isinstance(value, dt.datetime) or value.tzinfo is None:
        raise HardFilterError("a bar's open time must be a timezone-aware datetime")
    return value.astimezone(IST).date()


def bar_facts(bars: Iterable[Mapping[str, Any]], sessions: Sequence[dt.date]) -> BarFacts:
    """The last session's close and the averages over ``sessions`` (oldest
    first), from a stock's ADJUSTED daily bars. A bar on any other day is not
    read; a session with no bar is one the stock did not trade."""
    if not sessions:
        raise HardFilterError("the window holds no sessions")
    wanted = set(sessions)
    by_day = {d: b for b in bars if (d := _ist_date(b["open_ts"])) in wanted}
    unreadable = sorted(
        d
        for d, b in by_day.items()
        if any((n := _finite(b[k])) is None or n <= 0 for k in ("high", "low", "close"))
    )
    if unreadable:
        why = f"the bar on {unreadable[0].isoformat()} is not a positive finite price"
        return BarFacts(None, None, None, no_close=why, no_history=why)
    last = sessions[-1]
    close = by_day.get(last)
    no_close = "" if close is not None else f"did not trade on {last.isoformat()}"
    if len(by_day) < len(sessions):
        return BarFacts(
            last_close=None if close is None else Decimal(close["close"]),
            avg_volume=None,
            avg_range_pct=None,
            no_close=no_close,
            no_history=(
                f"traded on {len(by_day)} of the {len(sessions)} sessions "
                f"{sessions[0].isoformat()}..{last.isoformat()}"
            ),
        )
    n = Decimal(len(sessions))
    volume = sum((Decimal(int(b["volume"])) for b in by_day.values()), Decimal(0)) / n
    ranges = (
        (Decimal(b["high"]) - Decimal(b["low"])) / Decimal(b["close"]) * _HUNDRED
        for b in by_day.values()
    )
    return BarFacts(
        last_close=None if close is None else Decimal(close["close"]),
        avg_volume=volume,
        avg_range_pct=sum(ranges, Decimal(0)) / n,
        no_close=no_close,
    )


# ---------------------------------------------------------------------------
# Each filter: why a stock fails it, or "" when it passes
# ---------------------------------------------------------------------------

Status = Mapping[str, Any] | None
_Check = Callable[[Status, BarFacts, HardFilters], str]


def _unknown(status: Status, what: str) -> str:
    return "no daily status for the trade date" if status is None else f"{what} unknown"


def _t2t(status: Status, bars: BarFacts, f: HardFilters) -> str:
    flag = None if status is None else status.get("is_t2t")
    if flag is False:
        return ""
    return "trade-for-trade (T2T) series" if flag is True else _unknown(status, "T2T")


def _surveillance(status: Status, bars: BarFacts, f: HardFilters) -> str:
    if status is None:
        return _unknown(status, "surveillance")
    why: list[str] = []
    asm = status.get("is_asm")
    if asm is True:
        category = status.get("asm_category")
        why.append(f"ASM {getattr(category, 'value', category)}" if category else "ASM")
    elif asm is not False:
        why.append("ASM unknown")
    gsm = status.get("is_gsm")
    if gsm is True:
        stage = status.get("gsm_stage")
        why.append(f"GSM stage {stage}" if stage is not None else "GSM")
    elif gsm is not False:
        why.append("GSM unknown")
    return ", ".join(why)


def _fno_ban(status: Status, bars: BarFacts, f: HardFilters) -> str:
    flag = None if status is None else status.get("is_fno_ban")
    if flag is False:
        return ""
    return "in the F&O ban" if flag is True else _unknown(status, "F&O ban")


def _earnings(status: Status, bars: BarFacts, f: HardFilters) -> str:
    flag = None if status is None else status.get("has_earnings_today")
    if flag is False:
        return ""
    return "results on or around the trade date" if flag is True else _unknown(status, "earnings")


def _circuit_band(status: Status, bars: BarFacts, f: HardFilters) -> str:
    if status is None:
        return _unknown(status, "price band")
    banded = status.get("has_circuit_band")
    if banded is False:
        return ""  # NSE's "No Band": the widest of all
    if banded is not True:
        return _unknown(status, "price band")
    pct = status.get("circuit_band_pct")
    if pct is None:
        return "price band unknown"
    band = _finite(pct)
    if band is None:
        return f"price band not a finite number ({pct})"
    if band >= f.min_circuit_band_pct:
        return ""
    return f"price band {band.normalize():f}% below the floor of {f.min_circuit_band_pct}%"


def _market_cap(status: Status, bars: BarFacts, f: HardFilters) -> str:
    stored = None if status is None else status.get("market_cap_rs")
    if stored is None:
        return _unknown(status, "market cap")
    rupees = _finite(stored)
    if rupees is None:
        return f"market cap not a finite number ({stored})"
    if rupees >= f.min_market_cap_cr * CRORE:
        return ""
    crores = (rupees / CRORE).quantize(_CENT)
    return f"market cap Rs {crores:,} cr below the floor of Rs {f.min_market_cap_cr:,} cr"


def _price(status: Status, bars: BarFacts, f: HardFilters) -> str:
    if bars.last_close is None:
        return bars.no_close or "no last close"
    if bars.last_close >= f.min_price:
        return ""
    return f"last close Rs {bars.last_close:,} below Rs {f.min_price:,}"


def _volume(status: Status, bars: BarFacts, f: HardFilters) -> str:
    if bars.avg_volume is None:
        return bars.no_history or "no 20-session volume"
    if bars.avg_volume >= f.min_avg_volume_20d:
        return ""
    shown = bars.avg_volume.to_integral_value()
    return f"average volume {shown:,} below {f.min_avg_volume_20d:,}"


def _range(status: Status, bars: BarFacts, f: HardFilters) -> str:
    if bars.avg_range_pct is None:
        return bars.no_history or "no 20-session range"
    if bars.avg_range_pct >= f.min_avg_daily_range_pct:
        return ""
    shown = bars.avg_range_pct.quantize(_CENT)
    return f"average daily range {shown}% below {f.min_avg_daily_range_pct}%"


_CHECKS: Final[Mapping[str, _Check]] = {
    "exclude_t2t": _t2t,
    "exclude_asm_gsm": _surveillance,
    "exclude_fno_ban": _fno_ban,
    "exclude_earnings_today": _earnings,
    "min_circuit_band_pct": _circuit_band,
    "min_market_cap_cr": _market_cap,
    "min_price": _price,
    "min_avg_volume_20d": _volume,
    "min_avg_daily_range_pct": _range,
}
if set(_CHECKS) != set(FILTERS) - PRE_OPEN:  # pragma: no cover - an import-time guard
    raise RuntimeError("every filter but the pre-open's needs a check")


def disabled_by(filters: HardFilters) -> tuple[str, ...]:
    """The ``exclude_*`` filters configuration has switched off, in order."""
    return tuple(
        name for name in FILTERS if name.startswith("exclude_") and getattr(filters, name) is False
    )


# ---------------------------------------------------------------------------
# A stock's verdict, and the day's
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Exclusion:
    """One filter a stock failed, and why. ``universe_filter``'s own rules
    (``excluded_by_known``, ``reasons_said``) hold at construction: an
    exclusion the table would refuse cannot be held."""

    filter: str
    detail: str

    def __post_init__(self) -> None:
        if self.filter not in FILTERS:
            raise HardFilterError(f"{str(self.filter)[:40]!r} is not a hard filter")
        if not isinstance(self.detail, str) or not self.detail:
            raise HardFilterError(f"an exclusion by {self.filter} needs its reason")


@dataclass(frozen=True)
class Verdict:
    """One stock's answer: every filter it failed, in :data:`FILTERS` order,
    and the filters not yet applied (the spread, until the pre-open). No
    filter twice, only a pre-open filter pending, and none both
    (``excluded_or_pending``) - checked here, and the sequences held as tuples
    (a ``frozen`` dataclass freezes the binding, not a list - QA-SEC-32)."""

    symbol: str
    excluded: tuple[Exclusion, ...]
    pending: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "excluded", tuple(self.excluded))
        object.__setattr__(self, "pending", tuple(self.pending))
        names = [e.filter for e in self.excluded]
        if len(set(names)) != len(names):
            raise HardFilterError(f"{self.symbol}: one filter excludes it twice")
        if not set(self.pending) <= PRE_OPEN or len(set(self.pending)) != len(self.pending):
            raise HardFilterError(f"{self.symbol}: only the pre-open's filter can be pending")
        if set(names) & set(self.pending):
            raise HardFilterError(f"{self.symbol}: a filter cannot exclude it and be pending")

    @property
    def survives(self) -> bool:
        """Failed nothing applied so far."""
        return not self.excluded

    @property
    def eligible(self) -> bool:
        """Failed nothing, and nothing is left to apply."""
        return not self.excluded and not self.pending

    @property
    def excluded_by(self) -> tuple[str, ...]:
        return tuple(e.filter for e in self.excluded)


def evaluate(symbol: str, status: Status, bars: BarFacts, filters: HardFilters) -> Verdict:
    """Every enabled filter but the pre-open's, for one stock."""
    off = set(disabled_by(filters))
    excluded: list[Exclusion] = []
    for name in FILTERS:
        if name in PRE_OPEN or name in off:
            continue
        why = _CHECKS[name](status, bars, filters)
        if why:
            excluded.append(Exclusion(name, one_safe_line(why)))
    return Verdict(
        symbol=symbol,
        excluded=tuple(excluded),
        pending=tuple(name for name in FILTERS if name in PRE_OPEN),
    )


@dataclass(frozen=True)
class FunnelStep:
    filter: str
    #: Stocks this filter excludes on its own; None when disabled or pending.
    fails: int | None
    #: Stocks left after this filter and every one before it.
    remaining: int
    state: str  # "applied" | "disabled" | "pending"


@dataclass(frozen=True)
class FilterReport:
    """The day's verdicts for the base universe."""

    trade_date: dt.date
    #: The last session the bars were read through.
    session: dt.date
    verdicts: Mapping[str, Verdict]
    disabled: tuple[str, ...]
    pending: tuple[str, ...]
    #: Below this many survivors the day is implausible (an alert).
    min_survivors: int = 0
    #: The base universe's symbols that the master did not hold, named.
    not_in_master: tuple[str, ...] = field(default=())

    def __post_init__(self) -> None:
        # Read-only once built: a stage that rewrote a verdict in place would
        # readmit a stock with nothing to show it (QA-SEC-32's shape).
        if not self.verdicts:
            raise HardFilterError("a report judges at least one stock")
        misfiled = [s for s, v in self.verdicts.items() if v.symbol != s]
        if misfiled:
            raise HardFilterError(f"the verdict filed under {misfiled[0][:40]} is another stock's")
        object.__setattr__(self, "verdicts", MappingProxyType(dict(self.verdicts)))
        object.__setattr__(self, "disabled", tuple(self.disabled))
        object.__setattr__(self, "pending", tuple(self.pending))
        object.__setattr__(self, "not_in_master", tuple(self.not_in_master))

    @property
    def base_size(self) -> int:
        return len(self.verdicts)

    @property
    def survivors(self) -> tuple[str, ...]:
        """What scoring may read: failed nothing applied so far."""
        return tuple(sorted(s for s, v in self.verdicts.items() if v.survives))

    @property
    def eligible(self) -> tuple[str, ...]:
        """What a plan may lock: failed nothing, nothing pending."""
        return tuple(sorted(s for s, v in self.verdicts.items() if v.eligible))

    @property
    def final(self) -> bool:
        return not self.pending

    @property
    def implausibly_small(self) -> bool:
        return len(self.survivors) < self.min_survivors

    def rows(self) -> list[dict[str, Any]]:
        """The verdicts as ``UniverseFilterRepository.replace_day`` stores them."""
        return [
            {
                "symbol": symbol,
                "excluded_by": verdict.excluded_by,
                "reasons": tuple(e.detail for e in verdict.excluded),
                "pending": verdict.pending,
            }
            for symbol, verdict in self.verdicts.items()
        ]

    def funnel(self) -> tuple[FunnelStep, ...]:
        remaining = set(self.verdicts)
        steps: list[FunnelStep] = []
        for name in FILTERS:
            failing = {s for s, v in self.verdicts.items() if name in v.excluded_by}
            if name in self.disabled:
                steps.append(FunnelStep(name, None, len(remaining), "disabled"))
            elif name in self.pending:
                steps.append(FunnelStep(name, None, len(remaining), "pending"))
            else:
                remaining -= failing
                steps.append(FunnelStep(name, len(failing), len(remaining), "applied"))
        return tuple(steps)

    def render(self) -> str:
        lines = [
            f"hard filters for {self.trade_date.isoformat()} (bars through "
            f"{self.session.isoformat()}): {len(self.survivors)} of {self.base_size} survive"
            + (", spread pending until the pre-open" if self.pending else ""),
        ]
        for step in self.funnel():
            fails = "-" if step.fails is None else str(step.fails)
            lines.append(
                f"  {step.filter:<24} {step.state:<8} excludes {fails:>4}  leaves {step.remaining}"
            )
        if self.not_in_master:
            lines.append(f"  not in the master: {', '.join(self.not_in_master)}")
        if self.implausibly_small:
            lines.append(
                f"ALERT: {len(self.survivors)} survivors is fewer than {self.min_survivors} "
                f"({MIN_SURVIVOR_SHARE:%} of {self.base_size}) - check the day's sources "
                f"before trusting this universe"
            )
        return "\n".join(lines)


def min_survivors_for(base_size: int) -> int:
    return math.ceil(Decimal(base_size) * MIN_SURVIVOR_SHARE)


def report_for(
    trade_date: dt.date,
    session: dt.date,
    verdicts: Mapping[str, Verdict],
    filters: HardFilters,
    *,
    not_in_master: Sequence[str] = (),
) -> FilterReport:
    return FilterReport(
        trade_date=trade_date,
        session=session,
        verdicts=dict(sorted(verdicts.items())),
        disabled=disabled_by(filters),
        pending=tuple(name for name in FILTERS if name in PRE_OPEN),
        min_survivors=min_survivors_for(len(verdicts)),
        not_in_master=tuple(sorted(not_in_master)),
    )


# ---------------------------------------------------------------------------
# The spread, at the pre-open (E11-S07 calls this)
# ---------------------------------------------------------------------------


class TopOfBook(Protocol):
    """A live quote's best bid and ask, and when it was true -
    ``ingest.quotes.QuoteState`` is one."""

    @property
    def bid(self) -> Decimal | None: ...

    @property
    def ask(self) -> Decimal | None: ...

    @property
    def as_of(self) -> dt.datetime: ...


def spread_exclusion(
    quote: TopOfBook | None, *, max_spread_pct: Decimal, not_before: dt.datetime
) -> str:
    """Why ``quote`` fails the spread filter, or "" - the spread as
    ``QuoteState.spread_pct`` measures it: (ask - bid) / bid, in percent."""
    if not_before.tzinfo is None:
        raise HardFilterError("not_before must be timezone-aware")
    if quote is None:
        return "no quote at the pre-open"
    if quote.as_of.tzinfo is None:
        return "the quote's time is not timezone-aware"
    if quote.as_of < not_before:
        return f"the quote is from {quote.as_of.astimezone(IST):%H:%M:%S} IST, before the pre-open"
    bid, ask = quote.bid, quote.ask
    if bid is None or ask is None:
        return "no two-sided quote at the pre-open"
    if _finite(bid) is None or _finite(ask) is None:
        return "the quote is not a finite number"
    if bid <= 0 or ask <= 0:
        return "no two-sided quote at the pre-open"
    if ask < bid:
        return "a crossed quote (ask below bid)"
    spread = (ask - bid) / bid * _HUNDRED
    if spread <= max_spread_pct:
        return ""
    return f"spread {spread.quantize(Decimal('0.001'))}% above {max_spread_pct}%"


def apply_spreads(
    report: FilterReport,
    quotes: Mapping[str, TopOfBook | None],
    *,
    filters: HardFilters,
    not_before: dt.datetime,
) -> FilterReport:
    """The report with the pre-open's spread applied - ``filters.max_spread_pct``,
    the configured ceiling, never a caller's number: every survivor judged on
    its quote (none is a failure), and nothing pending. A stock already
    excluded needs no quote - its verdict stands."""
    if not report.pending:
        raise HardFilterError("the spread has already been applied to this report")
    verdicts: dict[str, Verdict] = {}
    for symbol, verdict in report.verdicts.items():
        excluded = list(verdict.excluded)
        if verdict.survives:
            why = spread_exclusion(
                quotes.get(symbol), max_spread_pct=filters.max_spread_pct, not_before=not_before
            )
            if why:
                excluded.append(Exclusion("max_spread_pct", one_safe_line(why)))
        verdicts[symbol] = Verdict(symbol=symbol, excluded=tuple(excluded), pending=())
    return replace(report, verdicts=verdicts, pending=())


# ---------------------------------------------------------------------------
# The store's view
# ---------------------------------------------------------------------------


def window(calendar: Any, trade_date: dt.date, size: int = WINDOW) -> tuple[dt.date, ...]:
    """The ``size`` sessions before ``trade_date``, oldest first."""
    sessions: list[dt.date] = []
    cursor = trade_date
    for _ in range(size):
        cursor = calendar.previous_trading_day(cursor)
        sessions.append(cursor)
    return tuple(reversed(sessions))


class HardFilterReader:
    """The day's verdicts from the store: the status rows for the trade date
    and the adjusted daily bars of the :data:`WINDOW` sessions before it -
    two reads for any number of symbols.

    Raises :class:`~algotrader.common.weekly.StoreGapError` when the store
    holds no bar at all for a session of the window - read per stock, that
    gap would exclude every stock as "did not trade" - and
    :class:`HardFilterError` for a trade date that is not a session."""

    def __init__(self, factory: Any, calendar: Any, filters: HardFilters) -> None:
        self._factory = factory
        self._calendar = calendar
        self._filters = filters

    async def read(self, symbols: Iterable[str], *, trade_date: dt.date) -> FilterReport:
        from algotrader.common.db.engine import read_only
        from algotrader.common.db.repositories import (
            BarRepository,
            DailyStatusRepository,
            InstrumentRepository,
        )
        from algotrader.common.weekly import StoreGapError

        if not self._calendar.is_trading_day(trade_date):
            raise HardFilterError(f"{trade_date.isoformat()} is not a trading day")
        sessions = window(self._calendar, trade_date)
        names = sorted(set(symbols))
        if not names:
            raise HardFilterError("no symbols to filter")
        before = dt.datetime.combine(trade_date, dt.time(0), tzinfo=IST)
        async with read_only(self._factory) as db:
            instruments = InstrumentRepository(db)
            await instruments.refresh_cache()
            active = await instruments.active_symbols()
            known = [s for s in names if s in active]
            missing = [s for s in names if s not in active]
            if not known:
                # A report of nothing would store nothing - replacing the
                # day's verdicts with none, and reading as a quiet success.
                raise HardFilterError(
                    f"none of the {len(names)} symbol(s) is an active instrument in the "
                    f"master (first: {names[0][:40]})"
                )
            bars = BarRepository(db, instruments)
            held = await bars.daily_sessions_held(sessions)
            gaps = [d for d in sessions if d not in held]
            if gaps:
                raise StoreGapError(
                    f"the store holds no daily bars for {len(gaps)} of the {len(sessions)} "
                    f"sessions before {trade_date.isoformat()} (first: {gaps[0].isoformat()}); "
                    f"sync the bhavcopy first"
                )
            statuses = await DailyStatusRepository(db, instruments).for_symbols(known, trade_date)
            daily = await bars.warm_up_batch(known, Timeframe.D1, len(sessions), before=before)
        verdicts = {
            s: evaluate(s, statuses.get(s), bar_facts(daily.get(s, []), sessions), self._filters)
            for s in known
        }
        return report_for(trade_date, sessions[-1], verdicts, self._filters, not_in_master=missing)


async def store_report(factory: Any, report: FilterReport) -> int:
    """Replace the trade date's stored verdicts with ``report``'s, in one
    transaction. Returns the rows written."""
    from algotrader.common.db.engine import unit_of_work
    from algotrader.common.db.repositories import InstrumentRepository, UniverseFilterRepository

    async with unit_of_work(factory) as db:
        instruments = InstrumentRepository(db)
        await instruments.refresh_cache()
        return await UniverseFilterRepository(db, instruments).replace_day(
            report.trade_date, report.rows()
        )
