"""Pinned hash vectors: a digest that is stored is a format (E22-S11, 17 Dec 2026).

Three digests are written to Postgres and compared later: the audit chain's row
hash (the chain verifier recomputes it), the broker idempotency key (the order
gateway queries by it rather than retrying - "query, never retry") and a
strategy's content hash (the trial registry refuses a document whose hash is
already registered). Every earlier test compared a digest with another computed
by the same code in the same process. That proves determinism within one run and
nothing more: a change to the encoding, or a dependence on per-process hash
randomisation, would pass them all - and then no stored row would verify, no
order could be found by its key, and a REJECTED strategy could re-enter
validation under its new hash.

So the digests are pinned to literals, computed once from the code as it stood
on 17 Dec 2026, and a fresh interpreter under three PYTHONHASHSEED values must
give the same answers. A failing vector means stored data stops matching: change
a literal only together with a migration, or a recorded decision that old rows
are re-derived.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import uuid
from decimal import Decimal

import pytest

from algotrader.common.audit import compute_row_hash
from algotrader.common.calendar import IST
from algotrader.common.enums import OrderIntent, Side
from algotrader.execution.gateway import client_order_id
from algotrader.strategy import primitives  # noqa: F401 - populates REGISTRY
from algotrader.strategy.dsl import load_strategy_yaml

CID = uuid.UUID("12345678-1234-5678-1234-567812345678")
TRADE_DATE = dt.date(2026, 12, 17)
ROW = {
    "prev_hash": "0" * 64,
    "seq": 7,
    "correlation_id": CID,
    "stage": "risk",
    "outcome": "APPROVED",
    "payload": {
        "symbol": "INFY",
        "quantity": 10,
        "price": Decimal("1500.05"),
        "checks": ["a", "b"],
    },
}
#: The behavioural content of the seed strategy (config/strategies/orb_classic.yaml
#: on 17 Dec 2026), frozen here so an edit to the seed is not a format change.
#: The hypothesis prose is shortened: the content hash excludes it by design.
DOCUMENT = """\
id: orb_classic
name: "Opening Range Breakout - Classic"
version: 1
origin: BUILTIN_SEED
created_at: 2026-08-04T00:00:00Z
created_by: user
hypothesis:
  mechanism: >
    The first 15 minutes of the Indian session establish a reference range as
    overnight order imbalance clears; a decisive break on expanding volume
    signals one side has been absorbed, which tends to continue.
  why_it_should_persist: >
    Genuine intraday auction structure and the concentration of institutional
    participation in the first hour, not a pricing error arbitrage would close.
  expected_failure_mode: >
    Rangebound, low-conviction days where the range breaks both ways, and gap
    days where the range is unusually wide.
applicability:
  regimes: [TRENDING, HIGH_VOL, RISK_ON]
  timeframe: 5m
  min_price: 100
direction: LONG
entry:
  all_of:
    - primitive: price_breaks_level
      params:
        level: opening_range_high
        direction: above
        buffer_pct: 0.05
    - primitive: volume_ratio_above
      params:
        window: 20
        threshold: 1.5
    - primitive: timeframe_agreement_at_least
      params:
        count: 2
        of: "15m,1h"
    - primitive: range_pct_between
      params:
        source: opening_range
        min_pct: 0.5
        max_pct: 2.5
    - primitive: index_not_opposing
      params:
        index: NIFTY
        tolerance_pct: 0.3
    - primitive: bars_until_squareoff_above
      params:
        bars: 12
    - primitive: no_material_news
      params:
        lookback_hours: 12
exit:
  stop:
    primitive: atr_stop
    params:
      multiplier: 1.5
      period: 14
  time:
    primitive: squareoff_deadline
constraints:
  max_entries_per_day: 1
  entry_window: ["09:30", "11:00"]
  min_bars_since_open: 3
