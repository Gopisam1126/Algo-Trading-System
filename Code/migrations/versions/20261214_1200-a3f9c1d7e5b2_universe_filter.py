"""universe_filter: the hard filters' verdict per stock per trade date

Revision ID: a3f9c1d7e5b2
Revises: b8d5e2f4a9c1
Create Date: 2026-12-14 12:00:00

E07-S02. "The exclusion reason for any symbol is queryable": one row per
base-universe stock per trade date, naming every hard filter it failed
(``excluded_by``, the ``universe.hard_filters`` keys, in the filters' order)
with a reason each (``reasons``, parallel), and the filters not yet applied
(``pending``: the spread, until the pre-open). A stock is in the day's
universe exactly when both are empty. The words are the ten filters' and
nothing else - a CHECK, so a misspelt filter cannot be stored as a reason no
query finds.

A MUTABLE table (``models.MUTABLE_TABLES``): the day's rows are replaced when
the filters run again - a changed configuration, then the pre-open's spread -
and ``decided_at`` is the database's clock. ~200-500 rows a day.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a3f9c1d7e5b2"
down_revision: str | None = "b8d5e2f4a9c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: As of this revision - a migration is history, so it does not import the
#: model's list (which a test holds to the filters).
_FILTERS = (
    "exclude_t2t",
    "exclude_asm_gsm",
    "exclude_fno_ban",
    "exclude_earnings_today",
    "min_circuit_band_pct",
    "min_market_cap_cr",
    "min_price",
    "min_avg_volume_20d",
    "min_avg_daily_range_pct",
    "max_spread_pct",
)
_ARRAY = "ARRAY[" + ", ".join(f"'{n}'" for n in _FILTERS) + "]::varchar[]"


def upgrade() -> None:
    op.create_table(
        "universe_filter",
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("symbol_id", sa.Integer(), nullable=False),
        sa.Column("excluded_by", postgresql.ARRAY(sa.String(length=32)), nullable=False),
        sa.Column("reasons", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("pending", postgresql.ARRAY(sa.String(length=32)), nullable=False),
        sa.Column(
            "decided_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            f"excluded_by <@ {_ARRAY}", name=op.f("ck_universe_filter_excluded_by_known")
        ),
        sa.CheckConstraint(f"pending <@ {_ARRAY}", name=op.f("ck_universe_filter_pending_known")),
        sa.CheckConstraint(
            "cardinality(reasons) = cardinality(excluded_by)",
            name=op.f("ck_universe_filter_a_reason_each"),
        ),
        sa.CheckConstraint(
            "NOT (excluded_by && pending)", name=op.f("ck_universe_filter_excluded_or_pending")
        ),
        sa.CheckConstraint(
            "array_position(reasons, NULL) IS NULL AND array_position(reasons, '') IS NULL",
            name=op.f("ck_universe_filter_reasons_said"),
        ),
        sa.ForeignKeyConstraint(
            ["symbol_id"],
            ["instruments.id"],
            name=op.f("fk_universe_filter_symbol_id_instruments"),
        ),
        sa.PrimaryKeyConstraint("trade_date", "symbol_id", name=op.f("pk_universe_filter")),
    )
    # Guarded, as every grant here is: a developer's throwaway database may
    # have no app role, and granting to a missing role fails the upgrade.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'algotrader_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON universe_filter TO algotrader_app;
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
                REVOKE ALL ON universe_filter FROM algotrader_app;
            END IF;
        END
        $$;
        """
    )
    op.drop_table("universe_filter")
