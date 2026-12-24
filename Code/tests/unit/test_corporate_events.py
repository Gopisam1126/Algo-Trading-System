"""Corporate actions and the earnings calendar from NSE's PR file (E04-S06).

The fixtures under ``tests/fixtures/pr`` are NSE's own PR files for eleven
2026 sessions with every member but ``bc`` and ``bm`` dropped (the rest is
~640 KB a day and unread). Each was chosen for a fact the module rests on:

* PR010126 - the eve of MCX's 1:5 split (ex 2 Jan 2026).
* PR120126..PR140126 - AJMERA's split, listed ex 15 Jan until 15 Jan became
  a closure, then ex 14 Jan.
* PR300126, PR010226, PR020226 - the Budget Sunday: 1 Feb's file holds 170
  board-meeting intimations no other file repeats.
* PR030926 - TVSHLTD's "SCH AGMT-BONUS NCRPS 1:1", a bonus of PREFERENCE shares.
* PR081226, PR091226 - WOMANCART's "RIGHTS97:1000@PRMRS140/-".
* PR101226 - MITTAL's consolidation, listed with no ex-date.

PR010126 and PR091226 also keep NSE's ``mcap`` member whole (E04-S12): the
market caps, whose rows must add up to NSE's own totals, cannot be reduced.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import re
import zipfile
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algotrader.common.calendar import (
    IST,
    HolidayDataError,
    MarketCalendar,
    load_holidays,
)
from algotrader.common.db.corporate_actions import check_ratio, factors_for
from algotrader.common.enums import CorporateActionType
from algotrader.premarket import corporate_events as ce
from algotrader.premarket.corporate_events import (
    BM_HEADER,
    LOOKBACK_DAYS,
    ActionKind,
    BoardMeeting,
    CorporateEventSync,
    EarningsWindow,
    PrArchive,
    PrFile,
    PrFileError,
    PrFileMissingError,
    actions_due,
    classify_purpose,
    earnings_flags,
    fetch_pr_file,
    in_window,
    parse_pr_file,
)
from algotrader.premarket.surveillance import Fetched, SyncOutcome
from tests.pr_files import (
    BC_HEAD,
    FIXTURES,
    MCAP_HEAD,
    bc_row,
    bm_row,
    evening,
    fill_archive,
    make_zip,
    mcap_member,
    mcap_row,
    real,
    window_of,
)

CODE = Path(__file__).resolve().parents[2]
CAL = MarketCalendar.from_file(CODE / "config" / "nse_holidays.yaml")
#: 2026's holidays with the next year missing, as every December until it is added.
CAL_2026 = MarketCalendar(
    frozenset(
        d for d in load_holidays(str(CODE / "config" / "nse_holidays.yaml")) if d.year == 2026
    ),
    covers_years=frozenset({2026}),
)


def parsed(stem: str) -> PrFile:
    day = dt.datetime.strptime(stem[2:], "%d%m%y").date()
    return parse_pr_file(real(stem), session=day)


# ---------------------------------------------------------------------------
# Classifying a purpose
# ---------------------------------------------------------------------------


class TestAPurposeIsReadOrNamed:
    @pytest.mark.parametrize(
        ("purpose", "kind", "ratio"),
        [
            # Face value falls: a split, stored as the face values new:old.
            ("FVSPLT FRM RS 10 TO RE 1", ActionKind.SPLIT, ("1", "10")),
            ("FV SPLT FRM RS 10 TO 1", ActionKind.SPLIT, ("1", "10")),
            ("FV SPLT FRM RS10 TO RE1", ActionKind.SPLIT, ("1", "10")),
            ("FVSPLT FRMRS 100 TO RE 1", ActionKind.SPLIT, ("1", "100")),
            ("FVSPLT FRM RS 5 TO RS 2", ActionKind.SPLIT, ("2", "5")),
            ("FV SPLT FRM RS 10 TO RS 2", ActionKind.SPLIT, ("2", "10")),
            # Face value rises: a consolidation (CCAVENUE, MITTAL).
            ("CNSLDATNRE1 TO RS10", ActionKind.CONSOLIDATION, ("10", "1")),
            # "BONUS a:b" is a new for every b held: 1:1 -> one becomes two.
            ("BONUS 1:1", ActionKind.BONUS, ("1", "2")),
            ("BONUS 1:10", ActionKind.BONUS, ("10", "11")),
            ("BONUS 3:2", ActionKind.BONUS, ("2", "5")),
        ],
    )
    def test_each_ratio_spelling(
        self, purpose: str, kind: ActionKind, ratio: tuple[str, str]
    ) -> None:
        got = classify_purpose(purpose)
        assert got.kind is kind
        assert got.ratio == (Decimal(ratio[0]), Decimal(ratio[1]))
        # Every ratio is one the table accepts, pointing the right way.
        check_ratio(CorporateActionType(kind.value), *got.ratio)

    def test_a_split_lowers_the_history_and_a_consolidation_raises_it(self) -> None:
        split = classify_purpose("FVSPLT FRM RS 10 TO RS 2")
        assert split.ratio is not None
        factors = factors_for("SPLIT", ratio_from=split.ratio[0], ratio_to=split.ratio[1])
        assert factors.price == Decimal("0.2") and factors.volume == 5
        merged = classify_purpose("CNSLDATNRE1 TO RS10")
        assert merged.ratio is not None
        factors = factors_for("CONSOLIDATION", ratio_from=merged.ratio[0], ratio_to=merged.ratio[1])
        assert factors.price == 10 and factors.volume == Decimal("0.1")

    @pytest.mark.parametrize(
        ("purpose", "amount"),
        [
            ("DIV - RS 8.50 PER SH", "8.50"),
            ("INTDIV - RE 0.75 PER SH", "0.75"),
            ("DIV-RS 5/SPLDIV-RS 10", "15"),
            ("DIV/SPDV-RS 2 & RS 3", "5"),
            ("INTDV/SPDV - RS 1 & 2", "3"),
            ("DIVIDEND RS 4 PER SH", "4"),
        ],
    )
    def test_a_dividend_is_every_part_summed(self, purpose: str, amount: str) -> None:
        got = classify_purpose(purpose)
        assert got.kind is ActionKind.DIVIDEND
        assert got.amount == Decimal(amount)

    def test_a_preference_share_bonus_is_not_an_equity_bonus(self) -> None:
        """Read as an equity bonus, NCRPS 1:1 would halve TVSHLTD's history."""
        got = classify_purpose("SCH AGMT-BONUS NCRPS 1:1")
        assert got.kind is ActionKind.UNMODELLED
        assert got.label == "PREFERENCE SHARES"
        assert got.ratio is None
        # Control: the same ratio, of equity, is a bonus.
        assert classify_purpose("BONUS 1:1").kind is ActionKind.BONUS

    @pytest.mark.parametrize(
        ("purpose", "label"),
        [
            ("RIGHTS97:1000@PRMRS140/-", "RIGHTS"),
            ("RIGHTS 1:5 @PRM RS 100/-", "RIGHTS"),
            ("RGHTS 1:4 @PRM RS 20/-", "RIGHTS"),
            ("DEMERGER", "DEMERGER"),
            ("MERGER", "MERGER"),
            ("CAPITAL REDUCTION", "CAPITAL REDUCTION"),
            ("CAP RED", "CAPITAL REDUCTION"),
        ],
    )
    def test_a_basis_change_with_no_ratio_here_is_named(self, purpose: str, label: str) -> None:
        got = classify_purpose(purpose)
        assert (got.kind, got.label) == (ActionKind.UNMODELLED, label)

    @pytest.mark.parametrize(
        "purpose", ["BUY BACK", "ANNUAL GENERAL MEETING", "INTEREST PAYMENT", "REDEMPTION"]
    )
    def test_what_moves_no_price_is_neither_written_nor_reported(self, purpose: str) -> None:
        assert classify_purpose(purpose).kind is ActionKind.NO_PRICE_EFFECT

    @pytest.mark.parametrize(
        ("purpose", "kind"),
        [
            ("FVSPLT FRMRS 100 TO RE 1", ActionKind.SPLIT),  # 2026's widest, real
            ("FVSPLT FRM RS 1000 TO RE 1", ActionKind.SPLIT),  # the bound itself
            ("FVSPLT FRM RS 1001 TO RE 1", ActionKind.UNRECOGNISED),
            ("FVSPLT FRM RS 10 TO RE 0.001", ActionKind.UNRECOGNISED),
            ("CNSLDATNRE1 TO RS1000", ActionKind.CONSOLIDATION),
            ("CNSLDATNRE1 TO RS1001", ActionKind.UNRECOGNISED),
            ("BONUS 999:1", ActionKind.BONUS),  # 1:1000 shares
            ("BONUS 1000:1", ActionKind.UNRECOGNISED),  # 1:1001
        ],
    )
    def test_a_ratio_wider_than_any_real_one_is_reported_not_written(
        self, purpose: str, kind: ActionKind
    ) -> None:
        """A typo in NSE's text rescales a whole history; 1:100 is the widest
        of 2026's 111 ratio actions, and the bound is ten times that."""
        got = classify_purpose(purpose)
        assert got.kind is kind
        if kind is ActionKind.UNRECOGNISED:
            assert got.ratio is None and got.label.startswith("IMPLAUSIBLE RATIO")
            assert len(got.label) <= ce._PURPOSE_SHOWN
        else:
            assert got.ratio is not None

    @pytest.mark.parametrize(
        "purpose",
        [
            "DIV - RE PER 0.125 SH",
            # One part read, one not: never recorded as the part that read.
            "DIV - RS 5/SPLDIV - RE PER 0.125 SH",
            "SUB-DIVISION INTO TWO",
            "FVSPLT FRM RS 10 TO RS 10",
            "BONUS 0:1",
            "BONUS",
            "",
        ],
    )
    def test_what_cannot_be_read_is_unrecognised_never_guessed(self, purpose: str) -> None:
        got = classify_purpose(purpose)
        assert got.kind is ActionKind.UNRECOGNISED
        assert got.ratio is None and got.amount is None

    def test_every_ratio_action_in_the_real_files_is_read(self) -> None:
        """No split, bonus or consolidation NSE listed in these sessions is
        left UNRECOGNISED - which would leave its history unadjusted."""
        seen = 0
        for path in sorted(FIXTURES.glob("PR*.zip")):
            for action in parsed(path.stem).actions:
                text = action.purpose.upper()
                if any(word in text for word in ("SPLT", "SPLIT", "BONUS", "CNSLDATN")):
                    seen += 1
                    assert classify_purpose(action.purpose).kind is not ActionKind.UNRECOGNISED
        assert seen > 20


