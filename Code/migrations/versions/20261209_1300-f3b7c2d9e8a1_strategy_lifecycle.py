"""strategy lifecycle: only STRATEGY_ENGINE 4's transitions, each recorded with why

Revision ID: f3b7c2d9e8a1
Revises: c7f2a9e41b58
Create Date: 2026-12-09 13:00:00

E12-S02. Since RSK-007 (7f3e9b2c4d10) the database refuses ACTIVE or DEGRADED
without a human approval of the exact document - and nothing else about a
strategy's state: the application role could move a DRAFT straight to PAPER,
bring a REJECTED strategy back to SHADOW, or revive a RETIRED one, and no
record said who moved what, when, or why.

1. ``strategy_state_transition`` (BEFORE INSERT OR UPDATE ON strategy), for
   every writer, the owner included:
   - a strategy is born DRAFT;
   - a change of state is one of STRATEGY_ENGINE.md 4's transitions, or it is
     refused - REJECTED and RETIRED lead nowhere, QUARANTINED only to RETIRED;
   - a change carries its reason in ``state_reason``, set in the same UPDATE,
     or it is refused; the trigger consumes it (sets it back to NULL), so a
     reason is never reused for the next change;
   - ``state_changed_at`` is the database's clock, not the writer's;
   - the change is written to ``strategy_state_change`` in the same statement:
     it is recorded exactly when it happens.
   The trigger fires after ``strategy_live_needs_approval`` (triggers fire in
   name order), so a refused approval records nothing.
2. ``strategy_state_change``: APPEND-ONLY (the application may add and read,
   never alter or delete) - from, to, why, when, and who: the role the writer
   acted as and the login it connected with.
3. ``state_reason`` joins the lifecycle columns the application may update.

``strategy/lifecycle.py`` holds the same transitions in Python, with each
transition's gate; ``tests/integration/test_strategy_lifecycle_db.py`` holds
the two tables of transitions equal on all 100 pairs.

Checklist (EPIC01_TECHNICAL_SPEC.md 12): downgrade drops what upgrade made;
no TimescaleDB policy; one timestamp column, timezone-aware; existing rows -
every strategy a deployment holds was registered DRAFT and nothing has moved
one (E12-S02 is what moves them), so no row breaks the new rules.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f3b7c2d9e8a1"
down_revision: str | None = "c7f2a9e41b58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: STRATEGY_ENGINE.md 4: the forward path, quarantine from anything alive,
#: retirement from anything alive, QUARANTINED only to RETIRED.
_LEGAL = (
    ("DRAFT", "VALIDATING"),
    ("VALIDATING", "SHADOW"),
    ("VALIDATING", "REJECTED"),
    ("SHADOW", "PAPER"),
    ("PAPER", "AWAITING_APPROVAL"),
    ("AWAITING_APPROVAL", "ACTIVE"),
    ("ACTIVE", "DEGRADED"),
    ("DEGRADED", "ACTIVE"),
    *[
        (state, exit_)
        for state in (
            "DRAFT",
            "VALIDATING",
            "SHADOW",
            "PAPER",
            "AWAITING_APPROVAL",
            "ACTIVE",
            "DEGRADED",
        )
        for exit_ in ("QUARANTINED", "RETIRED")
    ],
    ("QUARANTINED", "RETIRED"),
)


#: The trigger; ``__LEGAL__`` becomes the checked list of pairs above.
_TRANSITION_SQL = """
        CREATE FUNCTION strategy_state_transition() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.state <> 'DRAFT' THEN
                    RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = format(
                        'strategy %s is born DRAFT, not %s (STRATEGY_ENGINE 4)',
                        NEW.id, NEW.state);
                END IF;
                NEW.state_reason := NULL;
                RETURN NEW;
            END IF;
            IF NEW.state IS NOT DISTINCT FROM OLD.state THEN
                NEW.state_reason := NULL;  -- a reason rides with a change, or not at all
                RETURN NEW;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM (VALUES __LEGAL__) AS legal(from_state, to_state)
                WHERE legal.from_state = OLD.state AND legal.to_state = NEW.state
            ) THEN
                RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = format(
                    'strategy %s cannot go from %s to %s (STRATEGY_ENGINE 4)',
                    NEW.id, OLD.state, NEW.state);
            END IF;
            IF NEW.state_reason IS NULL OR btrim(NEW.state_reason) = '' THEN
                RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = format(
                    'strategy %s: a change of state (%s to %s) says why - set state_reason '
                    || 'in the same UPDATE', NEW.id, OLD.state, NEW.state);
            END IF;
            INSERT INTO strategy_state_change
                (strategy_id, dsl_hash, from_state, to_state, reason, changed_as, changed_login)
            VALUES
                (NEW.id, NEW.dsl_hash, OLD.state, NEW.state, NEW.state_reason,
                 current_user, session_user);
            NEW.state_changed_at := now();
            NEW.state_reason := NULL;
            RETURN NEW;
        END
        $$;
