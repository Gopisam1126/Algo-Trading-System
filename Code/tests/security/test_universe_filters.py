"""E07-S02: no ineligible name can reach an order through the universe.

Two guards on one rule must agree (the RSK-007 lesson): the hard filters
decide who is CONSIDERED before the open, and ``restrictions_from`` refuses an
entry at the order, and both read the same day's flags. If they disagreed, a
stock the filters admitted could be refused at every signal - or, worse, a
stock execution would refuse could be planned around all morning. Here every
combination of the four restriction flags is put to both.

And SPRINT02 8's bypass test, its watchlist half: a trade-for-trade stock
excluded by the filters cannot reach the shortlist even when a score for it is
injected downstream - the shortlist refuses a score for any non-survivor.
"""

from __future__ import annotations

import datetime as dt
import itertools
from decimal import Decimal
from typing import Any

import pytest

from algotrader.common.config import HardFilters
from algotrader.common.enums import Direction
from algotrader.execution.session_context import restrictions_from
from algotrader.premarket.hard_filters import BarFacts, evaluate, report_for
from algotrader.premarket.scoring import TradeabilityScore
from algotrader.premarket.shortlist import ShortlistError, shortlist

D = Decimal
GOOD_BARS = BarFacts(last_close=D("250"), avg_volume=D("900000"), avg_range_pct=D("3"))
#: The filters that read a restriction flag ``restrictions_from`` also reads.
RESTRICTION_FILTERS = {"exclude_t2t", "exclude_asm_gsm", "exclude_fno_ban"}
FLAGS = ("is_t2t", "is_asm", "is_gsm", "is_fno_ban")


def _status(**flags: Any) -> dict[str, Any]:
    return {
        "has_earnings_today": False,
        "has_circuit_band": False,
        "circuit_band_pct": None,
        "market_cap_rs": D("100000000000000"),
        "asm_category": None,
        "gsm_stage": 1 if flags.get("is_gsm") else None,
        **flags,
    }


class TestTheFiltersAndExecutionAgree:
    @pytest.mark.parametrize(
        "values",
        list(itertools.product((True, False, None), repeat=len(FLAGS))),
        ids=lambda v: "-".join({True: "T", False: "F", None: "N"}[x] for x in v),
    )
    def test_on_every_combination_of_the_restriction_flags(self, values: tuple) -> None:
        status = _status(**dict(zip(FLAGS, values, strict=True)))
        refused_at_entry = bool(restrictions_from(status))
        verdict = evaluate("ACME", status, GOOD_BARS, HardFilters())
        excluded = bool(set(verdict.excluded_by) & RESTRICTION_FILTERS)
        assert excluded == refused_at_entry, (status, verdict.excluded_by)
        # Nothing else in this status fails, so only a restriction can exclude it.
        assert set(verdict.excluded_by) <= RESTRICTION_FILTERS

    def test_no_row_for_the_day_is_refused_by_both(self) -> None:
        assert restrictions_from(None) is None  # eligibility never established
        verdict = evaluate("ACME", None, GOOD_BARS, HardFilters())
        assert RESTRICTION_FILTERS <= set(verdict.excluded_by)

    def test_the_control_a_clean_row_passes_both(self) -> None:
        status = _status(is_t2t=False, is_asm=False, is_gsm=False, is_fno_ban=False)
        assert restrictions_from(status) == ()
        assert evaluate("ACME", status, GOOD_BARS, HardFilters()).excluded == ()


def _score(symbol: str) -> TradeabilityScore:
    return TradeabilityScore(
        symbol=symbol,
        score=D("99"),
        direction=Direction.LONG,
        readings={},
        weights={},
        missing=(),
        dropped=(),
        timeframes=(),
        reason="",
    )


class TestAnExcludedStockCannotReachTheShortlist:
    def _report(self) -> Any:
        verdicts = {
            "CLEAN": evaluate(
                "CLEAN",
                _status(is_t2t=False, is_asm=False, is_gsm=False, is_fno_ban=False),
                GOOD_BARS,
                HardFilters(),
            ),
            "TTT-BE": evaluate(
                "TTT-BE",
                _status(is_t2t=True, is_asm=False, is_gsm=False, is_fno_ban=False),
                GOOD_BARS,
                HardFilters(),
            ),
        }
        return report_for(dt.date(2026, 12, 11), dt.date(2026, 12, 10), verdicts, HardFilters())

    def test_a_t2t_score_injected_downstream_is_refused(self) -> None:
        report = self._report()
        assert report.survivors == ("CLEAN",)
        with pytest.raises(ShortlistError, match="TTT-BE"):
            shortlist(
                {"CLEAN": _score("CLEAN"), "TTT-BE": _score("TTT-BE")},
                survivors=report.survivors,
                size=15,
            )

    def test_the_control_the_survivor_alone_is_ranked(self) -> None:
        report = self._report()
        ranked = shortlist({"CLEAN": _score("CLEAN")}, survivors=report.survivors, size=15)
        assert [r.symbol for r in ranked.ranked] == ["CLEAN"]