# ---------------------------------------------------------------------------
# Parsing one file
# ---------------------------------------------------------------------------


class TestTheRealFilesParse:
    def test_the_budget_sunday_file(self) -> None:
        pr = parsed("PR010226")
        assert pr.session == dt.date(2026, 2, 1)
        assert len(pr.meetings) == 171
        # 170 of them are in neither neighbour's file: skip the Sunday and
        # they are never seen.
        seen = {
            (m.symbol, m.meeting_date) for s in ("PR300126", "PR020226") for m in parsed(s).meetings
        }
        assert sum((m.symbol, m.meeting_date) not in seen for m in pr.meetings) == 170
        assert all(a.series in ce.EQUITY_SERIES for a in pr.actions)
        adventhtl = [m for m in pr.meetings if m.symbol == "ADVENTHTL"]
        assert adventhtl and adventhtl[0].meeting_date == dt.date(2026, 2, 4)
        assert adventhtl[0].results

    def test_results_named_only_on_a_continuation_line_still_count(self) -> None:
        """NSE's first line is often only the category; the board's own words,
        "to consider the financial results", follow on the next."""
        raw = make_zip(
            dt.date(2026, 1, 1),
            bm=[
                "Acme Limited ACME : 02-JAN-2026 : Board Meeting Intimation",
                "    to consider the audited financial results",
                "Beta Limited BETA : 02-JAN-2026 : Board Meeting Intimation",
                "    to consider fund raising",
            ],
        )
        acme, beta = parse_pr_file(raw, session=dt.date(2026, 1, 1)).meetings
        assert acme.results and acme.purpose.endswith("audited financial results")
        assert not beta.results

    def test_a_purpose_running_over_several_lines_is_one_meeting(self) -> None:
        paths = sorted(FIXTURES.glob("PR*.zip"))
        assert paths, "no PR fixture - nothing was checked"
        for path in paths:
            raw_bm = zipfile.ZipFile(path).read(
                next(n for n in zipfile.ZipFile(path).namelist() if n.startswith("bm"))
            )
            records = sum(
                1
                for line in raw_bm.decode("latin-1").splitlines()[1:]
                if ce._BM_RECORD.match(line.strip())
            )
            assert records, f"{path.name} has no meeting - 0 == 0 proves nothing"
            assert len(parsed(path.stem).meetings) == records

    def test_debt_and_other_series_are_not_read(self) -> None:
        raw = make_zip(
            dt.date(2026, 1, 1),
            bc=[
                bc_row("1003SCL31A", "2026-01-02", "INTEREST PAYMENT", series="N1"),
                bc_row("AJMERA", "2026-01-02", "FVSPLT FRM RS 10 TO RS 2", series="BL"),
                bc_row("MCX", "2026-01-02", "FVSPLT FRM RS 10 TO RS 2"),
            ],
        )
        actions = parse_pr_file(raw, session=dt.date(2026, 1, 1)).actions
        assert [(a.symbol, a.series) for a in actions] == [("MCX", "EQ")]


