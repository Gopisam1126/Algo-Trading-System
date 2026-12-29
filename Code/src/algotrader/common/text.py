"""One definition of "text that is safe to put in a log line or an audit row".

**This is the fourth time the same defect has been found**, and the reason the
rule lives in `common/` rather than beside any one of its callers:

* QA-SEC-16 — a newline in ``OrderRequest.symbol`` forged a log line.
* QA-SEC-28 — the same untrusted symbol reaching ``Trigger`` and
  ``Recommendation``, which the risk engine logs on every rejection.
* QA-SEC-30 — surveillance-restriction labels, from NSE data by way of E04.
  That fix moved the escaping to where details are *constructed*
  (``CheckOutcome``) rather than patching a third source.
* QA-SEC-38 — found in E14-S07: ``RiskDecision`` is a **second door** into the
  same ``detail`` field, and the sizer writes through it carrying a
  ``binding_constraint`` that ``CheckOutcome`` never sees.

Moving it to `common/` is the same lesson one level up. A rule that lives on
one of two constructors is a rule with a hole in it, and the hole is invisible
because the other constructor looks equally reasonable.
"""

from __future__ import annotations

import csv
import io
import unicodedata


class MalformedCsvError(ValueError):
    """Text that the ``csv`` module cannot read as CSV at all."""


def csv_rows(text: str) -> list[list[str]]:
    """Every row of ``text`` read as CSV, or :class:`MalformedCsvError`.

    ``csv`` raises ``csv.Error`` - not a ``ValueError`` - for a field over its
    128 KiB limit, which is what an unterminated quote in a real-sized file
    produces (a short one is no error: the rest of the file becomes one field,
    and the caller's width check refuses the row - QA-E04-33). A parser that
    caught only its own refusal type let a damaged or hostile file escape as a
    crash: the
    bhavcopy, the index constituents and the surveillance roster all did, each
    documented as refusing a bad file (QA-SEC-45, found in E04-S01's STRIDE
    pass). Every CSV in ``src`` is read through here
    (``tests/security/test_csv_parsing.py``), and each caller turns this into
    its own refusal.
    """
    try:
        return list(csv.reader(io.StringIO(text, newline="")))
    except csv.Error as exc:
        # csv's message names the limit or the quote, never the content.
        raise MalformedCsvError(f"not well-formed CSV ({exc})") from None


#: A detail is one line, and no longer than this.
#:
#: Enforced where the value is BUILT rather than at the log call, because the
#: log is not the only consumer — the same text reaches ``decision_log.payload``
#: — and because a rule applied at one call site has to be remembered at the
#: next one.
MAX_DETAIL = 512

#: Characters that must never survive into a line of text, by Unicode category:
#: controls (Cc) and the line and paragraph separators (Zl, Zp), which end a line;
#: format characters (Cf), which are invisible or reorder what is read around
#: them; and surrogates (Cs), which no encoder takes, so that the whole log line is
#: lost. The first version stopped at C0 and DEL (audit SEC-013, 17 Nov 2026), the
#: second at Cc, Zl and Zp (review of E17-S01, 28 Dec 2026).
_HIDDEN = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_NAMED = {0x0A: "\\n", 0x0D: "\\r", 0x09: "\\t"}


class _Escapes(dict[int, str]):
    """For ``str.translate``. Asked for a character at a time: there are 2,300 to
    escape, and finding them all first would cost every process 0.1 s."""

    def __missing__(self, code: int) -> str:
        if unicodedata.category(chr(code)) not in _HIDDEN:
            return chr(code)
        width, letter = (2, "x") if code < 0x100 else (4, "u") if code < 0x10000 else (8, "U")
        return _NAMED.get(code, f"\\{letter}{code:0{width}x}")


_ESCAPES = _Escapes()


def escape_controls(text: str) -> str:
    """Make ``text`` one line that shows all there is to it (:data:`_HIDDEN`).

    No length bound - for fields that carry their own (an AI rationale of
    2,000 characters is legitimate). Use :func:`one_safe_line` for a detail.
    """
    # Nearly every text is this, and then there is nothing to look for.
    return text if text.isprintable() else text.translate(_ESCAPES)


def one_safe_line(detail: str) -> str:
    """Escape control characters and bound the length.

    Escaping rather than rejecting: a detail is diagnostic text, not a security
    decision. Refusing to build the object would turn an accurate rejection
    reason into a generic fault and lose what an operator needs, which is a
    worse outcome than a visible ``\\n``.

    The escape is visible on purpose — an investigator should be able to see
    that a newline was attempted, not merely that the text looks odd.
    """
    escaped = escape_controls(detail)
    if len(escaped) > MAX_DETAIL:
        keep = MAX_DETAIL - 24
        escaped = f"{escaped[:keep]}... [{len(escaped) - keep} more chars]"
    return escaped
