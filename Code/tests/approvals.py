"""The one path to a strategy's state in the database, for tests that need one.

Since audit RSK-007 (17 Nov 2026) a strategy reaches ACTIVE or DEGRADED only
with a ``strategy_approval`` row written by ``algotrader_approver`` for its
exact document while it was AWAITING_APPROVAL. Setting ``approved_by`` by hand
no longer counts - the trigger refuses it - so a test that wants a live
strategy walks the real path, here, rather than each one inventing its own.

Since E12-S02 (9 Dec 2026) the database also refuses every change of state that
is not one of STRATEGY_ENGINE 4's transitions, and every change carries its
reason (``state_reason``, recorded in ``strategy_state_change``). A test that
needs a strategy in PAPER walks it there - DRAFT, VALIDATING, SHADOW, PAPER -
through :func:`walk`; six test files used to jump straight to it.
"""

from __future__ import annotations

import psycopg

from algotrader.common.roles import APPROVER_ROLE

#: Run before DELETE FROM strategy: an approval and a state change reference it.
WIPE_APPROVALS = "DELETE FROM strategy_approval"
WIPE_STATE_CHANGES = "DELETE FROM strategy_state_change"

#: STRATEGY_ENGINE 4's forward path.
PATH = ("DRAFT", "VALIDATING", "SHADOW", "PAPER", "AWAITING_APPROVAL", "ACTIVE")


def move(conn: psycopg.Connection, strategy_id: str, state: str, reason: str = "test") -> None:
    """One change of state, with its reason - refused by the database unless
    it is one of STRATEGY_ENGINE 4's transitions."""
    conn.execute(
        "UPDATE strategy SET state = %s, state_reason = %s WHERE id = %s",
        (state, reason, strategy_id),
    )


def _state(conn: psycopg.Connection, strategy_id: str) -> str:
    row = conn.execute("SELECT state FROM strategy WHERE id = %s", (strategy_id,)).fetchone()
    assert row is not None, f"no strategy {strategy_id}"
    return str(row[0])


def _route(current: str, target: str) -> list[str]:
    if current == target:
        return []
    if target in ("QUARANTINED", "RETIRED"):
        return [target]
    if target == "REJECTED":
        return [*_route(current, "VALIDATING"), "REJECTED"]
    if target == "DEGRADED":
        return [*_route(current, "ACTIVE"), "DEGRADED"]
    if current == "DEGRADED" and target == "ACTIVE":
        return ["ACTIVE"]
    if current in PATH and target in PATH and PATH.index(current) < PATH.index(target):
        return list(PATH[PATH.index(current) + 1 : PATH.index(target) + 1])
    raise AssertionError(f"no path from {current} to {target} (STRATEGY_ENGINE 4)")


def walk(
    conn: psycopg.Connection, strategy_id: str, target: str, *, approved_by: str = "operator"
) -> None:
    """Move ``strategy_id`` along the legal path to ``target``, approving it
    as the approver role on the way to ACTIVE. ``conn`` is an OWNER
    connection (the approval needs ``SET ROLE``)."""
    for state in _route(_state(conn, strategy_id), target):
        if state == "ACTIVE" and _state(conn, strategy_id) == "AWAITING_APPROVAL":
            _approve_here(conn, strategy_id, approved_by)
        move(conn, strategy_id, state, f"walked to {target}")


def _approve_here(conn: psycopg.Connection, strategy_id: str, approved_by: str) -> None:
    conn.execute(f"SET ROLE {APPROVER_ROLE}")
    try:
        conn.execute(
            "INSERT INTO strategy_approval (strategy_id, dsl_hash, approved_by) "
            "SELECT id, dsl_hash, %s FROM strategy WHERE id = %s "
            "ON CONFLICT (strategy_id) DO NOTHING",
            (approved_by, strategy_id),
        )
    finally:
        conn.execute("RESET ROLE")


def approve(conn: psycopg.Connection, strategy_id: str, *, approved_by: str = "operator") -> None:
    """Approve ``strategy_id``'s current document as the approver role.

    Walks it to AWAITING_APPROVAL first (approval is refused in any other
    state). ``conn`` is an OWNER connection; the role is set and reset here.
    The caller then moves the strategy to ACTIVE or DEGRADED.
    """
    walk(conn, strategy_id, "AWAITING_APPROVAL")
    _approve_here(conn, strategy_id, approved_by)


def make_live(conn: psycopg.Connection, strategy_id: str, state: str = "ACTIVE") -> None:
    """Approve, then move to ``state`` (ACTIVE or DEGRADED)."""
    walk(conn, strategy_id, state)