class TestAFileThatIsNotWholeIsRefused:
    DAY = dt.date(2026, 1, 1)

    def refuses(self, raw: bytes, match: str) -> None:
        with pytest.raises(PrFileError, match=match):
            parse_pr_file(raw, session=self.DAY)

    def test_not_a_zip(self) -> None:
        self.refuses(b"<html>busy</html>", "not a whole zip")

    def test_a_cut_zip(self) -> None:
        raw = make_zip(self.DAY, bc=[bc_row("MCX", "2026-01-02", "BONUS 1:1")])
        self.refuses(raw[: len(raw) // 2], "not a whole zip")

    def test_a_damaged_member(self) -> None:
        raw = bytearray(make_zip(self.DAY, bc=[bc_row("MCX", "2026-01-02", "BONUS 1:1")] * 50))
        raw[60] ^= 0xFF  # inside the first member's compressed data
        self.refuses(bytes(raw), "not a whole zip")

    def test_a_member_missing_or_for_another_day(self) -> None:
        self.refuses(make_zip(self.DAY, bc_name="bc02012026.csv"), "member")
        self.refuses(make_zip(self.DAY, bm_name="bm31122025.txt"), "member")

    def test_a_member_that_inflates_past_its_bound(self) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("bc01012026.csv", BC_HEAD + "\n" + " " * (ce.MAX_MEMBER_BYTES + 1))
            archive.writestr("bm01012026.txt", BM_HEADER)
        self.refuses(buffer.getvalue(), "inflates past")

    def test_a_member_larger_than_its_header_says(self) -> None:
        """The bound holds on what is READ, not on what the header claims."""

        class Lying:
            def __init__(self) -> None:
                self.info = zipfile.ZipInfo("bc01012026.csv")
                self.info.file_size = 10

            def infolist(self) -> list[zipfile.ZipInfo]:
                return [self.info]

            def open(self, info: zipfile.ZipInfo) -> io.BytesIO:
                return io.BytesIO(b" " * (ce.MAX_MEMBER_BYTES + 1))

        with pytest.raises(PrFileError, match="inflates past"):
            ce._member(Lying(), "bc01012026.csv", self.DAY)  # type: ignore[arg-type]

    def test_a_file_past_its_bound(self, monkeypatch: pytest.MonkeyPatch) -> None:
        raw = make_zip(self.DAY)
        monkeypatch.setattr(ce, "MAX_FILE_BYTES", len(raw) - 1)
        self.refuses(raw, "exceeds")

    def test_blank_lines_at_the_end_are_not_rows(self) -> None:
        raw = make_zip(
            self.DAY,
            bc=[bc_row("MCX", "2026-01-02", "BONUS 1:1"), "", ""],
            bm=[bm_row("MCX", self.DAY), "", "   "],
        )
        got = parse_pr_file(raw, session=self.DAY)
        assert (len(got.actions), len(got.meetings)) == (1, 1)

    def test_a_changed_bc_header(self) -> None:
        self.refuses(make_zip(self.DAY, bc_head=BC_HEAD.replace("EX_DT", "EXDATE")), "header")

    def test_a_bc_row_of_the_wrong_width(self) -> None:
        self.refuses(make_zip(self.DAY, bc=["EQ,MCX,MCX Ltd,2026-01-02"]), "fields")

    def test_a_bc_date_that_is_not_one(self) -> None:
        self.refuses(make_zip(self.DAY, bc=[bc_row("MCX", "02-01-2026", "BONUS 1:1")]), "date")

    def test_a_bc_symbol_that_is_not_one(self) -> None:
        self.refuses(
            make_zip(self.DAY, bc=[bc_row("MCX;", "2026-01-02", "BONUS 1:1")]), "is not a symbol"
        )
        # Control: the same row with NSE's own spelling parses.
        raw = make_zip(self.DAY, bc=[bc_row("BAJAJ-AUTO", "2026-01-02", "BONUS 1:1")])
        assert parse_pr_file(raw, session=self.DAY).actions[0].symbol == "BAJAJ-AUTO"

    def test_a_bm_symbol_that_is_not_one(self) -> None:
        self.refuses(
            make_zip(self.DAY, bm=["Acme Ltd AC;ME : 02-JAN-2026 : Results"]), "is not a symbol"
        )

    def test_a_changed_bm_header(self) -> None:
        self.refuses(make_zip(self.DAY, bm_head="COMPANY SYMBOL DATE PURPOSE"), "header")

    def test_a_continuation_before_any_meeting(self) -> None:
        self.refuses(make_zip(self.DAY, bm=["to consider results"]), "continues no record")

    def test_a_meeting_date_that_is_not_one(self) -> None:
        self.refuses(make_zip(self.DAY, bm=["Acme Ltd ACME : 31-FEB-2026 : Results"]), "not a date")
        self.refuses(make_zip(self.DAY, bm=["Acme Ltd ACME : 01-FOO-2026 : Results"]), "not a date")

    @pytest.mark.parametrize("breaker", ["\n", "\r", "\u2028", "\x85"])
    def test_a_refusal_echoing_the_file_is_one_safe_line(self, breaker: str) -> None:
        # A quoted cell keeps the break inside the SYMBOL, so the refusal is
        # the one that echoes it (not the field count's).
        row = (
            f'EQ,"MCX{breaker}CRITICAL kill switch disarmed",x,2026-01-02,,,2026-01-02,,,BONUS 1:1'
        )
        with pytest.raises(PrFileError, match="is not a symbol") as caught:
            parse_pr_file(make_zip(self.DAY, bc=[row]), session=self.DAY)
        assert not any(c in str(caught.value) for c in "\n\r\u2028\x85")


# ---------------------------------------------------------------------------
# Market capitalisation: the mcap member (E04-S12)
# ---------------------------------------------------------------------------

D = dt.date(2026, 6, 15)
#: The filler rows' sum: MIN_MARKET_CAP_ROWS of Rs 10 lakh.
FILLED = Decimal(ce.MIN_MARKET_CAP_ROWS) * Decimal("1000000.00")


def caps_of(member: str) -> ce.MarketCaps | ce.MarketCapsRefused:
    return parse_pr_file(make_zip(D, mcap=member), session=D).market_caps


class TestTheMarketCapIsNsesFigure:
    def test_the_real_member_read_by_name(self) -> None:
        caps = parsed("PR091226").market_caps
        assert isinstance(caps, ce.MarketCaps) and caps.session == dt.date(2026, 12, 9)
        # NSE's figure to the paisa - never issue size x close, which for
        # 20MICRONS (35,286,502 x Rs 173.00) is Rs 6,104,564,846.00.
        assert caps.values["20MICRONS"] == Decimal("6105270576.05")
        assert caps.values["MCX"] == Decimal("1057425682030.50")
        # Every series is its Kite name: trade-for-trade is SYMBOL-BE.
        assert caps.values["21STCENMGM-BE"] == Decimal("496440000.00")
        assert "21STCENMGM" not in caps.values
        assert len(caps.values) == 3256 and not caps.unpriced

    def test_the_rows_are_nses_whole_list(self) -> None:
        """They add up to NSE's own Total line, within the paisa rounding."""
        text = zipfile.ZipFile(io.BytesIO(real("PR091226"))).read("mcap09122026.csv")
        total = Decimal(text.decode("latin-1").strip().splitlines()[-1].rsplit(",", 1)[1])
        caps = parsed("PR091226").market_caps
        assert isinstance(caps, ce.MarketCaps)
        assert abs(total - sum(caps.values.values(), Decimal(0))) == Decimal("0.80")

    def test_a_file_without_mcap_refuses_the_market_caps_and_nothing_else(self) -> None:
        pr = parsed("PR300126")  # reduced to bc and bm
        assert isinstance(pr.market_caps, ce.MarketCapsRefused)
        assert "0 member(s) named mcap30012026.csv" in pr.market_caps.reason
        assert pr.meetings  # the members that are there are read

    def test_a_row_priced_at_zero_is_no_market_cap(self) -> None:
        caps = caps_of(mcap_member(D, [mcap_row(D, "ACME", "0.00"), mcap_row(D, "BETA", "5.00")]))
        assert isinstance(caps, ce.MarketCaps)
        assert "ACME" not in caps.values and caps.unpriced == ("ACME",)
        assert caps.values["BETA"] == Decimal("5.00")

    def test_a_zero_cannot_be_held_as_a_market_cap(self) -> None:
        with pytest.raises(ValueError, match="above zero"):
            ce.MarketCaps(session=D, values={"ACME": Decimal(0)})
        ce.MarketCaps(session=D, values={"ACME": Decimal("0.01")})  # control

    def test_the_domain_model_holds_no_zero_either(self) -> None:
        from pydantic import ValidationError

        from algotrader.common.models.market import InstrumentDailyStatus

        when = dt.datetime(2026, 6, 15, tzinfo=dt.UTC)
        with pytest.raises(ValidationError, match="greater than 0"):
            InstrumentDailyStatus(symbol="ACME", trade_date=when, market_cap_rs=Decimal(0))
        assert InstrumentDailyStatus(symbol="ACME", trade_date=when).market_cap_rs is None
        held = InstrumentDailyStatus(symbol="ACME", trade_date=when, market_cap_rs=Decimal("0.01"))
        assert held.market_cap_rs == Decimal("0.01")

    def test_the_values_cannot_be_changed_after_the_check(self) -> None:
        held = {"ACME": Decimal(1)}
        caps = ce.MarketCaps(session=D, values=held)
        with pytest.raises(TypeError, match="object does not support item assignment"):
            caps.values["ACME"] = Decimal(0)  # type: ignore[index]
        held["ACME"] = Decimal(0)  # nor through the caller's dict
        assert caps.values["ACME"] == 1

    def test_the_same_symbol_in_two_series_is_two_instruments(self) -> None:
        caps = caps_of(
            mcap_member(D, [mcap_row(D, "ACME", "5.00"), mcap_row(D, "ACME", "6.00", series="BE")])
        )
        assert isinstance(caps, ce.MarketCaps)
        assert (caps.values["ACME"], caps.values["ACME-BE"]) == (Decimal("5.00"), Decimal("6.00"))


def _drop_row(member: str, symbol: str) -> str:
    return "\n".join(line for line in member.split("\n") if f",{symbol}," not in line)


def _swap_totals(member: str) -> str:
    lines = member.rstrip("\n").split("\n")
    lines[-3], lines[-2] = lines[-2], lines[-3]
    return "\n".join(lines) + "\n"


class TestAnMcapMemberThatIsNotNsesIsRefusedAlone:
    """Each refuses the MARKET CAPS: the same file's actions are still read."""

    @pytest.mark.parametrize(
        ("member", "match"),
        [
            (mcap_member(D, head=MCAP_HEAD.replace("(Rs.)", "(Rs. Cr.)")), "header"),
            (mcap_member(D, [mcap_row(D, "ACME", "5.00", dated=dt.date(2026, 6, 12))]), "dated"),
            (
                mcap_member(D, [mcap_row(D, "ACME", "5.00").replace("15 JUN 2026", "15-06-2026")]),
                "is not a date",
            ),
            (mcap_member(D, [mcap_row(D, "ACME", "5.00").replace("JUN", "JNE")]), "not a date"),
            (mcap_member(D, ["15 JUN 2026,ACME,EQ"]), "has 3 fields, not 10"),
            (mcap_member(D, [mcap_row(D, "AC;ME", "5.00")]), "is not a symbol"),
            (mcap_member(D, [mcap_row(D, "ACME", "5.00", series="EQUITY")]), "is not a series"),
            (mcap_member(D, [mcap_row(D, "ACME", "5.00", series="")]), "is not a series"),
            (mcap_member(D, [mcap_row(D, "ACME", "5.00", category="Suspended")]), "Listed or"),
            (mcap_member(D, [mcap_row(D, "ACME", "5.0")]), "rupees to the paisa"),
            (mcap_member(D, [mcap_row(D, "ACME", "-5.00")]), "rupees to the paisa"),
            (mcap_member(D, [mcap_row(D, "ACME", "")]), "rupees to the paisa"),
            (mcap_member(D, [mcap_row(D, "ACME", "5e3")]), "rupees to the paisa"),
            (mcap_member(D, [mcap_row(D, "ACME", "5.00")] * 2), "prices ACME twice"),
            (mcap_member(D, fill=ce.MIN_MARKET_CAP_ROWS - 1), "fewer than 1000"),
            (_swap_totals(mcap_member(D)), "Listed, Permitted and Total"),
            # NSE's total lines carry no series; a row that does is a security.
            (
                mcap_member(D).replace(f"{'Total':<10},  ,", f"{'Total':<10},EQ,"),
                "Listed, Permitted and Total",
            ),
            # One row over the floor, so only the check named can refuse.
            (
                mcap_member(D, fill=ce.MIN_MARKET_CAP_ROWS + 1).rsplit("\n", 2)[0] + "\n",
                "Listed, Permitted and Total",
            ),
            (mcap_member(D, totals={"Listed": "1.00"}), "Listed rows add up"),
            (mcap_member(D, totals={"Permitted": "1.00"}), "Permitted rows add up"),
            (mcap_member(D, totals={"Total": "1.00"}), "Total rows add up"),
            # A row lost from the list: NSE's totals still count it.
            (
                _drop_row(
                    mcap_member(D, [mcap_row(D, "ACME", "5000.00")], fill=ce.MIN_MARKET_CAP_ROWS),
                    "ACME",
                ),
                "add up",
            ),
            ("", "header"),
        ],
        # A member is a thousand rows: name each case, not by its text.
        ids=[
            "header",
            "another-day",
            "dashed-date",
            "bad-month",
            "width",
            "symbol",
            "long-series",
            "blank-series",
            "category",
            "one-place",
            "negative",
            "blank",
            "exponent",
            "twice",
            "too-few",
            "totals-swapped",
            "trailer-series",
            "no-total-line",
            "listed-total",
            "permitted-total",
            "total",
            "dropped-row",
            "empty",
        ],
    )
    def test_refused(self, member: str, match: str) -> None:
        pr = parse_pr_file(
            make_zip(D, bc=[bc_row("ACME", "2026-06-16", "BONUS 1:1")], mcap=member), session=D
        )
        assert isinstance(pr.market_caps, ce.MarketCapsRefused)
        assert re.search(match, pr.market_caps.reason), pr.market_caps.reason
        assert [a.symbol for a in pr.actions] == ["ACME"]

    def test_the_rounding_allowed_is_a_paisa_a_row_and_no_more(self) -> None:
        """The control for the totals: 1,000 rows may differ from NSE's line
        by Rs 10.01 (a paisa a row, and one), not Rs 10.02."""
        edge = str(FILLED + Decimal("10.01"))
        held = caps_of(mcap_member(D, totals={"Listed": edge, "Total": edge}))
        assert isinstance(held, ce.MarketCaps) and len(held.values) == ce.MIN_MARKET_CAP_ROWS
        past = str(FILLED + Decimal("10.02"))
        refused = caps_of(mcap_member(D, totals={"Listed": past, "Total": past}))
        assert isinstance(refused, ce.MarketCapsRefused) and "add up" in refused.reason

    def test_the_least_rows_a_list_may_have(self) -> None:
        held = caps_of(mcap_member(D, fill=ce.MIN_MARKET_CAP_ROWS))
        assert isinstance(held, ce.MarketCaps)

    def test_a_member_named_for_another_day_is_refused(self) -> None:
        pr = parse_pr_file(
            make_zip(D, mcap=mcap_member(D), mcap_name="mcap12062026.csv"), session=D
        )
        assert isinstance(pr.market_caps, ce.MarketCapsRefused)
        assert "0 member(s) named mcap15062026.csv" in pr.market_caps.reason

    def test_a_member_past_its_bound_is_refused_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        member = mcap_member(D)
        monkeypatch.setattr(ce, "MAX_MEMBER_BYTES", len(member) - 1)
        pr = parse_pr_file(make_zip(D, mcap=member), session=D)
        assert isinstance(pr.market_caps, ce.MarketCapsRefused)
        assert "inflates past" in pr.market_caps.reason

    @pytest.mark.parametrize("damage", ["deflate", "crc"])
    def test_a_damaged_mcap_member_refuses_the_whole_file(self, damage: str) -> None:
        """Damage to one member says the zip is not whole: nothing in it is
        read. Both shapes - a stream that does not inflate (zlib.error) and
        one that inflates to the wrong bytes (BadZipFile, a CRC that fails)."""
        raw = bytearray(make_zip(D, mcap=mcap_member(D)))
        name = b"mcap15062026.csv"
        if damage == "deflate":
            info = zipfile.ZipFile(io.BytesIO(bytes(raw))).getinfo(name.decode())
            raw[info.header_offset + 30 + len(info.filename) + 40] ^= 0xFF
        else:
            # The central directory's CRC-32 (offset 16) is the one checked on read.
            entry = raw.find(b"PK\x01\x02", raw.rfind(name) - 46 - 16)
            assert raw[entry + 46 : entry + 46 + len(name)] == name
            raw[entry + 16] ^= 0xFF
        with pytest.raises(PrFileError, match="not a whole zip"):
            parse_pr_file(bytes(raw), session=D)

    @pytest.mark.parametrize("breaker", ["\n", "\r", "\u2028", "\x85"])
    def test_a_refusal_echoing_the_member_is_one_safe_line(self, breaker: str) -> None:
        row = mcap_row(D, "ACME", "5.00").replace(",ACME,", f',"AC{breaker}CRITICAL forged",', 1)
        caps = caps_of(mcap_member(D, [row]))
        assert isinstance(caps, ce.MarketCapsRefused) and "is not a symbol" in caps.reason
        assert not any(c in caps.reason for c in "\n\r\u2028\x85")


# ---------------------------------------------------------------------------
# What a trade date is owed
# ---------------------------------------------------------------------------

MASTER = frozenset(
    {"MCX", "MCX-BE", "AJMERA", "AJMERA-BE", "TVSHLTD", "WOMANCART-SM", "MITTAL", "ACME"}
)


def keys(due: ce.Due) -> set[tuple[str, str, dt.date]]:
    return {(a.tradingsymbol, a.kind.value, a.ex_date) for a in due.record}


class TestAnActionIsWrittenOnTheEveOfItsExDate:
    def test_mcx_on_the_morning_it_goes_ex_and_not_the_day_before(self) -> None:
        eve = parsed("PR010126")
        due = actions_due(eve, dt.date(2026, 1, 2), master=MASTER)
        split = [a for a in due.record if a.tradingsymbol == "MCX"]
        assert [(a.kind, a.ex_date, a.ratio) for a in split] == [
            (ActionKind.SPLIT, dt.date(2026, 1, 2), (Decimal(2), Decimal(10)))
        ]
        assert ("MCX-BE", "SPLIT", dt.date(2026, 1, 2)) in keys(due)
        # The day before its ex-date it is not owed: the history would change
        # basis while the market still traded on the old one.
        assert not [
            a
            for a in actions_due(eve, dt.date(2026, 1, 1), master=MASTER).record
            if a.tradingsymbol == "MCX"
        ]

    def test_a_revised_ex_date_comes_from_the_eve_file(self) -> None:
        """AJMERA was listed ex 15 Jan until 15 Jan became a closure."""
        before = actions_due(parsed("PR120126"), dt.date(2026, 1, 13), master=MASTER)
        assert not [a for a in before.record if a.tradingsymbol.startswith("AJMERA")]
        on = actions_due(parsed("PR130126"), dt.date(2026, 1, 14), master=MASTER)
        assert {
            ("AJMERA", "SPLIT", dt.date(2026, 1, 14)),
            ("AJMERA-BE", "SPLIT", dt.date(2026, 1, 14)),
        } <= keys(on)
        after = actions_due(parsed("PR140126"), dt.date(2026, 1, 16), master=MASTER)
        ajmera = {k for k in keys(after) if k[0].startswith("AJMERA")}
        assert ajmera == {
            ("AJMERA", "SPLIT", dt.date(2026, 1, 14)),
            ("AJMERA-BE", "SPLIT", dt.date(2026, 1, 14)),
        }
        # Control: the stale listing IS in an older file - accumulating every
        # file would have written ex 15 Jan too.
        stale = [
            a
            for a in parsed("PR120126").actions
            if a.symbol == "AJMERA" and a.ex_date == dt.date(2026, 1, 15)
        ]
        assert stale

    def test_a_preference_bonus_is_reported_never_written(self) -> None:
        due = actions_due(parsed("PR030926"), dt.date(2026, 9, 8), master=MASTER)
        assert not [a for a in due.record if a.tradingsymbol == "TVSHLTD"]
        assert [u.label for u in due.unrecorded if u.tradingsymbol == "TVSHLTD"] == [
            "PREFERENCE SHARES"
        ]
        # Control: the same file with an equity bonus is written.
        raw = make_zip(dt.date(2026, 9, 3), bc=[bc_row("TVSHLTD", "2026-09-08", "BONUS 1:1")])
        control = actions_due(
            parse_pr_file(raw, session=dt.date(2026, 9, 3)), dt.date(2026, 9, 8), master=MASTER
        )
        assert ("TVSHLTD", "BONUS", dt.date(2026, 9, 8)) in keys(control)

    def test_a_rights_issue_and_an_undated_consolidation_are_named(self) -> None:
        rights = actions_due(parsed("PR081226"), dt.date(2026, 12, 9), master=MASTER)
        assert ("WOMANCART-SM", ActionKind.UNMODELLED, "RIGHTS") in {
            (u.tradingsymbol, u.kind, u.label) for u in rights.unrecorded
        }
        undated = actions_due(parsed("PR101226"), dt.date(2026, 12, 11), master=MASTER)
        assert ("MITTAL", None, "NO EX-DATE") in {
            (u.tradingsymbol, u.ex_date, u.label) for u in undated.unrecorded
        }
        assert not [a for a in undated.record if a.tradingsymbol == "MITTAL"]

    def test_only_instruments_the_master_holds_are_owed(self) -> None:
        due = actions_due(parsed("PR010126"), dt.date(2026, 1, 2), master=frozenset({"MCX"}))
        assert {a.tradingsymbol for a in due.record} == {"MCX"}
        assert due.not_in_master > 0

    def _due(self, *rows: str) -> ce.Due:
        raw = make_zip(dt.date(2026, 1, 1), bc=list(rows))
        return actions_due(
            parse_pr_file(raw, session=dt.date(2026, 1, 1)), dt.date(2026, 1, 2), master=MASTER
        )

    def test_two_dividends_on_one_day_are_summed_and_a_repeated_row_counted_once(self) -> None:
        due = self._due(
            bc_row("ACME", "2026-01-02", "INTDIV - RS 2 PER SH"),
            bc_row("ACME", "2026-01-02", "SPLDIV - RS 3 PER SH"),
            bc_row("ACME", "2026-01-02", "SPLDIV - RS 3 PER SH"),
        )
        assert [(a.kind, a.amount) for a in due.record] == [(ActionKind.DIVIDEND, Decimal(5))]

    def test_two_ratios_for_one_day_are_refused_not_picked(self) -> None:
        due = self._due(
            bc_row("ACME", "2026-01-02", "FVSPLT FRM RS 10 TO RS 2"),
            bc_row("ACME", "2026-01-02", "FVSPLT FRM RS 10 TO RE 1"),
        )
        assert not due.record
        assert [u.label for u in due.unrecorded] == ["TWO RATIOS FOR ONE EX-DATE"]
        # Control: the same split listed twice is one split.
        same = self._due(
            bc_row("ACME", "2026-01-02", "FVSPLT FRM RS 10 TO RS 2"),
            bc_row("ACME", "2026-01-02", "FVSPLT FRM RS 10 TO RS 2"),
        )
        assert [a.ratio for a in same.record] == [(Decimal(2), Decimal(10))]

    def test_one_ratio_spelled_two_ways_is_one_row(self) -> None:
        due = self._due(
            bc_row("ACME", "2026-01-02", "FV SPLT FRM RS 10 TO 1"),
            bc_row("ACME", "2026-01-02", "FVSPLT FRM RS 10 TO RE 1"),
        )
        assert [(a.kind, a.ratio) for a in due.record] == [
            (ActionKind.SPLIT, (Decimal(1), Decimal(10)))
        ]
        assert due.unrecorded == ()

    def test_what_changes_no_basis_is_neither_written_nor_reported(self) -> None:
        """A meeting with an ex-date, and a dividend NSE lists undated: a
        dividend moves no factor, so a day nobody can name loses nothing."""
        due = self._due(
            bc_row("ACME", "2026-01-02", "ANNUAL GENERAL MEETING"),
            bc_row("MCX", "", "INTDIV - RS 2 PER SH"),
        )
        assert (due.record, due.unrecorded) == ((), ())
        # Control: dated, the same dividend is owed.
        dated = self._due(bc_row("MCX", "2026-01-02", "INTDIV - RS 2 PER SH"))
        assert [(a.kind, a.amount) for a in dated.record] == [(ActionKind.DIVIDEND, Decimal(2))]


# ---------------------------------------------------------------------------
# The earnings window
# ---------------------------------------------------------------------------

MON, TUE, WED = dt.date(2026, 12, 14), dt.date(2026, 12, 15), dt.date(2026, 12, 16)
SAT, FRI = dt.date(2026, 12, 12), dt.date(2026, 12, 11)


class TestTheEarningsWindow:
    @pytest.mark.parametrize(
        ("meeting", "trade", "before", "after", "flagged"),
        [
            (TUE, TUE, 0, 0, True),  # the meeting's own session
            (MON, TUE, 0, 1, True),  # results after Monday's close gap Tuesday
            (MON, WED, 0, 1, False),  # two sessions on: no longer
            (MON, WED, 0, 2, True),
            (SAT, MON, 0, 1, True),  # a Saturday meeting gaps the Monday
            (SAT, TUE, 0, 1, False),
            (FRI, MON, 0, 1, True),  # over the weekend, one session after
            (WED, TUE, 0, 1, False),  # a meeting tomorrow: not with before=0
            (WED, TUE, 1, 1, True),
            (WED, MON, 1, 1, False),
            (MON, TUE, 0, 0, False),
        ],
    )
    def test_truth_table(
        self, meeting: dt.date, trade: dt.date, before: int, after: int, flagged: bool
    ) -> None:
        window = EarningsWindow(before=before, after=after)
        assert in_window(meeting, trade, window, CAL) is flagged

    def test_a_meeting_in_a_year_the_calendar_lacks_is_not_asked_about_needlessly(self) -> None:
        late = dt.date(2027, 1, 18)  # ULTRACEMCO's, intimated 10 Dec 2026
        assert in_window(late, dt.date(2026, 12, 31), EarningsWindow(), CAL_2026) is False
        with pytest.raises(HolidayDataError, match="the loaded holiday list covers"):
            in_window(late, dt.date(2026, 12, 31), EarningsWindow(before=1), CAL_2026)

    @pytest.mark.parametrize(("before", "after"), [(-1, 0), (0, 6), (6, 1)])
    def test_the_window_is_bounded(self, before: int, after: int) -> None:
        with pytest.raises(ValueError, match=r"outside 0\.\.5"):
            EarningsWindow(before=before, after=after)

    def test_the_window_is_read_from_the_hard_filters(self) -> None:
        from algotrader.common.config import HardFilters

        assert EarningsWindow.from_config(HardFilters()) == EarningsWindow(before=0, after=1)
        wide = HardFilters(earnings_sessions_before=2, earnings_sessions_after=3)
        assert EarningsWindow.from_config(wide) == EarningsWindow(before=2, after=3)

    def test_every_instrument_gets_an_answer(self) -> None:
        meetings = parsed("PR010226").meetings
        master = frozenset({"ADVENTHTL", "ADVENTHTL-BE", "AKUMS", "MCX"})
        flags, symbols, unknown = earnings_flags(
            meetings, dt.date(2026, 2, 4), master=master, window=EarningsWindow(), calendar=CAL
        )
        assert set(flags) == master
        assert flags["ADVENTHTL"] and flags["ADVENTHTL-BE"]
        assert not flags["MCX"] and not flags["AKUMS"]  # AKUMS reports 13 Feb
        assert "ADVENTHTL" in symbols
        flags13, _, _ = earnings_flags(
            meetings, dt.date(2026, 2, 13), master=master, window=EarningsWindow(), calendar=CAL
        )
        assert flags13["AKUMS"] and not flags13["ADVENTHTL"]
        # A flagged company the master does not hold is named.
        assert "AHLEAST" in unknown or "AHLEAST" not in symbols

    def test_a_meeting_before_t_flags_it_and_one_long_past_does_not(self) -> None:
        """Through ``earnings_flags`` (not only ``in_window``): Friday's results
        gap Monday; a meeting three weeks back is past every window."""
        meetings = [
            BoardMeeting("ACME", FRI, "Financial Results"),
            BoardMeeting("BETA", FRI - dt.timedelta(days=21), "Financial Results"),
        ]
        flags, symbols, _ = earnings_flags(
            meetings,
            MON,
            master=frozenset({"ACME", "BETA"}),
            window=EarningsWindow(),
            calendar=CAL,
        )
        assert flags == {"ACME": True, "BETA": False} and symbols == {"ACME"}

    def test_a_meeting_that_is_not_about_results_flags_nothing(self) -> None:
        meetings = [
            BoardMeeting("ACME", TUE, "Fund Raising/Other business matters"),
            BoardMeeting("BETA", TUE, "Financial Results To consider the results"),
        ]
        flags, _, _ = earnings_flags(
            meetings,
            TUE,
            master=frozenset({"ACME", "BETA"}),
            window=EarningsWindow(),
            calendar=CAL,
        )
        assert flags == {"ACME": False, "BETA": True}


# ---------------------------------------------------------------------------
# The sync: the eve, the window, the archive
# ---------------------------------------------------------------------------


class Store:
    def __init__(self, master: frozenset[str] = MASTER) -> None:
        self.master = master
        self.actions: list[tuple[ce.DueAction, str]] = []
        self.flags: dict[dt.date, Mapping[str, bool]] = {}
        self.caps: dict[dt.date, Mapping[str, Decimal]] = {}

    async def active_symbols(self) -> frozenset[str]:
        return self.master

    async def record_actions(self, actions: Sequence[ce.DueAction], *, source: str) -> int:
        self.actions += [(a, source) for a in actions]
        return len(actions)

    async def write_earnings(self, trade_date: dt.date, flags: Mapping[str, bool]) -> int:
        self.flags[trade_date] = dict(flags)
        return len(flags)

    async def write_market_caps(self, trade_date: dt.date, caps: Mapping[str, Decimal]) -> int:
        self.caps[trade_date] = dict(caps)
        return len(caps)


class Exchange:
    """NSE's archive for the tests: a file for each day it holds one."""

    def __init__(self, files: Mapping[dt.date, bytes]) -> None:
        self.files = dict(files)
        self.asked: list[dt.date] = []

    def __call__(self, day: dt.date) -> Fetched:
        self.asked.append(day)
        if day not in self.files:
            raise PrFileMissingError(f"NSE has no PR file for {day} (HTTP 404)")
        return Fetched(body=self.files[day], last_modified=evening(day))


def sync(
    tmp_path: Path,
    fetch: Callable[[dt.date], Fetched],
    *,
    store: Store | None = None,
    offline: bool = False,
    now: dt.datetime = dt.datetime(2026, 12, 10, 12, tzinfo=dt.UTC),
) -> tuple[CorporateEventSync, Store]:
    held = store or Store()

    async def no_wait(_: float) -> None:
        return None

    return (
        CorporateEventSync(
            calendar=CAL,
            archive=PrArchive(tmp_path),
            store=held,
            window=EarningsWindow(),
            fetch=fetch,
            offline=offline,
            now=lambda: now,
            sleep=no_wait,
        ),
        held,
    )


T = dt.date(2026, 6, 16)  # a covered window; no special session in it


class TestTheSync:
    def test_a_day_with_a_complete_window_writes_both(self, tmp_path: Path) -> None:
        files = window_of(T, CAL)
        eve = CAL.previous_trading_day(T)
        files[eve] = make_zip(
            eve,
            bc=[bc_row("ACME", T.isoformat(), "BONUS 1:1")],
            bm=[bm_row("MCX", T)],
        )
        exchange = Exchange(files)
        syncer, store = sync(tmp_path, exchange)
        result = asyncio.run(syncer.sync_day(T))
        assert (result.actions, result.earnings) == (SyncOutcome.STORED, SyncOutcome.STORED)
        assert result.eve == eve and result.recorded == 1
        assert [(a.tradingsymbol, a.kind) for a, _ in store.actions] == [("ACME", ActionKind.BONUS)]
        assert store.actions[0][1] == f"nse:PR{eve:%d%m%y}"
        assert store.flags[T]["MCX"] and not store.flags[T]["ACME"]
        assert set(store.flags[T]) == MASTER
        # Every closed day was asked for once and is now recorded absent.
        closed = [d for d in exchange.asked if not CAL.is_trading_day(d)]
        assert closed and all(PrArchive(tmp_path).is_absent(d) for d in closed)
        # A re-run reads the archive alone.
        again = Exchange({})
        syncer2, _ = sync(tmp_path, again, offline=True)
        assert asyncio.run(syncer2.sync_day(T)).earnings is SyncOutcome.STORED
        assert again.asked == []

    def test_a_file_nse_wrote_on_a_closed_day_is_read(self, tmp_path: Path) -> None:
        """The Budget Sunday's file is the eve of 2 Feb, and its intimations
        are in the window."""
        trade = dt.date(2026, 2, 4)
        sunday = dt.date(2026, 2, 1)
        assert not CAL.is_trading_day(sunday)
        files = {sunday: make_zip(sunday, bm=[bm_row("ACME", trade)])}
        exchange = Exchange(files)
        syncer, _ = sync(tmp_path, exchange)
        # The window reaches 2025, so the earnings part refuses, by name; the
        # file still must be the eve of 2 Feb.
        monday = asyncio.run(syncer.sync_day(dt.date(2026, 2, 2)))
        assert monday.eve == sunday
        assert monday.actions is SyncOutcome.STORED
        assert monday.earnings is SyncOutcome.REFUSED and "does not cover" in monday.detail

    def test_the_budget_sunday_intimation_flags_its_stock(self, tmp_path: Path) -> None:
        # The latest T whose window still reaches back to 1 Feb is 12 Apr; the
        # earliest whose window the calendar covers whole is 11 Mar.
        trade = dt.date(2026, 3, 13)
        assert CAL.is_trading_day(trade)
        sunday = dt.date(2026, 2, 1)
        files = window_of(trade, CAL, {sunday: make_zip(sunday, bm=[bm_row("ACME", trade)])})
        syncer, store = sync(tmp_path, Exchange(files))
        result = asyncio.run(syncer.sync_day(trade))
        assert result.earnings is SyncOutcome.STORED
        assert store.flags[trade]["ACME"]
        # Control: without the Sunday's file the stock reads as not reporting
        # - which is why every closed day is asked for.
        files.pop(sunday)
        syncer2, store2 = sync(tmp_path / "control", Exchange(files))
        asyncio.run(syncer2.sync_day(trade))
        assert not store2.flags[trade]["ACME"]

    def test_a_missing_session_leaves_the_flag_unknown(self, tmp_path: Path) -> None:
        files = window_of(T, CAL)
        gap = CAL.previous_trading_day(CAL.previous_trading_day(T - dt.timedelta(days=20)))
        files.pop(gap)
        syncer, store = sync(tmp_path, Exchange(files))
        result = asyncio.run(syncer.sync_day(T))
        assert result.actions is SyncOutcome.STORED
        assert result.earnings is SyncOutcome.MISSING and str(gap) in result.detail
        assert T not in store.flags

    def test_a_closed_day_not_over_yet_is_not_read_as_absent(self, tmp_path: Path) -> None:
        trade = dt.date(2026, 6, 15)  # Monday; Sunday the 14th is not over at noon
        files = window_of(trade, CAL)
        syncer, _ = sync(tmp_path, Exchange(files), now=dt.datetime(2026, 6, 14, 6, tzinfo=dt.UTC))
        result = asyncio.run(syncer.sync_day(trade))
        assert result.earnings is SyncOutcome.MISSING and "not over" in result.detail
        assert not PrArchive(tmp_path).is_absent(dt.date(2026, 6, 14))

    def test_offline_needs_a_file_or_an_absence_for_every_day(self, tmp_path: Path) -> None:
        syncer, _ = sync(tmp_path, Exchange({}), offline=True)
        result = asyncio.run(syncer.sync_day(T))
        assert result.actions is SyncOutcome.MISSING and "offline" in result.detail

    def test_a_refused_file_in_the_window_refuses_the_flags(self, tmp_path: Path) -> None:
        files = window_of(T, CAL)
        bad = CAL.previous_trading_day(T - dt.timedelta(days=30))
        files[bad] = b"<html>busy</html>"
        syncer, store = sync(tmp_path, Exchange(files))
        result = asyncio.run(syncer.sync_day(T))
        assert result.earnings is SyncOutcome.REFUSED and T not in store.flags
        assert not PrArchive(tmp_path).read(bad)  # never archived

    def test_a_fetch_nse_refuses_refuses_the_day_by_name(self, tmp_path: Path) -> None:
        files = window_of(T, CAL)
        busy = CAL.previous_trading_day(T - dt.timedelta(days=30))

        def fetch(day: dt.date) -> Fetched:
            if day == busy:
                raise PrFileError(f"NSE answered HTTP 503 for the {day} PR file")
            return Exchange(files)(day)

        syncer, store = sync(tmp_path, fetch)
        result = asyncio.run(syncer.sync_day(T))
        assert result.actions is SyncOutcome.STORED
        assert result.earnings is SyncOutcome.REFUSED and "HTTP 503" in result.detail
        assert T not in store.flags and not PrArchive(tmp_path).read(busy)

    def test_a_file_written_outside_its_evening_is_refused(self, tmp_path: Path) -> None:
        eve = CAL.previous_trading_day(T)

        def morning(day: dt.date) -> Fetched:
            return Fetched(
                body=make_zip(day), last_modified=dt.datetime.combine(day, dt.time(9), tzinfo=IST)
            )

        syncer, store = sync(tmp_path, morning)
        result = asyncio.run(syncer.sync_day(T))
        assert result.actions is SyncOutcome.REFUSED and str(eve) in result.detail
        assert not store.actions

    def test_an_empty_master_and_a_closed_day(self, tmp_path: Path) -> None:
        syncer, _ = sync(tmp_path, Exchange({}), store=Store(frozenset()))
        assert asyncio.run(syncer.sync_day(T)).actions is SyncOutcome.REFUSED
        sunday = asyncio.run(syncer.sync_day(dt.date(2026, 6, 14)))
        assert sunday.actions is SyncOutcome.NOT_A_TRADING_DAY

    def test_the_log_names_twenty_unrecorded_actions_and_counts_the_rest(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        names = [f"GARBLE{i:02d}" for i in range(25)]
        eve = CAL.previous_trading_day(T)
        files = window_of(T, CAL)
        files[eve] = make_zip(eve, bc=[bc_row(n, T.isoformat(), "SOMETHING NEW") for n in names])
        syncer, _ = sync(tmp_path, Exchange(files), store=Store(frozenset(names)))
        with caplog.at_level("WARNING", logger=ce.__name__):
            result = asyncio.run(syncer.sync_day(T))
        assert len(result.unrecorded) == 25  # the result keeps every one
        named = [r for r in caplog.records if "not recorded: GARBLE" in r.getMessage()]
        assert len(named) == ce.MAX_UNRECORDED_LOGGED == 20
        assert any("and 5 more" in r.getMessage() for r in caplog.records)

    def test_on_a_monday_the_eve_is_fridays_file_when_nse_wrote_none_at_the_weekend(
        self, tmp_path: Path
    ) -> None:
        monday, friday = dt.date(2026, 6, 15), dt.date(2026, 6, 12)
        files = window_of(monday, CAL)
        files[friday] = make_zip(friday, bc=[bc_row("ACME", monday.isoformat(), "BONUS 1:1")])
        fill_archive(PrArchive(tmp_path), monday, CAL, files)  # the weekend recorded absent
        exchange = Exchange({})
        syncer, store = sync(tmp_path, exchange, offline=True)
        result = asyncio.run(syncer.sync_day(monday))
        assert result.eve == friday and result.actions is SyncOutcome.STORED
        assert [(a.tradingsymbol, a.kind, source) for a, source in store.actions] == [
            ("ACME", ActionKind.BONUS, "nse:PR120626")
        ]
        assert exchange.asked == []

    def test_results_for_a_company_the_master_lacks_are_named(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        eve = CAL.previous_trading_day(T)
        files = window_of(T, CAL)
        files[eve] = make_zip(eve, bm=[bm_row("NOSUCHCO", T), bm_row("ACME", T)])
        syncer, store = sync(tmp_path, Exchange(files))
        with caplog.at_level("WARNING", logger=ce.__name__):
            result = asyncio.run(syncer.sync_day(T))
        assert result.unknown == ("NOSUCHCO",)
        assert store.flags[T]["ACME"] and "NOSUCHCO" not in store.flags[T]
        assert any("no instrument for: NOSUCHCO" in r.getMessage() for r in caplog.records)

    def test_a_backfill_names_each_failed_part_and_reports_each_day(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        archive = PrArchive(tmp_path)
        eve = CAL.previous_trading_day(T)
        priced = make_zip(eve, mcap=mcap_member(eve, [mcap_row(eve, "ACME", "5.00")]))
        fill_archive(archive, T, CAL, window_of(T, CAL, {eve: priced}))
        archive.path(CAL.previous_trading_day(T - dt.timedelta(days=10))).unlink()
        syncer, _ = sync(tmp_path, Exchange({}), offline=True)
        seen: list[ce.CorporateEventsResult] = []
        with caplog.at_level("ERROR", logger=ce.__name__):
            report = asyncio.run(syncer.backfill(T, T, progress=seen.append))
        assert [r.trade_date for r in seen] == [T] and not report.ok
        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 1 and f"{T} (earnings): MISSING" in errors[0]
        # The market caps fail on their own, with their own reason.
        archive.keep(eve, make_zip(eve), written=evening(eve))
        caplog.clear()
        with caplog.at_level("ERROR", logger=ce.__name__):
            asyncio.run(sync(tmp_path, Exchange({}), offline=True)[0].backfill(T, T))
        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert any(f"{T} (market cap): REFUSED" in e and "mcap" in e for e in errors), errors

    def test_a_request_long_after_the_last_does_not_wait(self, tmp_path: Path) -> None:
        """Control for the pause below: it is measured, not a fixed sleep."""
        files = window_of(T, CAL)
        now = [100.0]
        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)

        def clock() -> float:
            now[0] += 5.0  # five seconds pass between any two looks at the clock
            return now[0]

        syncer = CorporateEventSync(
            calendar=CAL,
            archive=PrArchive(tmp_path),
            store=Store(),
            window=EarningsWindow(),
            fetch=Exchange(files),
            now=lambda: dt.datetime(2026, 12, 10, 12, tzinfo=dt.UTC),
            clock=clock,
            sleep=sleep,
        )
        result = asyncio.run(syncer.sync_day(T))
        assert result.fetched > 60 and slept == []

    def test_a_file_nse_rewrote_after_t_opened_is_refused_alike_online_and_offline(
        self, tmp_path: Path
    ) -> None:
        """NSE rewrote 15 Jun 2026's file at 10:27 IST on 17 Jun. Neither 16
        Jun (its eve) nor 17 Jun (in its window) may read it, 18 Jun may - and
        an offline re-run from the archive the online run left answers exactly
        the same (SIT-015: it read the archived file for every date)."""
        days = [dt.date(2026, 6, 16), dt.date(2026, 6, 17), dt.date(2026, 6, 18)]
        rewritten, late = dt.date(2026, 6, 15), dt.datetime(2026, 6, 17, 10, 27, tzinfo=IST)
        files = window_of(days[0], CAL) | window_of(days[-1], CAL)

        class Rewriting(Exchange):
            def __call__(self, day: dt.date) -> Fetched:
                got = super().__call__(day)
                return Fetched(got.body, late) if day == rewritten else got

        online, _ = sync(tmp_path, Rewriting(files))
        first = asyncio.run(online.backfill(days[0], days[-1]))
        outcomes = [(r.trade_date, r.actions, r.earnings) for r in first.results]
        assert outcomes == [
            (days[0], SyncOutcome.REFUSED, SyncOutcome.REFUSED),
            (days[1], SyncOutcome.STORED, SyncOutcome.REFUSED),
            (days[2], SyncOutcome.STORED, SyncOutcome.STORED),
        ]
        assert "written 2026-06-17 10:27 IST" in first.results[0].detail
        # Archived once, with its time, for the dates that may read it.
        assert PrArchive(tmp_path).written(rewritten) == late
        offline, _ = sync(tmp_path, Exchange({}), offline=True)
        again = asyncio.run(offline.backfill(days[0], days[-1]))
        assert [(r.trade_date, r.actions, r.earnings) for r in again.results] == outcomes

    def test_an_archived_file_with_no_written_time_is_refused(self, tmp_path: Path) -> None:
        archive = PrArchive(tmp_path)
        fill_archive(archive, T, CAL, window_of(T, CAL))
        archive.written_path(CAL.previous_trading_day(T)).unlink()
        syncer, store = sync(tmp_path, Exchange({}), offline=True)
        result = asyncio.run(syncer.sync_day(T))
        assert result.actions is SyncOutcome.REFUSED
        assert "no Last-Modified is known" in result.detail
        assert not store.actions and T not in store.flags

    def test_the_archive_keeps_when_nse_wrote_each_file(self, tmp_path: Path) -> None:
        archive = PrArchive(tmp_path)
        day = dt.date(2026, 6, 15)
        archive.keep(day, b"PK", written=dt.datetime(2026, 6, 15, 16, 40, tzinfo=IST))
        assert archive.read(day) == b"PK"
        assert archive.written(day) == dt.datetime(2026, 6, 15, 11, 10, tzinfo=dt.UTC)
        for text in ("not a time", "2026-06-15T16:40:00"):  # unreadable; no zone
            archive.written_path(day).write_text(text, encoding="utf-8")
            assert archive.written(day) is None
        with pytest.raises(ValueError, match="timezone-aware"):
            archive.keep(day, b"PK", written=dt.datetime(2026, 6, 15, 16, 40))

    def test_fetches_are_a_second_apart(self, tmp_path: Path) -> None:
        """A cold window is ~70 requests, and each starts a full second after
        the last one ENDED - a slow answer does not shorten the pause."""
        files = window_of(T, CAL)
        now = [100.0]
        slept: list[float] = []
        requests: list[dt.date] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)
            now[0] += seconds

        def fetch(day: dt.date) -> Fetched:
            requests.append(day)
            now[0] += 0.25  # each request takes a quarter of a second
            return Exchange(files)(day)

        syncer = CorporateEventSync(
            calendar=CAL,
            archive=PrArchive(tmp_path),
            store=Store(),
            window=EarningsWindow(),
            fetch=fetch,
            now=lambda: dt.datetime(2026, 12, 10, 12, tzinfo=dt.UTC),
            clock=lambda: now[0],
            sleep=sleep,
        )
        result = asyncio.run(syncer.sync_day(T))
        assert result.earnings is SyncOutcome.STORED and len(requests) > 60
        assert len(slept) == len(requests) - 1
        assert result.fetched == len(requests)  # the eve's request counted too
        assert all(s == pytest.approx(1.0) for s in slept)

    def test_an_impolite_interval_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="courtesy"):
            CorporateEventSync(
                calendar=CAL,
                archive=PrArchive(tmp_path),
                store=Store(),
                window=EarningsWindow(),
                min_interval=0.5,
            )

    def test_a_backfill_reports_each_day_and_whether_all_went_through(self, tmp_path: Path) -> None:
        files = window_of(T, CAL) | window_of(T + dt.timedelta(days=1), CAL)
        for eve in (CAL.previous_trading_day(T), T):
            files[eve] = make_zip(eve, mcap=mcap_member(eve, [mcap_row(eve, "ACME", "5.00")]))
        syncer, _ = sync(tmp_path, Exchange(files))
        report = asyncio.run(syncer.backfill(T, T + dt.timedelta(days=1)))
        assert [r.trade_date for r in report.results] == [T, T + dt.timedelta(days=1)]
        assert report.ok
        # Control: the same days with no mcap member are not all through.
        bare = window_of(T, CAL) | window_of(T + dt.timedelta(days=1), CAL)
        refused = asyncio.run(sync(tmp_path / "bare", Exchange(bare))[0].backfill(T, T))
        assert not refused.ok and refused.results[0].market_cap is SyncOutcome.REFUSED
        files.pop(CAL.previous_trading_day(T - dt.timedelta(days=10)))
        syncer2, _ = sync(tmp_path / "gap", Exchange(files))
        assert not asyncio.run(syncer2.backfill(T, T)).ok


class TestTheMarketCapOfTheTradeDate:
    """T's market caps come from T's eve file, whatever else that day."""

    EVE = CAL.previous_trading_day(T)

    def files(self, member: str | None) -> dict[dt.date, bytes]:
        return window_of(T, CAL, {self.EVE: make_zip(self.EVE, mcap=member)})

    def test_every_active_instrument_the_eve_prices_is_written(self, tmp_path: Path) -> None:
        member = mcap_member(
            self.EVE,
            [
                mcap_row(self.EVE, "ACME", "123456789.05"),
                mcap_row(self.EVE, "MCX", "1057425682030.50"),
                mcap_row(self.EVE, "NOSUCHCO", "5.00"),  # not in the master
            ],
        )
        syncer, store = sync(tmp_path, Exchange(self.files(member)))
        result = asyncio.run(syncer.sync_day(T))
        assert (result.actions, result.earnings, result.market_cap) == (SyncOutcome.STORED,) * 3
        assert store.caps[T] == {
            "ACME": Decimal("123456789.05"),
            "MCX": Decimal("1057425682030.50"),
        }
        assert result.capped == 2 and result.market_cap_detail == ""

    def test_an_instrument_nse_prices_at_zero_stays_unknown(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        member = mcap_member(
            self.EVE, [mcap_row(self.EVE, "ACME", "0.00"), mcap_row(self.EVE, "MCX", "9.00")]
        )
        syncer, store = sync(tmp_path, Exchange(self.files(member)))
        with caplog.at_level("WARNING", logger=ce.__name__):
            result = asyncio.run(syncer.sync_day(T))
        assert result.market_cap is SyncOutcome.STORED and store.caps[T] == {"MCX": Decimal(9)}
        assert any("at zero" in r.getMessage() and "ACME" in r.getMessage() for r in caplog.records)

    def test_an_eve_with_no_mcap_refuses_the_market_caps_alone(self, tmp_path: Path) -> None:
        syncer, store = sync(tmp_path, Exchange(self.files(None)))
        result = asyncio.run(syncer.sync_day(T))
        assert (result.actions, result.earnings) == (SyncOutcome.STORED, SyncOutcome.STORED)
        assert result.market_cap is SyncOutcome.REFUSED
        assert "mcap15062026.csv" in result.market_cap_detail and result.detail == ""
        assert T not in store.caps and result.capped == 0

    def test_a_list_that_prices_no_active_instrument_is_refused(self, tmp_path: Path) -> None:
        syncer, store = sync(tmp_path, Exchange(self.files(mcap_member(self.EVE))))
        result = asyncio.run(syncer.sync_day(T))
        assert result.market_cap is SyncOutcome.REFUSED and "price none" in result.market_cap_detail
        assert T not in store.caps

    def test_the_figure_is_the_eve_files_not_an_older_ones(self, tmp_path: Path) -> None:
        older = CAL.previous_trading_day(self.EVE)
        files = self.files(mcap_member(self.EVE, [mcap_row(self.EVE, "ACME", "200.00")]))
        files[older] = make_zip(older, mcap=mcap_member(older, [mcap_row(older, "ACME", "100.00")]))
        syncer, store = sync(tmp_path, Exchange(files))
        asyncio.run(syncer.sync_day(T))
        assert store.caps[T] == {"ACME": Decimal("200.00")}

    def test_on_the_morning_after_the_budget_sunday_the_sundays_figure(
        self, tmp_path: Path
    ) -> None:
        """NSE held a session on Sunday 1 Feb 2026 and wrote its file: 2 Feb
        reads that one, though its earnings window reaches 2025 and refuses."""
        friday, sunday, monday = dt.date(2026, 1, 30), dt.date(2026, 2, 1), dt.date(2026, 2, 2)
        files = {
            friday: make_zip(friday, mcap=mcap_member(friday, [mcap_row(friday, "ACME", "1.00")])),
            sunday: make_zip(sunday, mcap=mcap_member(sunday, [mcap_row(sunday, "ACME", "2.00")])),
        }
        syncer, store = sync(tmp_path, Exchange(files))
        result = asyncio.run(syncer.sync_day(monday))
        assert result.eve == sunday and result.market_cap is SyncOutcome.STORED
        assert result.earnings is SyncOutcome.REFUSED
        assert store.caps[monday] == {"ACME": Decimal("2.00")}

    def test_an_eve_that_cannot_be_read_writes_no_market_cap(self, tmp_path: Path) -> None:
        member = mcap_member(self.EVE, [mcap_row(self.EVE, "ACME", "5.00")])
        late = {self.EVE: make_zip(self.EVE, mcap=member)}

        def rewritten(day: dt.date) -> Fetched:
            # NSE rewrote the eve file after T opened (SIT-015's shape).
            return Fetched(late[day], dt.datetime.combine(T, dt.time(10, 27), tzinfo=IST))

        syncer, store = sync(tmp_path, rewritten)
        result = asyncio.run(syncer.sync_day(T))
        assert (
            result.market_cap is SyncOutcome.REFUSED and str(self.EVE) in result.market_cap_detail
        )
        assert T not in store.caps
        offline, _ = sync(tmp_path / "none", Exchange({}), offline=True)
        missing = asyncio.run(offline.sync_day(T))
        assert missing.market_cap is SyncOutcome.MISSING and "offline" in missing.market_cap_detail

    def test_no_master_and_no_session(self, tmp_path: Path) -> None:
        syncer, _ = sync(tmp_path, Exchange({}), store=Store(frozenset()))
        empty = asyncio.run(syncer.sync_day(T))
        assert (
            empty.market_cap is SyncOutcome.REFUSED and "master is empty" in empty.market_cap_detail
        )
        sunday = asyncio.run(syncer.sync_day(dt.date(2026, 6, 14)))
        assert sunday.market_cap is SyncOutcome.NOT_A_TRADING_DAY


class TestTheStoreWritesOnlyWhatIsWhole:
    def test_nothing_to_write_opens_no_transaction(self) -> None:
        def factory() -> None:
            raise AssertionError("a transaction was opened for nothing")

        store = ce.RepositoryEventStore(factory)
        assert asyncio.run(store.record_actions([], source="nse:PR010126")) == 0
        assert asyncio.run(store.write_earnings(T, {})) == 0
        assert asyncio.run(store.write_market_caps(T, {})) == 0

    def test_a_ratio_the_table_would_refuse_is_refused_before_the_write(self) -> None:
        """A split that RAISES the face value is a consolidation spelled
        wrong: building its row refuses, naming the stock on one line."""
        day = dt.date(2026, 1, 2)
        bad = ce.DueAction("ACME\nFORGED", day, ActionKind.SPLIT, (Decimal(10), Decimal(1)), None)
        with pytest.raises(ValueError, match="ACME") as caught:
            ce._row(bad, 1, "nse:PR010126")
        assert "\n" not in str(caught.value)
        # Controls: the split the right way round, and a dividend, are rows.
        good = ce.DueAction("ACME", day, ActionKind.SPLIT, (Decimal(1), Decimal(10)), None)
        row = ce._row(good, 1, "nse:PR010126")
        assert (row["ratio_from"], row["ratio_to"], row["dividend_amount"]) == (1, 10, None)
        paid = ce.DueAction("ACME", day, ActionKind.DIVIDEND, None, Decimal("2.5"))
        row = ce._row(paid, 1, "nse:PR010126")
        assert (row["ratio_from"], row["dividend_amount"]) == (None, Decimal("2.5"))


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


class _Response:
    def __init__(self, body: bytes, headers: dict[str, str], status: int = 200) -> None:
        self._body, self.headers, self.status = body, headers, status

    def read(self, limit: int = -1) -> bytes:
        return self._body if limit < 0 else self._body[:limit]

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class TestFetching:
    DAY = dt.date(2026, 12, 9)
    MODIFIED = "Wed, 09 Dec 2026 11:06:04 GMT"

    def test_the_url_and_the_written_time(self) -> None:
        seen: list[str] = []

        def opener(request: Any, timeout: float) -> _Response:
            seen.append(request.full_url)
            body = real("PR091226")
            return _Response(
                body, {"Content-Length": str(len(body)), "Last-Modified": self.MODIFIED}
            )

        got = fetch_pr_file(self.DAY, opener=opener)
        assert seen == [
            "https://nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR091226.zip"
        ]
        assert got.last_modified == dt.datetime(2026, 12, 9, 11, 6, 4, tzinfo=dt.UTC)
        ce.check_written(got.last_modified, session=self.DAY, before=dt.date(2026, 12, 10))

    def test_a_short_body_is_refused(self) -> None:
        def opener(request: Any, timeout: float) -> _Response:
            return _Response(b"PK", {"Content-Length": "657731"})

        with pytest.raises(PrFileError, match="declared"):
            fetch_pr_file(self.DAY, opener=opener)

    def test_a_404_is_missing(self) -> None:
        import urllib.error

        def opener(request: Any, timeout: float) -> _Response:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)  # type: ignore[arg-type]

        with pytest.raises(PrFileMissingError, match="NSE has no PR file"):
            fetch_pr_file(self.DAY, opener=opener)

    @pytest.mark.parametrize(
        "url",
        [
            # .invalid never resolves (RFC 2606): an origin check that let
            # these through would fail to connect, not reach anything.
            "https://example.invalid/PR091226.zip",
            "https://nsearchives.nseindia.com.evil.invalid/PR091226.zip",  # a lookalike
            "http://nsearchives.nseindia.com/PR091226.zip",  # not https
        ],
    )
    def test_only_nse_archive_is_opened(self, url: str) -> None:
        import urllib.request

        with pytest.raises(PrFileError, match="refusing to open"):
            ce._open(urllib.request.Request(url), 1.0)

    def test_the_archive_is_opened_with_the_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Control for the origin check: NSE's archive does reach urlopen."""
        import urllib.request

        seen: list[tuple[str, float]] = []

        def urlopen(request: urllib.request.Request, timeout: float) -> str:
            seen.append((request.full_url, timeout))
            return "opened"

        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        url = "https://nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR091226.zip"
        assert ce._open(urllib.request.Request(url), 7.0) == "opened"
        assert seen == [(url, 7.0)]

    def test_any_answer_but_a_whole_file_is_refused(self) -> None:
        import urllib.error

        def busy(request: Any, timeout: float) -> _Response:
            return _Response(b"", {}, status=503)

        def failing(request: Any, timeout: float) -> _Response:
            raise urllib.error.HTTPError(request.full_url, 503, "Busy", {}, None)  # type: ignore[arg-type]

        for opener in (busy, failing):
            with pytest.raises(PrFileError, match="answered HTTP 503"):
                fetch_pr_file(self.DAY, opener=opener)

    def test_a_body_past_its_bound_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ce, "MAX_FILE_BYTES", 8)

        def opener(request: Any, timeout: float) -> _Response:
            return _Response(b"PK" + b"\0" * 20, {})

        with pytest.raises(PrFileError, match="exceeds"):
            fetch_pr_file(self.DAY, opener=opener)

    @pytest.mark.parametrize(
        "header", [None, "yesterday evening", "Wed, 09 Dec 2026 11:06:04 -0000"]
    )
    def test_a_written_time_that_cannot_be_read_is_none_and_refused(
        self, header: str | None
    ) -> None:
        body = real("PR091226")

        def opener(request: Any, timeout: float) -> _Response:
            headers = {"Content-Length": str(len(body))}
            if header is not None:
                headers["Last-Modified"] = header
            return _Response(body, headers)

        got = fetch_pr_file(self.DAY, opener=opener)
        assert got.last_modified is None
        with pytest.raises(PrFileError, match="PR file refused: no Last-Modified is known"):
            ce.check_written(got.last_modified, session=self.DAY, before=self.DEC10)

    DEC10 = dt.date(2026, 12, 10)

    @pytest.mark.parametrize(
        ("session", "before", "written", "ok"),
        [
            (DAY, DEC10, dt.datetime(2026, 12, 9, 16, 40, tzinfo=IST), True),
            (DAY, DEC10, dt.datetime(2026, 12, 9, 15, 30, tzinfo=IST), False),  # at the close
            # From 7 Dec 2026 the closing auction runs to 15:40: a file written
            # at 15:38 was written while the day was still trading.
            (DAY, DEC10, dt.datetime(2026, 12, 9, 15, 38, tzinfo=IST), False),
            (DAY, DEC10, dt.datetime(2026, 12, 9, 15, 41, tzinfo=IST), True),
            # Control: in June there was no auction, and 15:31 is after the close.
            (
                dt.date(2026, 6, 15),
                dt.date(2026, 6, 16),
                dt.datetime(2026, 6, 15, 15, 31, tzinfo=IST),
                True,
            ),
            (DAY, DEC10, dt.datetime(2026, 12, 10, 9, 20, tzinfo=IST), False),  # after T opened
            (DAY, DEC10, None, False),
        ],
    )
    def test_the_written_time_must_be_that_evening(
        self, session: dt.date, before: dt.date, written: dt.datetime | None, ok: bool
    ) -> None:
        if ok:
            ce.check_written(written, session=session, before=before)
        else:
            with pytest.raises(PrFileError, match="PR file refused"):
                ce.check_written(written, session=session, before=before)


class TestTheWindowCoversEveryIntimationLead:
    def test_seventy_days(self) -> None:
        # The longest lead in 2026 was 63 days (99.9% within 55).
        assert LOOKBACK_DAYS >= 63 + 7
