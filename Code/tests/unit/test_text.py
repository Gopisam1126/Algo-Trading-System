"""What becomes of text that would not look like what it is (E17-S01, QA-SEC-16 and on)."""

from __future__ import annotations

import logging
import sys
import unicodedata

import pytest

from algotrader.common.text import escape_controls, one_safe_line

#: Cannot be seen, or changes what the reader sees around it.
HIDDEN = {"Cc", "Cf", "Cs", "Zl", "Zp"}


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("a\nb\r\tc", "a\\nb\\r\\tc"),
        ("\x1b[31m\x7f\x85", "\\x1b[31m\\x7f\\x85"),
        ("a\u2028b\u2029c", "a\\u2028b\\u2029c"),
        ("ad\u200bmin", "ad\\u200bmin"),  # zero-width space
        ("\u202etxt.exe", "\\u202etxt.exe"),  # what follows reads right to left
        ("\ufeffx\u00ad", "\\ufeffx\\xad"),  # a byte order mark, a soft hyphen
        ("\U000e0041", "\\U000e0041"),  # a tag character: text only a program reads
        ("\ud800x\udfff", "\\ud800x\\udfff"),  # halves of a pair: no encoder takes them
    ],
)
def test_what_cannot_be_seen_is_shown(raw: str, shown: str) -> None:
    assert escape_controls(raw) == shown
    assert one_safe_line(raw) == shown


def test_every_character_there_is() -> None:
    """Not a list that somebody has to remember to extend."""
    everything = "".join(map(chr, range(sys.maxunicode + 1)))
    hidden = {c for c in everything if unicodedata.category(c) in HIDDEN}
    assert len(hidden) > 2_000, "control"
    escaped = escape_controls(everything)
    assert not hidden & set(escaped)
    assert set(everything) - hidden <= set(escaped), "and nothing else is touched"


@pytest.mark.parametrize("text", ["RELIANCE 2,950.50", "\u20b9 1,000", "\u0939\u093f\u0928", "a b"])
def test_control_text_that_can_be_read_stays_as_it_is(text: str) -> None:
    assert escape_controls(text) == text


def test_a_lone_surrogate_does_not_cost_the_log_line() -> None:
    """The handler could not encode it: the line was lost and a traceback printed."""
    record = logging.LogRecord("x", 30, "f", 1, "%s", (one_safe_line("\ud800"),), None)
    record.getMessage().encode("utf-8")
