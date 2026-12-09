"""JSON as JSONB will hand it back.

A value written to a JSONB column does not always come back as it went in:
PostgreSQL stores a number as ``numeric``, which spells some floats
differently, and rejects what JSON has no word for. Anything that compares what
it wrote with what it reads - the audit chain re-hashes what the database
returns (audit NR-008); the pre-market pipeline digests every checkpoint it
reuses (E11-S01) - must first put a value in the form JSONB returns, or a
round trip it did nothing to reads as a change. Defined once, here.
"""

from __future__ import annotations

import math
from typing import Any, Final

__all__ = ["FLOAT_SPELLED_WITH_EXPONENT", "JsonbError", "as_jsonb_returns"]

#: At and above this magnitude Python spells a float with an exponent
#: (``1e+16``) while PostgreSQL's ``numeric`` - which is what JSONB stores a
#: number as - spells it as an integer (``10000000000000000``), which
#: ``json.loads`` then reads back as an ``int``. Every float this large is
#: integral, so it is written as the int it equals and both sides agree.
FLOAT_SPELLED_WITH_EXPONENT: Final = 1e16


class JsonbError(ValueError):
    """A value JSONB could not hold, or would hold ambiguously."""


def as_jsonb_returns(value: Any, path: str = "value") -> Any:
    """``value`` as JSONB will hand it back.

    - **Non-string keys are refused.** ``json.dumps`` coerces them, so
      ``{1: "a"}`` and ``{"1": "a"}`` serialise identically - two values, one
      spelling - and ``{1: "a", "1": "b"}`` emits a duplicate key.
    - **Non-finite floats are refused.** ``json.dumps`` writes ``NaN`` and
      ``Infinity``, which are not JSON; JSONB rejects them.
    - **Two floats are respelled**: ``-0.0`` (``numeric`` has no negative
      zero, so it comes back ``0.0``) and anything at or above
      :data:`FLOAT_SPELLED_WITH_EXPONENT`. Both are respelled as the value they
      equal, so nothing is lost.

    Tuples become lists, as JSON makes them. Anything else is returned as it
    is, for the caller's serialiser to accept or refuse."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise JsonbError(
                    f"{path} contains a non-string key {key!r} ({type(key).__name__}). "
                    f"JSON coerces it to a string, so {{1: 'a'}} and {{'1': 'a'}} would "
                    f"be written identically"
                )
            out[key] = as_jsonb_returns(item, f"{path}.{key}")
        return out
    if isinstance(value, (list, tuple)):
        return [as_jsonb_returns(item, f"{path}[{i}]") for i, item in enumerate(value)]
    if isinstance(value, float) and not isinstance(value, bool):
        if not math.isfinite(value):
            raise JsonbError(
                f"{path} is {value!r}: JSON has no non-finite numbers and JSONB refuses them"
            )
        if value == 0.0:
            return 0.0  # -0.0 included: numeric has no negative zero
        if abs(value) >= FLOAT_SPELLED_WITH_EXPONENT:
            return int(value)
    return value
