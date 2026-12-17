"""A download that fails half-way is a refusal, never a crash (QA-E04-12).

``urlopen`` wraps a failure to CONNECT in ``URLError``; a failure while READING
the body - a timeout, a reset, a short chunked read - arrives as a bare
``OSError`` or ``http.client.HTTPException``, which none of the premarket
fetchers caught. Each escaped as a raw exception: the sync crashed with a
traceback instead of reporting the day REFUSED, and a backfill stopped at that
day. It failed closed (nothing was written), so it cost a report, not money -
but it was one defect in every fetcher, so this test holds all of them, the way
``test_csv_parsing.py`` holds every parser (QA-SEC-45).
"""

from __future__ import annotations

import ast
import datetime as dt
import http.client
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar, Final

import pytest

from algotrader.premarket import (
    bhavcopy,
    cas,
    corporate_events,
    fno_ban,
    index_closes,
    price_bands,
    surveillance,
    universe,
)

DAY = dt.date(2026, 11, 26)
PREMARKET = Path(__file__).resolve().parents[2] / "src" / "algotrader" / "premarket"

#: Each fetcher, the arguments it is called with (beside ``opener``), and the
#: refusal type it owns.
FETCHERS: dict[str, tuple[Callable[..., object], tuple[object, ...], type[ValueError]]] = {
    "bhavcopy": (bhavcopy.fetch_bhavcopy, (DAY,), bhavcopy.BhavcopyError),
    "roster": (surveillance.fetch_roster, (DAY,), surveillance.RosterError),
    "index": (universe.fetch_index_file, ("nifty50",), universe.UniverseSourceError),
    "ban list": (fno_ban.fetch_ban_list, (DAY,), fno_ban.BanListError),
    "security master": (cas.fetch_master, (DAY,), cas.MasterError),
    "price-band list": (price_bands.fetch_band_list, (DAY,), price_bands.BandListError),
    "index closes": (index_closes.fetch_index_closes, (DAY,), index_closes.IndexCloseError),
    "PR file": (corporate_events.fetch_pr_file, (DAY,), corporate_events.PrFileError),
}

#: A ``fetch_*`` that opens nothing itself: it reaches the network only through
#: the fetcher named, which is held above.
DELEGATES: Final = {
    "universe.fetch_constituents": "universe.fetch_index_file",
}

FAILURES = [
    TimeoutError("timed out"),
    ConnectionResetError(10054, "An existing connection was forcibly closed"),
    http.client.IncompleteRead(b"partial", 100),
    http.client.RemoteDisconnected("Remote end closed connection without response"),
]


class _FailingRead:
    status = 200
    headers: ClassVar[dict[str, str]] = {
        "Last-Modified": "Thu, 26 Nov 2026 13:56:04 GMT",
        "Content-Length": "100",
    }

    def __init__(self, failure: BaseException) -> None:
        self._failure = failure

    def read(self, limit: int = -1) -> bytes:
        raise self._failure

    def __enter__(self) -> _FailingRead:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


@pytest.mark.parametrize("name", sorted(FETCHERS))
@pytest.mark.parametrize("failure", FAILURES, ids=lambda f: type(f).__name__)
def test_a_failure_while_reading_is_the_fetchers_own_refusal(
    name: str, failure: BaseException
) -> None:
    fetch, args, refusal = FETCHERS[name]
    with pytest.raises(refusal, match="could not be fetched") as caught:
        fetch(*args, opener=lambda request, timeout: _FailingRead(failure))
    # Named, so an operator can tell a timeout from a reset; the cause kept.
    assert type(failure).__name__ in str(caught.value)
    assert caught.value.__cause__ is failure


@pytest.mark.parametrize("name", sorted(FETCHERS))
def test_control_a_body_that_reads_is_not_refused_as_unfetchable(name: str) -> None:
    """The control: the same opener with a body that reads. Each fetcher may
    still refuse it on its own grounds (it is not a real file), but never as
    'could not be fetched'."""

    class _Reads(_FailingRead):
        def read(self, limit: int = -1) -> bytes:
            return b"x" * 100

    fetch, args, refusal = FETCHERS[name]
    try:
        fetch(*args, opener=lambda request, timeout: _Reads(TimeoutError()))
    except refusal as exc:
        refused = str(exc)  # its own grounds are allowed
    else:
        refused = ""  # not refused at all is the plainest pass
    assert "could not be fetched" not in refused


def _defined_fetchers() -> set[str]:
    found: set[str] = set()
    for path in sorted(PREMARKET.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found |= {
            f"{path.stem}.{node.name}"
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name.startswith("fetch_")
        }
    return found


def test_every_premarket_fetcher_is_held_here() -> None:
    """A new fetcher is in FETCHERS or this fails. The list was kept by hand
    and checked in one direction only - the shape of KEYS-001, where two key
    builders slipped past the test meant to enumerate them (E06-S07)."""
    held = {f"{fn.__module__.rsplit('.', 1)[-1]}.{fn.__name__}" for fn, _a, _r in FETCHERS.values()}
    defined = _defined_fetchers()
    assert held <= defined, f"FETCHERS names what premarket does not define: {held - defined}"
    unheld = defined - held - set(DELEGATES)
    assert not unheld, f"hold each fetcher to the refusal rule in FETCHERS: {sorted(unheld)}"
    assert set(DELEGATES.values()) <= held


def test_a_delegate_opens_nothing_itself() -> None:
    """The exemption is earned: a delegate's body names no opener and no
    urlopen - it is handed a fetcher, which is held."""
    for delegate in DELEGATES:
        module, name = delegate.split(".")
        tree = ast.parse((PREMARKET / f"{module}.py").read_text(encoding="utf-8"))
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
        names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        attrs = {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
        assert not ({"opener", "_open", "urlopen"} & (names | attrs)), delegate