"""

VECTORS = {
    "row": "e22f2eaf7b16a1cf58373a0221b989e86611ac4f1d6f62b783f1fad0725cfa9f",
    "coid0": "26a4d9448ccf19b8d30efd0234aeef91",
    "coid1": "6d3c7de5926405bbd414c5cccd7a9f2f",
    "doc": "fbef793ea1b51f826fab1e847da19cdde72320bf936a1b5baa589b89182924ed",
}


def _digests() -> dict[str, str]:
    return {
        "row": compute_row_hash(ts=dt.datetime(2026, 12, 17, 4, 0, tzinfo=dt.UTC), **ROW),  # type: ignore[arg-type]
        "coid0": client_order_id(
            correlation_id=CID,
            symbol="INFY",
            side=Side.SELL,
            intent=OrderIntent.SQUAREOFF,
            trade_date=TRADE_DATE,
        ),
        "coid1": client_order_id(
            correlation_id=CID,
            symbol="INFY",
            side=Side.SELL,
            intent=OrderIntent.SQUAREOFF,
            trade_date=TRADE_DATE,
            attempt=1,
        ),
        "doc": load_strategy_yaml(DOCUMENT).content_hash(),
    }


@pytest.mark.parametrize("name", sorted(VECTORS))
def test_each_stored_digest_matches_its_pinned_vector(name: str) -> None:
    assert _digests()[name] == VECTORS[name]


def test_the_row_hash_is_the_documented_encoding() -> None:
    """Derived independently from the format compute_row_hash documents:
    ``AUDITv2|`` then each field as ``<length>:<text>``, sha256 of the UTF-8."""
    fields = [
        "0" * 64,
        "7",
        "2026-12-17T04:00:00+00:00",
        str(CID),
        "risk",
        "APPROVED",
        '{"checks":["a","b"],"price":"1500.05","quantity":10,"symbol":"INFY"}',
    ]
    material = "AUDITv2|" + "".join(f"{len(f)}:{f}" for f in fields)
    assert hashlib.sha256(material.encode("utf-8")).hexdigest() == VECTORS["row"]


def test_the_same_instant_hashes_the_same_in_any_timezone() -> None:
    """A row hashed on a machine in IST verifies on one in UTC."""
    in_ist = compute_row_hash(ts=dt.datetime(2026, 12, 17, 9, 30, tzinfo=IST), **ROW)  # type: ignore[arg-type]
    assert in_ist == VECTORS["row"]


def test_the_control_each_vector_moves_with_its_input() -> None:
    """A vector that ignored its inputs would match forever and pin nothing."""
    other_row = compute_row_hash(
        ts=dt.datetime(2026, 12, 17, 4, 0, tzinfo=dt.UTC),
        **{**ROW, "seq": 8},  # type: ignore[arg-type]
    )
    other_key = client_order_id(
        correlation_id=CID,
        symbol="INFY",
        side=Side.BUY,
        intent=OrderIntent.SQUAREOFF,
        trade_date=TRADE_DATE,
    )
    other_doc = load_strategy_yaml(DOCUMENT.replace("multiplier: 1.5", "multiplier: 2.0"))
    assert other_row != VECTORS["row"]
    assert other_key != VECTORS["coid0"]
    assert other_doc.content_hash() != VECTORS["doc"]


_IN_A_FRESH_PROCESS = """
import json, sys
sys.path.insert(0, sys.argv[1])
from test_hash_vectors import _digests
print(json.dumps(_digests()))
"""

_SET_ORDER = "print(list({'PROD', 'QA', 'DEV', 'INFY', 'TCS', 'RELIANCE', 'NIFTY', 'SBIN'}))"


def _run(code: str, seed: str, *args: str) -> str:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    result = subprocess.run(
        [sys.executable, "-c", code, *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
        timeout=120,
    )
    return result.stdout.strip()


@pytest.mark.parametrize("seed", ["0", "1", "4242"])
def test_a_fresh_interpreter_under_any_hash_seed_agrees(seed: str) -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    assert json.loads(_run(_IN_A_FRESH_PROCESS, seed, here)) == VECTORS


def test_the_control_the_seeds_really_reorder_hashing() -> None:
    """Without this the seed test could pass because the seed changed nothing."""
    orders = {_run(_SET_ORDER, seed) for seed in ("0", "1", "4242")}
    assert len(orders) > 1
