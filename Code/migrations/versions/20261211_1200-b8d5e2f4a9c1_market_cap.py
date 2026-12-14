"""market capitalisation, per instrument per trade date

Revision ID: b8d5e2f4a9c1
Revises: d4e8b1a6c2f9
Created: 2026-12-11 12:00:00+00:00

E04-S12, 11 Dec 2026.

``universe.hard_filters.min_market_cap_cr`` (default Rs 5,000 crore) had
nothing to filter on. NSE publishes each security's market capitalisation in
the ``mcap`` member of its daily PR file, in rupees to the paisa; the
corporate-events sync writes it for trade date T from the last PR file NSE
wrote before T opened, as it writes T's corporate actions.

``market_cap_rs``: NSE's figure, in RUPEES - the unit is in the name because
the filter's floor is in crores (10^7 rupees), and a reader that mixed them up
would pass or refuse the whole universe with no error. NULL until the sync
writes it, and for any instrument NSE's list does not price - unknown, which
the filter refuses. The CHECK refuses zero and below: zero is not a market
capitalisation, and a 0 read as one would fail every floor silently.

NUMERIC(18, 2): two places as NSE writes them; the largest company is about
Rs 2 x 10^13 and the whole market about Rs 5 x 10^14 (Dec 2026), well inside
10^16. ``Money`` (14, 4) stops at 10^10.

Checklist before merging this migration (EPIC01_TECHNICAL_SPEC.md §12):

- [x] ``downgrade()`` is implemented: it drops the constraint and the column,
      and no other column changes.
- [x] No TimescaleDB policy is added; the table is not a hypertable.
- [x] No existing money or timestamp column changes.
- [x] Nullable with no default: every existing row reads as unknown.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b8d5e2f4a9c1"
down_revision: str | None = "d4e8b1a6c2f9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "instrument_daily_status",
        sa.Column("market_cap_rs", sa.Numeric(18, 2), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_instrument_daily_status_market_cap_positive"),
        "instrument_daily_status",
        "market_cap_rs IS NULL OR market_cap_rs > 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_instrument_daily_status_market_cap_positive"),
        "instrument_daily_status",
        type_="check",
    )
    op.drop_column("instrument_daily_status", "market_cap_rs")
