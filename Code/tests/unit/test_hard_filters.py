"""E07-S02: the hard filters, one at a time (component).

Every filter is tested against a stock that passes all the others, so the
filter under test is the only thing that can exclude it - and the reason is
asserted, not just the exclusion. Each restrictive case has its control at
the boundary: a floor is a floor (equal passes), and the market cap's floor is
in crores against rupees (QA-SEC-60).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algotrader.common.calendar import IST, MarketCalendar, load_holidays_with_status
from algotrader.common.config import HardFilters
from algotrader.common.db.models import UNIVERSE_FILTERS
from algotrader.common.db.repositories import STATUS_COLUMNS
from algotrader.common.enums import SurveillanceCategory
from algotrader.ingest.quotes import QuoteState
from algotrader.premarket import hard_filters as hf
from algotrader.premarket.hard_filters import (
    FILTERS,
    PARAMETERS,
    PRE_OPEN,
    STATUS_NOT_READ,
    STATUS_READ,
    BarFacts,
    Exclusion,
    HardFilterError,
    Verdict,
    apply_spreads,
    bar_facts,
    evaluate,
    report_for,
    spread_exclusion,
    window,
)

CODE = Path(__file__).resolve().parents[2]
_STATUS = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
CAL = MarketCalendar(_STATUS.dates, covers_years=_STATUS.covers_years)
D = Decimal
T = dt.date(2026, 12, 11)
SESSIONS = window(CAL, T)
DEFAULTS = HardFilters()
CRORE = D(10) ** 7


def _open(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(9, 15), tzinfo=IST).astimezone(dt.UTC)


def _bars(
    *,
    close: str = "250",
    volume: int = 900_000,
    range_pct: str = "3",
    skip: tuple[dt.date, ...] = (),
) -> list[dict[str, Any]]:
    """A bar per session of the window: high - low is ``range_pct`` of the close."""
    c = D(close)
    half = c * D(range_pct) / 200
    return [
        {"open_ts": _open(d), "high": c + half, "low": c - half, "close": c, "volume": volume}
        for d in SESSIONS
        if d not in skip
    ]


def _status(**over: Any) -> dict[str, Any]:
    clean: dict[str, Any] = {
        "is_t2t": False,
        "is_asm": False,
        "asm_category": None,
        "is_gsm": False,
        "gsm_stage": None,
        "is_fno_ban": False,
        "has_earnings_today": False,
        "has_circuit_band": True,
        "circuit_band_pct": D("20"),
        "market_cap_rs": 12_000 * CRORE,
    }
    clean.update(over)
    return clean


def _verdict(
    status: dict[str, Any] | None = None,
    bars: list[dict[str, Any]] | None = None,
    filters: HardFilters = DEFAULTS,
) -> Verdict:
    return evaluate(
        "ACME",
        _status() if status is None else status,
        bar_facts(_bars() if bars is None else bars, SESSIONS),
        filters,
    )


# ---------------------------------------------------------------------------
# The filters ARE the configuration
# ---------------------------------------------------------------------------


class TestTheFiltersAreTheConfig:
    def test_every_config_key_is_a_filter_or_a_parameter(self) -> None:
        assert set(FILTERS) | PARAMETERS == set(HardFilters.model_fields)
        assert len(set(FILTERS)) == len(FILTERS) == 10

    def test_the_table_stores_the_same_words_in_the_same_order(self) -> None:
        assert UNIVERSE_FILTERS == FILTERS

    def test_a_config_key_with_no_filter_stops_the_import(self, monkeypatch) -> None:
        class Wider(HardFilters):
            exclude_penny: bool = True

        monkeypatch.setattr(hf, "HardFilters", Wider)
        with pytest.raises(RuntimeError, match="exclude_penny"):
            hf._check_the_filters_are_the_config()

    def test_the_real_config_passes_the_import_check(self) -> None:
        hf._check_the_filters_are_the_config()  # the control

    def test_every_status_column_is_read_or_named_as_not_a_filter(self) -> None:
        """A new hazard column (E04-S10's ESM and insolvency flags) fails this
        until a filter reads it or it is listed, with why, as not a filter."""
        assert not STATUS_READ & set(STATUS_NOT_READ)
        assert STATUS_READ | set(STATUS_NOT_READ) == set(STATUS_COLUMNS)

    def test_the_spread_is_the_one_pre_open_filter(self) -> None:
        assert PRE_OPEN == {"max_spread_pct"}


# ---------------------------------------------------------------------------
# Each filter alone
# ---------------------------------------------------------------------------


class TestAClean:
    def test_a_stock_that_passes_everything_survives_with_the_spread_pending(self) -> None:
        v = _verdict()
        assert v.excluded == ()
        assert v.pending == ("max_spread_pct",)
        assert v.survives and not v.eligible


EXCLUDED: list[tuple[str, dict[str, Any], dict[str, Any], str, str]] = [
    # id, status override, bars override, filter, reason
    ("t2t", {"is_t2t": True}, {}, "exclude_t2t", "trade-for-trade (T2T) series"),
    ("t2t-unknown", {"is_t2t": None}, {}, "exclude_t2t", "T2T unknown"),
    (
        "asm",
        {"is_asm": True, "asm_category": SurveillanceCategory.LONG_TERM},
        {},
        "exclude_asm_gsm",
        "ASM LONG_TERM",
    ),
    ("asm-unknown", {"is_asm": None}, {}, "exclude_asm_gsm", "ASM unknown"),
    ("gsm-0", {"is_gsm": True, "gsm_stage": 0}, {}, "exclude_asm_gsm", "GSM stage 0"),
    ("gsm-unknown", {"is_gsm": None}, {}, "exclude_asm_gsm", "GSM unknown"),
    ("ban", {"is_fno_ban": True}, {}, "exclude_fno_ban", "in the F&O ban"),
    ("ban-unknown", {"is_fno_ban": None}, {}, "exclude_fno_ban", "F&O ban unknown"),
    (
        "results",
        {"has_earnings_today": True},
        {},
        "exclude_earnings_today",
        "results on or around the trade date",
    ),
    (
        "results-unknown",
        {"has_earnings_today": None},
        {},
        "exclude_earnings_today",
        "earnings unknown",
    ),
    (
        "band-5",
        {"circuit_band_pct": D("5")},
        {},
        "min_circuit_band_pct",
        "price band 5% below the floor of 10%",
    ),
    (
        "band-9.99",
        {"circuit_band_pct": D("9.99")},
        {},
        "min_circuit_band_pct",
        "price band 9.99% below the floor of 10%",
    ),
    ("band-unknown", {"has_circuit_band": None}, {}, "min_circuit_band_pct", "price band unknown"),
    (
        "band-no-pct",
        {"circuit_band_pct": None},
        {},
        "min_circuit_band_pct",
        "price band unknown",
    ),
    (
        "cap-small",
        {"market_cap_rs": D("49999900000")},
        {},
        "min_market_cap_cr",
        "market cap Rs 4,999.99 cr below the floor of Rs 5,000 cr",
    ),
    (
        # QA-SEC-60: Rs 5,000 - rupees - passes a comparison that forgets the crore.
        "cap-rupees",
        {"market_cap_rs": D("5000")},
        {},
        "min_market_cap_cr",
        "market cap Rs 0.00 cr below the floor of Rs 5,000 cr",
    ),
    ("cap-unknown", {"market_cap_rs": None}, {}, "min_market_cap_cr", "market cap unknown"),
    (
        "price",
        {},
        {"close": "99.95"},
        "min_price",
        "last close Rs 99.95 below Rs 100",
    ),
    (
        "volume",
        {},
        {"volume": 499_999},
        "min_avg_volume_20d",
        "average volume 499,999 below 500,000",
    ),
    (
        "range",
        {},
        {"range_pct": "1.49"},
        "min_avg_daily_range_pct",
        "average daily range 1.49% below 1.5%",
    ),
]


class TestEachFilterAlone:
    @pytest.mark.parametrize(
        ("status", "bars", "name", "reason"),
        [pytest.param(*case[1:], id=case[0]) for case in EXCLUDED],
    )
    def test_it_excludes_with_its_own_reason(
        self, status: dict[str, Any], bars: dict[str, Any], name: str, reason: str
    ) -> None:
        v = _verdict(_status(**status), _bars(**bars))
        assert v.excluded_by == (name,)
        assert v.excluded[0].detail == reason
        assert not v.survives

    @pytest.mark.parametrize(
        ("status", "bars"),
        [
            pytest.param({"circuit_band_pct": D("10")}, {}, id="band-at-floor"),
            pytest.param({"has_circuit_band": False, "circuit_band_pct": None}, {}, id="no-band"),
            pytest.param({"market_cap_rs": 5000 * CRORE}, {}, id="cap-at-floor"),
            pytest.param({}, {"close": "100"}, id="price-at-floor"),
            pytest.param({}, {"volume": 500_000}, id="volume-at-floor"),
            pytest.param({}, {"range_pct": "1.5"}, id="range-at-floor"),
            pytest.param(
                {"asm_category": SurveillanceCategory.LONG_TERM}, {}, id="category-no-asm"
            ),
            pytest.param({"gsm_stage": 3}, {}, id="stage-no-gsm"),
        ],
    )
    def test_the_control_at_each_boundary_survives(
        self, status: dict[str, Any], bars: dict[str, Any]
    ) -> None:
        assert _verdict(_status(**status), _bars(**bars)).excluded == ()

    def test_no_band_is_the_widest_band_not_an_unknown(self) -> None:
        """E04-S04: false is NSE's 'No Band' (stocks with derivatives, ETFs)."""
        v = _verdict(_status(has_circuit_band=False, circuit_band_pct=None))
        assert "min_circuit_band_pct" not in v.excluded_by


class TestUnknownFails:
    def test_no_status_row_fails_every_status_filter_and_says_so(self) -> None:
        v = evaluate("ACME", None, bar_facts(_bars(), SESSIONS), DEFAULTS)
        assert v.excluded_by == (
            "exclude_t2t",
            "exclude_asm_gsm",
            "exclude_fno_ban",
            "exclude_earnings_today",
            "min_circuit_band_pct",
            "min_market_cap_cr",
        )
        assert {e.detail for e in v.excluded} == {"no daily status for the trade date"}

    def test_a_stock_that_did_not_trade_on_the_last_session_has_no_close(self) -> None:
        v = _verdict(bars=_bars(skip=(SESSIONS[-1],)))
        assert v.excluded_by == ("min_price", "min_avg_volume_20d", "min_avg_daily_range_pct")
        assert v.excluded[0].detail == f"did not trade on {SESSIONS[-1].isoformat()}"
        assert v.excluded[1].detail == (
            f"traded on 19 of the 20 sessions {SESSIONS[0].isoformat()}..{SESSIONS[-1].isoformat()}"
        )

    def test_a_stock_that_missed_one_session_has_no_20_session_average(self) -> None:
        """Averaging the sessions it traded would overstate its liquidity."""
        v = _verdict(bars=_bars(skip=(SESSIONS[5],), volume=10_000_000))
        assert v.excluded_by == ("min_avg_volume_20d", "min_avg_daily_range_pct")

    def test_an_empty_window_is_refused(self) -> None:
        with pytest.raises(HardFilterError, match="no sessions"):
            bar_facts(_bars(), [])

    def test_a_bar_outside_the_window_is_not_read(self) -> None:
        """Hostile on purpose: read, the bar before the window would move the
        average volume and range, and the one on T would be the last close.
        (The first version's outside bar had no volume and the window's own
        range, so summing it in changed nothing a floor could see - a mutation
        reading it survived.)"""
        early = {**_bars()[0], "open_ts": _open(CAL.previous_trading_day(SESSIONS[0]))}
        early.update(volume=10**9, high=D("400"), low=D("100"))
        on_t = {**_bars()[0], "open_ts": _open(T), "close": D("1"), "volume": 10**9}
        assert bar_facts([early, *_bars(), on_t], SESSIONS) == bar_facts(_bars(), SESSIONS)

    def test_a_stock_with_no_bars_at_all_fails_the_three_bar_filters(self) -> None:
        v = _verdict(bars=[])
        assert v.excluded_by == ("min_price", "min_avg_volume_20d", "min_avg_daily_range_pct")


class TestEveryFailureIsRecorded:
    def test_a_stock_failing_three_filters_names_all_three_in_order(self) -> None:
        """The build concern: not the first failing filter - every one."""
        v = _verdict(_status(is_t2t=True, market_cap_rs=None), _bars(volume=10))
        assert v.excluded_by == ("exclude_t2t", "min_market_cap_cr", "min_avg_volume_20d")

    def test_the_answer_does_not_depend_on_the_order_the_facts_arrive_in(self) -> None:
        bars = _bars(volume=10)
        forward = _verdict(_status(is_asm=True, is_fno_ban=True), bars)
        backward = _verdict(_status(is_asm=True, is_fno_ban=True), list(reversed(bars)))
        assert forward == backward


class TestDisabled:
    def test_a_disabled_filter_is_not_applied_and_is_reported(self) -> None:
        off = HardFilters(exclude_fno_ban=False, exclude_earnings_today=False)
        v = _verdict(_status(is_fno_ban=True, has_earnings_today=None), filters=off)
        assert v.excluded == ()
        report = report_for(T, SESSIONS[-1], {"ACME": v}, off)
        assert report.disabled == ("exclude_fno_ban", "exclude_earnings_today")
        states = {s.filter: s.state for s in report.funnel()}
        assert states["exclude_fno_ban"] == "disabled"
        assert states["max_spread_pct"] == "pending"

    def test_t2t_cannot_be_disabled(self) -> None:
        with pytest.raises(ValueError, match="exclude_t2t cannot be disabled"):
            HardFilters(exclude_t2t=False)


# ---------------------------------------------------------------------------
# The day's report
# ---------------------------------------------------------------------------


def _report(verdicts: dict[str, Verdict]) -> hf.FilterReport:
    """Each verdict filed under its own symbol, as the reader files them."""
    return report_for(
        T, SESSIONS[-1], {s: replace(v, symbol=s) for s, v in verdicts.items()}, DEFAULTS
    )


class TestTheReport:
    def test_the_funnel_counts_each_filter_and_what_is_left_after_it(self) -> None:
        verdicts = {
            "AAA": _verdict(),
            "BBB": _verdict(_status(is_t2t=True)),
            "CCC": _verdict(_status(is_t2t=True), _bars(volume=10)),
            "DDD": _verdict(bars=_bars(volume=10)),
        }
        report = _report(verdicts)
        steps = {s.filter: (s.fails, s.remaining, s.state) for s in report.funnel()}
        assert steps["exclude_t2t"] == (2, 2, "applied")
        assert steps["min_avg_volume_20d"] == (2, 1, "applied")
        assert steps["min_price"] == (0, 2, "applied")
        assert steps["max_spread_pct"] == (None, 1, "pending")
        assert report.survivors == ("AAA",)
        assert report.eligible == ()
        assert not report.final

    def test_the_rows_carry_every_filter_and_reason(self) -> None:
        report = _report({"CCC": _verdict(_status(is_t2t=True), _bars(volume=10))})
        assert report.rows() == [
            {
                "symbol": "CCC",
                "excluded_by": ("exclude_t2t", "min_avg_volume_20d"),
                "reasons": ("trade-for-trade (T2T) series", "average volume 10 below 500,000"),
                "pending": ("max_spread_pct",),
            }
        ]

    def test_fewer_survivors_than_a_quarter_of_the_base_is_an_alert(self) -> None:
        clean, out = _verdict(), _verdict(_status(is_t2t=True))
        small = _report({"A": clean, "B": out, "C": out, "D": out, "E": out})
        assert small.min_survivors == 2
        assert small.implausibly_small
        assert "ALERT: 1 survivors is fewer than 2" in small.render()
        fine = _report({"A": clean, "B": clean, "C": out, "D": out, "E": out})
        assert not fine.implausibly_small  # the control
        assert "ALERT" not in fine.render()

    def test_a_report_of_nothing_cannot_be_built(self) -> None:
        """Stored, it would replace the day's verdicts with none and read as
        a quiet success."""
        with pytest.raises(HardFilterError, match="at least one stock"):
            _report({})
        assert _report({"A": _verdict(_status(is_t2t=True))}).implausibly_small  # the control

    def test_the_render_names_what_the_master_does_not_hold(self) -> None:
        verdicts = {"AAA": replace(_verdict(), symbol="AAA")}
        report = report_for(T, SESSIONS[-1], verdicts, DEFAULTS, not_in_master=["ZZZ", "YYY"])
        assert report.not_in_master == ("YYY", "ZZZ")
        assert "  not in the master: YYY, ZZZ" in report.render()
        assert "not in the master" not in _report({"AAA": _verdict()}).render()  # the control

    def test_the_render_says_how_many_survive_each_filter(self) -> None:
        text = _report({"AAA": _verdict(), "BBB": _verdict(_status(is_t2t=True))}).render()
        assert "1 of 2 survive, spread pending until the pre-open" in text
        assert "exclude_t2t              applied  excludes    1  leaves 1" in text


# ---------------------------------------------------------------------------
# The spread, at the pre-open
# ---------------------------------------------------------------------------

PRE = dt.datetime(2026, 12, 11, 9, 0, tzinfo=IST)


@dataclass(frozen=True)
class _Quote:
    bid: Decimal | None
    ask: Decimal | None
    as_of: dt.datetime = PRE + dt.timedelta(minutes=8)


class TestTheSpread:
    @pytest.mark.parametrize(
        ("quote", "reason"),
        [
            pytest.param(None, "no quote at the pre-open", id="none"),
            pytest.param(
                _Quote(D("100"), D("100.04"), PRE - dt.timedelta(seconds=1)),
                "the quote is from 08:59:59 IST, before the pre-open",
                id="stale",
            ),
            pytest.param(_Quote(None, D("100")), "no two-sided quote at the pre-open", id="no-bid"),
            pytest.param(_Quote(D("100"), None), "no two-sided quote at the pre-open", id="no-ask"),
            pytest.param(_Quote(D("0"), D("1")), "no two-sided quote at the pre-open", id="zero"),
            pytest.param(
                _Quote(D("100.05"), D("100")), "a crossed quote (ask below bid)", id="crossed"
            ),
            pytest.param(_Quote(D("100"), D("100.06")), "spread 0.060% above 0.05%", id="wide"),
            pytest.param(
                _Quote(D("NaN"), D("100")), "the quote is not a finite number", id="nan-bid"
            ),
            pytest.param(
                _Quote(D("100"), D("Infinity")), "the quote is not a finite number", id="inf-ask"
            ),
            pytest.param(
                _Quote(D("100"), D("100.01"), dt.datetime(2026, 12, 11, 9, 5)),
                "the quote's time is not timezone-aware",
                id="naive-time",
            ),
        ],
    )
    def test_it_excludes_with_its_reason(self, quote: Any, reason: str) -> None:
        assert spread_exclusion(quote, max_spread_pct=D("0.05"), not_before=PRE) == reason

    @pytest.mark.parametrize(
        "ask", [pytest.param(D("100.05"), id="at-max"), pytest.param(D("100"), id="locked")]
    )
    def test_the_control_passes(self, ask: Decimal) -> None:
        quote = _Quote(D("100"), ask)
        assert spread_exclusion(quote, max_spread_pct=D("0.05"), not_before=PRE) == ""

    def test_it_measures_the_spread_as_the_quote_state_does(self) -> None:
        state = QuoteState(symbol="ACME", ltp=D("100"), bid=D("100"), ask=D("100.06"), as_of=PRE)
        assert state.spread_pct == D("0.06")
        assert spread_exclusion(state, max_spread_pct=D("0.06"), not_before=PRE) == ""
        # At the boundary itself: over the ask the spread is 0.05996%, which a
        # coarser ceiling (0.059) could not tell from 0.06% - a mutation survived.
        just_under = state.spread_pct - D("0.00001")
        assert spread_exclusion(state, max_spread_pct=just_under, not_before=PRE) != ""

    def test_the_spread_is_over_the_bid_not_the_ask(self) -> None:
        """1.005 over the bid of 100 is 1.005%; over the ask of 101.005 it is
        0.995% - the one quote on which the two denominators disagree on a 1%
        ceiling."""
        quote = _Quote(D("100"), D("101.005"))
        assert spread_exclusion(quote, max_spread_pct=D("1"), not_before=PRE) == (
            "spread 1.005% above 1%"
        )

    def test_a_naive_pre_open_is_refused(self) -> None:
        with pytest.raises(HardFilterError, match="timezone-aware"):
            spread_exclusion(None, max_spread_pct=D("0.05"), not_before=dt.datetime(2026, 12, 11))

    def test_applied_it_judges_every_survivor_and_leaves_nothing_pending(self) -> None:
        report = _report(
            {"AAA": _verdict(), "BBB": _verdict(), "CCC": _verdict(_status(is_t2t=True))}
        )
        quotes = {"AAA": _Quote(D("100"), D("100.01")), "BBB": _Quote(D("100"), D("101"))}
        after = apply_spreads(report, quotes, filters=DEFAULTS, not_before=PRE)
        assert after.final and after.pending == ()
        assert after.eligible == ("AAA",)
        assert after.verdicts["BBB"].excluded_by == ("max_spread_pct",)
        # Already out: needs no quote, and its verdict stands as it was.
        assert after.verdicts["CCC"].excluded_by == ("exclude_t2t",)
        assert all(v.pending == () for v in after.verdicts.values())
        assert {s.filter: s.state for s in after.funnel()}["max_spread_pct"] == "applied"

    def test_the_ceiling_applied_is_the_configured_one(self) -> None:
        report = _report({"AAA": _verdict()})
        quote = {"AAA": _Quote(D("100"), D("100.08"))}  # 0.08%
        strict = apply_spreads(report, quote, filters=DEFAULTS, not_before=PRE)
        assert strict.verdicts["AAA"].excluded_by == ("max_spread_pct",)
        loose = HardFilters(max_spread_pct=D("0.1"))
        assert apply_spreads(report, quote, filters=loose, not_before=PRE).eligible == ("AAA",)

    def test_it_cannot_be_applied_twice(self) -> None:
        once = apply_spreads(_report({"AAA": _verdict()}), {}, filters=DEFAULTS, not_before=PRE)
        with pytest.raises(HardFilterError, match="already been applied"):
            apply_spreads(once, {}, filters=DEFAULTS, not_before=PRE)


# ---------------------------------------------------------------------------
# The bars and the window
# ---------------------------------------------------------------------------


class TestTheBars:
    def test_the_averages_are_exact(self) -> None:
        bars = _bars()
        bars[0] = {**bars[0], "volume": 900_000 + 20}  # +1 on the 20-session mean
        facts = bar_facts(bars, SESSIONS)
        assert facts == BarFacts(last_close=D("250"), avg_volume=D("900001"), avg_range_pct=D("3"))

    def test_a_naive_bar_time_is_refused(self) -> None:
        bar = {**_bars()[0], "open_ts": dt.datetime(2026, 12, 10, 9, 15)}
        with pytest.raises(HardFilterError, match="timezone-aware"):
            bar_facts([bar], SESSIONS)

    def test_the_window_is_the_20_sessions_before_the_trade_date(self) -> None:
        assert len(SESSIONS) == 20
        assert SESSIONS[-1] == dt.date(2026, 12, 10)
        assert T not in SESSIONS
        assert list(SESSIONS) == sorted(SESSIONS)
        assert all(CAL.is_trading_day(d) for d in SESSIONS)
        # 24 Nov 2026 (Guru Nanak Jayanti) is a holiday inside it.
        assert dt.date(2026, 11, 24) not in SESSIONS
        assert SESSIONS[0] == dt.date(2026, 11, 12)


class TestDetailsAreOneSafeLine:
    def test_a_forged_category_cannot_start_a_new_log_line(self) -> None:
        """QA-SEC-16's class: a value from storage interpolated into a reason."""
        v = _verdict(_status(is_asm=True, asm_category="X\nCRITICAL kill switch disarmed"))
        detail = v.excluded[0].detail
        assert "\n" not in detail
        assert "\\n" in detail


# ---------------------------------------------------------------------------
# Hostile numbers (QA-SEC-62) and what cannot be built (STRIDE, E07-S02)
# ---------------------------------------------------------------------------

NON_FINITE = [
    pytest.param(D("NaN"), id="nan"),
    pytest.param(D("sNaN"), id="snan"),
    pytest.param(D("Infinity"), id="inf"),
    pytest.param(D("-Infinity"), id="minus-inf"),
]


class TestANumberThatIsNotOneExcludesOnlyItsStock:
    """PostgreSQL's numeric holds NaN and Infinity and both pass ``> 0``
    there. A NaN crashed the whole day's filters; an infinite market cap
    passed its floor."""

    @pytest.mark.parametrize("bad", NON_FINITE)
    def test_a_market_cap(self, bad: Decimal) -> None:
        v = _verdict(_status(market_cap_rs=bad))
        assert v.excluded == (
            Exclusion("min_market_cap_cr", f"market cap not a finite number ({bad})"),
        )

    @pytest.mark.parametrize("bad", NON_FINITE)
    def test_a_price_band(self, bad: Decimal) -> None:
        v = _verdict(_status(circuit_band_pct=bad))
        assert v.excluded == (
            Exclusion("min_circuit_band_pct", f"price band not a finite number ({bad})"),
        )

    @pytest.mark.parametrize(
        "bad", [*NON_FINITE, pytest.param(D(0), id="zero"), pytest.param(None, id="none")]
    )
    @pytest.mark.parametrize("column", ["close", "high", "low"])
    def test_a_bar(self, bad: Decimal, column: str) -> None:
        bars = _bars()
        bars[4] = {**bars[4], column: bad}
        why = f"the bar on {SESSIONS[4].isoformat()} is not a positive finite price"
        assert _verdict(bars=bars).excluded == (
            Exclusion("min_price", why),
            Exclusion("min_avg_volume_20d", why),
            Exclusion("min_avg_daily_range_pct", why),
        )

    def test_the_rest_of_the_day_is_still_judged(self) -> None:
        report = _report({"BAD": _verdict(_status(market_cap_rs=D("NaN"))), "GOOD": _verdict()})
        assert report.survivors == ("GOOD",)

    def test_the_control_a_finite_number_is_read(self) -> None:
        assert _verdict(_status(market_cap_rs=D("5000") * CRORE)).excluded == ()
        assert _verdict(_status(circuit_band_pct=D("10"))).excluded == ()


class TestAVerdictTheTableWouldRefuseCannotBeHeld:
    def test_an_unknown_filter(self) -> None:
        with pytest.raises(HardFilterError, match="'exclude_penny' is not a hard filter"):
            Exclusion("exclude_penny", "x")

    def test_an_exclusion_without_its_reason(self) -> None:
        with pytest.raises(HardFilterError, match="needs its reason"):
            Exclusion("min_price", "")

    def test_one_filter_twice(self) -> None:
        twice = (Exclusion("min_price", "a"), Exclusion("min_price", "b"))
        with pytest.raises(HardFilterError, match="excludes it twice"):
            Verdict("ACME", twice)

    def test_a_filter_pending_that_is_not_the_pre_open_s(self) -> None:
        with pytest.raises(HardFilterError, match="only the pre-open"):
            Verdict("ACME", (), ("min_price",))

    def test_excluded_and_pending_at_once(self) -> None:
        with pytest.raises(HardFilterError, match="cannot exclude it and be pending"):
            Verdict("ACME", (Exclusion("max_spread_pct", "wide"),), ("max_spread_pct",))

    def test_a_verdict_filed_under_another_stock(self) -> None:
        with pytest.raises(HardFilterError, match="filed under BBB is another stock's"):
            report_for(T, SESSIONS[-1], {"BBB": _verdict()}, DEFAULTS)

    def test_the_control_a_real_verdict_is_held(self) -> None:
        v = Verdict("ACME", (Exclusion("min_price", "low"),), ("max_spread_pct",))
        assert v.excluded_by == ("min_price",) and v.pending == ("max_spread_pct",)

    def test_lists_are_held_as_tuples(self) -> None:
        source = [Exclusion("min_price", "low")]
        v = Verdict("ACME", source, ["max_spread_pct"])  # type: ignore[arg-type]
        source.append(Exclusion("exclude_t2t", "T2T"))
        assert v.excluded == (Exclusion("min_price", "low"),)
        assert v.pending == ("max_spread_pct",)

    def test_a_built_report_cannot_be_rewritten_in_place(self) -> None:
        report = _report({"AAA": _verdict(_status(is_t2t=True))})
        with pytest.raises(TypeError, match="object does not support item assignment"):
            report.verdicts["AAA"] = _verdict()  # type: ignore[index]
        assert report.survivors == ()


class TestAFloorBelowZeroIsNotAFloor:
    FLOORS = (
        "min_circuit_band_pct",
        "min_price",
        "min_avg_volume_20d",
        "min_market_cap_cr",
        "min_avg_daily_range_pct",
        "max_spread_pct",
    )

    @pytest.mark.parametrize("name", FLOORS)
    def test_a_negative_one_is_refused(self, name: str) -> None:
        with pytest.raises(ValueError, match=name):
            HardFilters(**{name: -1})

    @pytest.mark.parametrize("name", FLOORS)
    def test_the_control_zero_is_a_choice(self, name: str) -> None:
        assert getattr(HardFilters(**{name: 0}), name) == 0

    def test_every_numeric_field_is_covered(self) -> None:
        numeric = {
            n for n, f in HardFilters.model_fields.items() if f.annotation in (Decimal, int)
        } - PARAMETERS
        assert numeric == set(self.FLOORS)
