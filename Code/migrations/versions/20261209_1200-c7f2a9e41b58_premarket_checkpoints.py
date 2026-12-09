"""premarket_run and premarket_checkpoint: the pre-market pipeline resumes, never restarts

Revision ID: c7f2a9e41b58
Revises: e1c4a7b2d903
Create Date: 2026-12-09 12:00:00

E11-S01. LOW_LEVEL_ARCHITECTURE.md 5.5: "each stage writes its output to
premarket_checkpoint keyed by (trade_date, stage_name)", so a job that dies at
08:50 resumes at the stage it died in instead of recomputing three hours of
work with 25 minutes to the open. Nothing stored a stage's output, and nothing
recorded whether a day's run finished.

``premarket_run`` is one row per trade date: RUNNING while a run holds the
day, then COMPLETE (every stage completed) or DEGRADED (a stage did not, and
``reason`` names it). ``premarket_checkpoint`` is one row per stage of that
day: its status, its output (JSONB, present exactly when COMPLETED), the digest
of the inputs it was computed from, how many times it was started, and why it
did not complete.

The constraints make the inconsistent states unstorable: a COMPLETED stage
without an output or an input digest, an output on a stage that did not
complete, a finished run without a finish time, a DEGRADED day without a
reason. Both tables are the services' to write and correct (MUTABLE): an
operator forcing a stage to re-run deletes its row.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c7f2a9e41b58"
down_revision: str | None = "e1c4a7b2d903"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("premarket_run", "premarket_checkpoint")


def upgrade() -> None:
    op.create_table(
        "premarket_run",
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("started_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("finished_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("hard_stop_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("reason", sa.Text(), server_default="", nullable=False),
        sa.CheckConstraint(
            "status IN ('RUNNING', 'COMPLETE', 'DEGRADED')",
            name=op.f("ck_premarket_run_status_known"),
        ),
        sa.CheckConstraint("attempts >= 1", name=op.f("ck_premarket_run_attempted")),
        sa.CheckConstraint(
            "(status = 'RUNNING') = (finished_at IS NULL)",
            name=op.f("ck_premarket_run_finished_when_ended"),
        ),
        sa.CheckConstraint(
            "status <> 'DEGRADED' OR reason <> ''",
            name=op.f("ck_premarket_run_degraded_says_why"),
        ),
        sa.PrimaryKeyConstraint("trade_date", name=op.f("pk_premarket_run")),
    )
    op.create_table(
        "premarket_checkpoint",
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("output", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("inputs_digest", sa.String(length=64), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("started_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("finished_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("deadline_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("detail", sa.Text(), server_default="", nullable=False),
        sa.CheckConstraint(
            "status IN ('RUNNING', 'COMPLETED', 'FAILED', 'OVERRAN', 'SKIPPED')",
            name=op.f("ck_premarket_checkpoint_status_known"),
        ),
        sa.CheckConstraint(
            "stage ~ '^[a-z][a-z0-9_]{0,31}$'", name=op.f("ck_premarket_checkpoint_stage_name")
        ),
        sa.CheckConstraint(
            "(status = 'COMPLETED') = (output IS NOT NULL)",
            name=op.f("ck_premarket_checkpoint_output_iff_completed"),
        ),
        sa.CheckConstraint(
            "status <> 'COMPLETED' OR inputs_digest ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_premarket_checkpoint_completed_has_digest"),
        ),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_premarket_checkpoint_attempts")),
        sa.CheckConstraint(
            "status = 'SKIPPED' OR (attempts >= 1 AND started_at IS NOT NULL)",
            name=op.f("ck_premarket_checkpoint_ran_was_started"),
        ),
        sa.CheckConstraint(
            "(status = 'RUNNING') = (finished_at IS NULL)",
            name=op.f("ck_premarket_checkpoint_finished_when_ended"),
        ),
        sa.ForeignKeyConstraint(
            ["trade_date"],
            ["premarket_run.trade_date"],
            name=op.f("fk_premarket_checkpoint_trade_date_premarket_run"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("trade_date", "stage", name=op.f("pk_premarket_checkpoint")),
    )
    # Guarded, as every grant here is: a developer's throwaway database may
    # have no app role, and granting to a missing role fails the upgrade.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'algotrader_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON premarket_run TO algotrader_app;
                GRANT SELECT, INSERT, UPDATE, DELETE ON premarket_checkpoint TO algotrader_app;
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
                REVOKE ALL ON premarket_checkpoint FROM algotrader_app;
                REVOKE ALL ON premarket_run FROM algotrader_app;
            END IF;
        END
        $$;
        """
    )
    op.drop_table("premarket_checkpoint")
    op.drop_table("premarket_run")
