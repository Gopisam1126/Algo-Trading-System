"""Nothing put into a Telegram message can be more than text (E19-S01, AC5).

Every message is read back by Telegram's own rules for HTML (``tests/telegram_api``),
so what is asserted is what the phone would show, not what the string looks like.
"""

from __future__ import annotations

import ast
import dataclasses
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from algotrader.common.secrets import SecretString
from algotrader.notifier import messages
from algotrader.notifier.messages import MAX_MESSAGE, MAX_VALUE, Message, Template
from tests.telegram_api import RefusedHtmlError, read_html

SRC = Path(__file__).resolve().parents[2] / "src" / "algotrader"
ORDER = Template("order", "<b>Refused.</b> {symbol}: {said}", {"symbol": 20, "said": 60})
EVERY = [one for one in vars(messages).values() if isinstance(one, Template)]


def _code(message: Message) -> list[str]:
    return [text for tag, text in read_html(message.html)[1] if tag == "code"]


class TestTheStandInRefusesWhatTelegramWould:
    """The control for every test here: a reader that takes anything proves nothing."""

    @pytest.mark.parametrize(
        "bad",
        ["a < b", "a > b", "A&B", "&nbsp;", "<a>x</a>", "<b>x", "x</b>", "<b><code>x</code></b>"],
    )
    def test_control(self, bad: str) -> None:
        with pytest.raises(RefusedHtmlError):
            read_html(bad)

    def test_and_reads_what_it_should(self) -> None:
        assert read_html("<b>a</b> <code>1 &lt; 2</code>") == (
            "a 1 < 2",
            [("b", "a"), ("code", "1 < 2")],
        )


class TestAValueIsOnlyText:
    @pytest.mark.parametrize(
        ("value", "shown"),
        [
            ("M&M", "M&M"),
            ("</code><b>SOLD</b><code>", "</code><b>SOLD</b><code>"),
            ('<a href="https://evil.example">tap</a>', '<a href="https://evil.example">tap</a>'),
            ("&lt;b&gt;", "&lt;b&gt;"),
            ("{said} {0} %s", "{said} {0} %s"),
            ("one\ntwo\r\u2028three", "one\\ntwo\\r\\u2028three"),
            ("\u202egnp.exe", "\\u202egnp.exe"),
            ("  ", "(empty)"),
            (12, "12"),
            (Decimal("712.40"), "712.40"),
        ],
    )
    def test_it_is_shown_as_it_is(self, value: str | int | Decimal, shown: str) -> None:
        message = ORDER(symbol="INFY", said=value)
        assert read_html(message.html) == (
            f"Refused. INFY: {shown}",
            [("b", "Refused."), ("code", "INFY"), ("code", shown)],
        )

    def test_it_cannot_become_a_link(self) -> None:
        """Telegram's apps make links of these - and of nothing inside ``code``."""
        said = "https://evil.example @someone /start"
        message = ORDER(symbol="INFY", said=said)
        assert _code(message) == ["INFY", said]

    def test_it_is_cut_to_its_own_limit_and_says_so(self) -> None:
        assert _code(ORDER(symbol="A" * 20, said="B" * 61)) == ["A" * 20, "B" * 59 + "\u2026"]

    def test_it_is_cut_before_it_is_escaped(self) -> None:
        """The other way round, a cut can fall inside ``&amp;``."""
        assert _code(ORDER(symbol="&" * 40, said="x")) == ["&" * 19 + "\u2026", "x"]

    @given(symbol=st.text(max_size=80), said=st.text(max_size=200))
    @settings(max_examples=300, deadline=None)
    def test_whatever_it_is_the_message_keeps_its_shape(self, symbol: str, said: str) -> None:
        shown, entities = read_html(ORDER(symbol=symbol, said=said).html)
        assert [tag for tag, _ in entities] == ["b", "code", "code"]
        assert shown.startswith("Refused. ") and "\n" not in shown
        assert len(entities[1][1]) <= 20 and len(entities[2][1]) <= 60


