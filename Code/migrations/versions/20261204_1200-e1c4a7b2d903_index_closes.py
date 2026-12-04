"""index_close: NSE's daily all-indices file, one row per index per session

Revision ID: e1c4a7b2d903
Revises: 5a7c3e9d2b14
Create Date: 2026-12-04 12:00:00

E06-S07. Relative strength measures a stock against its sector's NSE index and
the sector against the Nifty 50; nothing stored an index's history. NSE writes
every index's values for a session to one file
(``content/indices/ind_close_all_DDMMYYYY.csv``) - 144 indices on 1 Jan 2026,
169 on 1 Dec - and this table holds them, keyed by NSE's index name and the
session. Open, high and low are NULL where NSE publishes "-"; the close is
always there, and is zero only for a points index that stands alone (the
Nifty50 Dividend Points restarts from 0.0 each 1 April - SIT-013, found by the
SIT dry run before this revision left DEV, which is why it was amended in
place: no database outside a test had applied it). A plain table: ~170 rows a
session.

The services' role reads, writes and corrects it (the sync command runs as
``algotrader_svc``) - a MUTABLE table (``models.MUTABLE_TABLES``), as ``ohlcv``
is: corrected market data, not a record of what the system did. Withholding
DELETE alone would protect little while UPDATE can rewrite any value.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e1c4a7b2d903"
down_revision: str | None = "5a7c3e9d2b14"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "index_close",
        sa.Column("index_name", sa.String(length=80), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("open", sa.Numeric(precision=18, scale=4), nullable=True),
        sa.Column("high", sa.Numeric(precision=18, scale=4), nullable=True),
        sa.Column("low", sa.Numeric(precision=18, scale=4), nullable=True),
        sa.Column("close", sa.Numeric(precision=18, scale=4), nullable=False),
        sa.Column(
            "fetched_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("close >= 0", name=op.f("ck_index_close_close_non_negative")),
        sa.CheckConstraint(
            "close > 0 OR (open IS NULL AND high IS NULL AND low IS NULL)",
            name=op.f("ck_index_close_zero_close_is_close_only"),
        ),
        sa.CheckConstraint(
            "(open IS NULL OR open > 0) AND (high IS NULL OR high > 0) AND (low IS NULL OR low > 0)",
            name=op.f("ck_index_close_values_positive"),
        ),
        sa.CheckConstraint(
            "high IS NULL OR low IS NULL OR high >= low",
            name=op.f("ck_index_close_range_coherent"),
        ),
        sa.PrimaryKeyConstraint("index_name", "trade_date", name=op.f("pk_index_close")),
    )
    # Guarded, as every grant here is: a developer's throwaway database may
    # have no app role, and granting to a missing role fails the upgrade.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'algotrader_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON index_close TO algotrader_app;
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
                REVOKE ALL ON index_close FROM algotrader_app;
            END IF;
        END
        $$;
        """
    )
    op.drop_table("index_close")
