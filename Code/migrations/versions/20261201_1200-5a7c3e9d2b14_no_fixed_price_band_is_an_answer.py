"""no fixed price band is an answer, not an unknown

Revision ID: 5a7c3e9d2b14
Revises: 9c2f4e6a1b70
Created: 2026-12-01 12:00:00+00:00

E04-S04, 1 Dec 2026.

NSE's price-band list gives each security a band - 2, 5, 10, 20 or 40 per
cent - or "No Band": every stock with derivatives, and since the autumn of 2026
every ETF, has no fixed circuit (565 of 3,621 securities on 30 Nov 2026). NSE gives those a
+/-10% operating range that it widens during the day. ``circuit_band_pct``
can hold a band, and NULL there means "no source has reported", which every
reader refuses. "No fixed band" is a known answer and needs a place of its
own, or the stocks a minimum-band filter should pass first - the widest of
all - read as unknown.

``has_circuit_band``: NULL until the band list reports for the day; true - the
band is in ``circuit_band_pct``; false - the security has no fixed band, and
``circuit_band_pct`` stays NULL.

Checklist before merging this migration (EPIC01_TECHNICAL_SPEC.md §12):

- [x] ``downgrade()`` is implemented: it drops the column, and no other
      column changes.
- [x] No TimescaleDB policy is added; the table is not a hypertable.
- [x] No money or timestamp columns change.
- [x] Nullable with no default: every existing row reads as unknown.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5a7c3e9d2b14"
down_revision: str | None = "9c2f4e6a1b70"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "instrument_daily_status",
        sa.Column("has_circuit_band", sa.Boolean(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("instrument_daily_status", "has_circuit_band")