"""


def upgrade() -> None:
    op.add_column("strategy", sa.Column("state_reason", sa.Text(), nullable=True))
    op.create_table(
        "strategy_state_change",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("strategy_id", sa.String(length=64), nullable=False),
        sa.Column("dsl_hash", sa.String(length=64), nullable=False),
        sa.Column("from_state", sa.String(length=24), nullable=False),
        sa.Column("to_state", sa.String(length=24), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "changed_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("changed_as", sa.String(length=64), nullable=False),
        sa.Column("changed_login", sa.String(length=64), nullable=False),
        sa.CheckConstraint("reason <> ''", name=op.f("ck_strategy_state_change_says_why")),
        sa.CheckConstraint(
            "from_state <> to_state", name=op.f("ck_strategy_state_change_is_a_change")
        ),
        sa.ForeignKeyConstraint(
            ["strategy_id"],
            ["strategy.id"],
            name=op.f("fk_strategy_state_change_strategy_id_strategy"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_strategy_state_change")),
    )
    op.create_index(
        "ix_strategy_state_change_strategy",
        "strategy_state_change",
        ["strategy_id", "changed_at"],
    )
    # Interpolated below: every value is a state's bare name, checked here, so
    # nothing but [A-Z_] can reach the SQL (and the integration test holds the
    # table this builds equal to strategy/lifecycle.py's, pair by pair).
    if not all(re.fullmatch(r"[A-Z_]+", s) for pair in _LEGAL for s in pair):
        raise RuntimeError("a lifecycle state is not a bare name")
    legal = ", ".join(f"('{a}', '{b}')" for a, b in _LEGAL)
    op.execute(_TRANSITION_SQL.replace("__LEGAL__", legal))
    op.execute(
        "CREATE TRIGGER strategy_state_transition BEFORE INSERT OR UPDATE ON strategy "
        "FOR EACH ROW EXECUTE FUNCTION strategy_state_transition()"
    )
    # Guarded, as every grant here is: a throwaway database may have no app role.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'algotrader_app') THEN
                GRANT UPDATE (state_reason) ON strategy TO algotrader_app;
                GRANT SELECT, INSERT ON strategy_state_change TO algotrader_app;
                -- ON ALL SEQUENCES (4e29d1c6d892) covered only the sequences of its day.
                GRANT USAGE, SELECT ON SEQUENCE strategy_state_change_id_seq TO algotrader_app;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'algotrader_app') THEN
                REVOKE ALL ON SEQUENCE strategy_state_change_id_seq FROM algotrader_app;
                REVOKE ALL ON strategy_state_change FROM algotrader_app;
                REVOKE UPDATE (state_reason) ON strategy FROM algotrader_app;
            END IF;
        END
        $$;
        """
    )
    op.execute("DROP TRIGGER strategy_state_transition ON strategy")
    op.execute("DROP FUNCTION strategy_state_transition()")
    op.drop_index("ix_strategy_state_change_strategy", table_name="strategy_state_change")
    op.drop_table("strategy_state_change")
    op.drop_column("strategy", "state_reason")