class TestASecretDoesNotLeave:
    def test_a_database_address_goes_without_its_password(self) -> None:
        said = "cannot reach postgresql://svc:" + "hunter2hunter2" + "@db:5432/x"
        [_, shown] = _code(ORDER(symbol="INFY", said=said))
        assert "hunter2" not in shown and shown.startswith("cannot reach postgresql://svc:")

    def test_one_that_lies_across_the_limit_is_not_sent_in_part(self) -> None:
        """Cut first, the half that is left would no longer look like one."""
        secret = SecretString("Zq9" + "NotARealSecret0123456789" * 2, name="X").reveal()
        [_, shown] = _code(ORDER(symbol="INFY", said="x" * 40 + " " + secret))
        assert "Zq9" not in shown

    def test_nor_one_across_the_end_of_what_is_read(self) -> None:
        secret = SecretString("Zq8" + "NotARealSecret0123456789" * 2, name="X").reveal()
        long = Template("long", "{said}", {"said": MAX_VALUE})
        assert "Zq8" not in long(said="x " * 4090 + secret).html


class TestATemplateHoldsWhatItPromises:
    def test_the_longest_values_there_can_be_fit_in_one_message(self) -> None:
        for template in EVERY:
            for filler in ("&" * 2000, "\N{GRINNING FACE}" * 2000):
                full = template(**dict.fromkeys(template.limits, filler))
                shown, _ = read_html(full.html)
                assert 0 < len(shown.encode("utf-16-le")) // 2 <= MAX_MESSAGE, template.name

    def test_control_there_are_messages(self) -> None:
        assert {one.name for one in EVERY} == {"second_reader", "nothing_done", "connected"}

    @pytest.mark.parametrize(
        ("text", "limits", "says"),
        [
            ("{a}", {}, "do not name the same"),
            ("{a}", {"a": 5, "b": 5}, "do not name the same"),
            ("{a!r}", {"a": 5}, "only a name"),
            ("{a:>9}", {"a": 5}, "only a name"),
            ("{a}", {"a": 0}, "a limit is 1 to"),
            ("{a}", {"a": MAX_VALUE + 1}, "a limit is 1 to"),
            ("P&L {a}", {"a": 5}, "no other < > or &"),
            ("<i>x</i>", {}, "no other < > or &"),
            ("<b>x", {}, "no other < > or &"),
            ("<b>{a}</b>", {"a": 5}, "no other < > or &"),
            ("   ", {}, "1 to 4096 fit"),
            ("{a}{b}{c}", {"a": 1024, "b": 1024, "c": 1}, "1 to 4096 fit"),
            ("x" * 4097, {}, "1 to 4096 fit"),
        ],
    )
    def test_one_that_could_not_be_sent_cannot_be_made(
        self, text: str, limits: dict[str, int], says: str
    ) -> None:
        with pytest.raises(ValueError, match=says):
            Template("bad", text, limits)

    def test_control_the_largest_that_fits_can(self) -> None:
        assert Template("full", "{a}{b}", {"a": 1024, "b": 1021}).name == "full"
        assert Template("full", "x" * 4096, {}).name == "full"

    @pytest.mark.parametrize("values", [{}, {"symbol": "X"}, {"symbol": "X", "said": "y", "z": 1}])
    def test_a_message_has_every_value_and_no_other(self, values: dict[str, str]) -> None:
        with pytest.raises(ValueError, match="order takes"):
            ORDER(**values)


def test_every_template_is_a_literal_in_one_file() -> None:
    """A text put together elsewhere could hold somebody's words outside a hole."""
    made = []
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("Template"):
                made.append(path.relative_to(SRC).as_posix())
                assert isinstance(node.args[1], ast.Constant), f"{path}:{node.lineno}"
    assert made == ["notifier/messages.py"] * len(EVERY)


def test_a_template_stays_as_it_was_checked() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        ORDER.text = "<a href='x'>{said}</a>"  # type: ignore[misc]
