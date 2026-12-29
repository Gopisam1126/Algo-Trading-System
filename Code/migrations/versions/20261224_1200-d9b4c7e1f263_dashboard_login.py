"""The dashboard's login tables: passkeys, sessions, the lockout, an enrolment code

Revision ID: d9b4c7e1f263
Revises: a3f9c1d7e5b2
Created: 2026-12-24 12:00:00+00:00

E17-S01. ``api-server`` signs the owner in with a WebAuthn passkey, or with a
TOTP code as the fallback, and must remember four things a restart may not
forget:

* ``dashboard_login_guard`` - one row: how many attempts have failed in a row,
  until when login is locked, and the last TOTP time step accepted. In a
  process's memory, restarting it would clear a lock. This migration writes the
  row; the application may update three of its columns and may not insert or
  delete, so it is always there.
* ``dashboard_session`` - one row per signed-in browser, holding an HMAC of its
  token and a seal, an HMAC over the row. No UPDATE, and a CHECK holds each to 12
  hours from the creation it names.
* ``dashboard_passkey`` - each credential's public key, sealed with an HMAC.
* ``dashboard_enrolment`` - the one outstanding code, minted on the host, that
  lets a signed-in browser add a passkey.

Every service connects as the same database login (``algotrader_svc``). None can
read a way in out of these tables or write a new one: that takes a key only
``api-server`` is given (``api/keyring.py``). What each can do is clear the lock
and the last time step, and put back a row that was deleted: ADR-0002, accepted
until ``api-server`` has a login of its own.

Checklist before merging this migration (EPIC01_TECHNICAL_SPEC.md section 12):

- [x] ``downgrade()`` is implemented: it drops the four tables. That signs every
      browser out and forgets every passkey, and nothing else reads them.
- [x] No TimescaleDB policy is added; none is a hypertable.
- [x] No money columns; every timestamp is timezone-aware.
- [x] No existing row is touched.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d9b4c7e1f263"
down_revision: str | None = "a3f9c1d7e5b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = (
    "dashboard_login_guard",
    "dashboard_session",
    "dashboard_passkey",
    "dashboard_enrolment",
)


def _ts() -> postgresql.TIMESTAMP:
    return postgresql.TIMESTAMP(timezone=True)


def upgrade() -> None:
    op.create_table(
        "dashboard_login_guard",
        sa.Column("id", sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column("failures", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("locked_until", _ts(), nullable=True),
        sa.Column("last_totp_step", sa.BigInteger(), nullable=True),
        sa.CheckConstraint("id = 1", name=op.f("ck_dashboard_login_guard_one_row")),
        sa.CheckConstraint(
            "failures BETWEEN 0 AND 4", name=op.f("ck_dashboard_login_guard_five_failures_lock")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dashboard_login_guard")),
    )
    op.execute("INSERT INTO dashboard_login_guard (id, failures) VALUES (1, 0)")

    op.create_table(
        "dashboard_session",
        sa.Column("token_mac", sa.LargeBinary(), nullable=False),
        sa.Column("method", sa.String(length=8), nullable=False),
        sa.Column("created_at", _ts(), nullable=False),
        sa.Column("expires_at", _ts(), nullable=False),
        sa.Column("seal", sa.LargeBinary(), nullable=False),
        sa.CheckConstraint(
            "octet_length(token_mac) = 32", name=op.f("ck_dashboard_session_token_is_a_mac")
        ),
        sa.CheckConstraint(
            "octet_length(seal) = 32", name=op.f("ck_dashboard_session_seal_is_a_mac")
        ),
        sa.CheckConstraint(
            "method IN ('passkey', 'totp')", name=op.f("ck_dashboard_session_method_known")
        ),
        sa.CheckConstraint(
            "expires_at > created_at AND expires_at <= created_at + interval '12 hours'",
            name=op.f("ck_dashboard_session_absolute_12_hours"),
        ),
        sa.PrimaryKeyConstraint("token_mac", name=op.f("pk_dashboard_session")),
    )

    op.create_table(
        "dashboard_passkey",
        sa.Column("credential_id", sa.LargeBinary(), nullable=False),
        sa.Column("public_key", sa.LargeBinary(), nullable=False),
        sa.Column("sign_count", sa.BigInteger(), nullable=False),
        sa.Column("label", sa.String(length=64), nullable=False),
        sa.Column("seal", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", _ts(), nullable=False),
        sa.Column("last_used_at", _ts(), nullable=True),
        sa.CheckConstraint(
            "octet_length(credential_id) BETWEEN 1 AND 1023",
            name=op.f("ck_dashboard_passkey_credential_id"),
        ),
        sa.CheckConstraint(
            "octet_length(public_key) BETWEEN 1 AND 2048",
            name=op.f("ck_dashboard_passkey_public_key"),
        ),
        sa.CheckConstraint("sign_count >= 0", name=op.f("ck_dashboard_passkey_sign_count")),
        sa.CheckConstraint(
            "octet_length(seal) = 32", name=op.f("ck_dashboard_passkey_seal_is_a_mac")
        ),
        sa.PrimaryKeyConstraint("credential_id", name=op.f("pk_dashboard_passkey")),
    )

    op.create_table(
        "dashboard_enrolment",
        sa.Column("id", sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column("code_mac", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", _ts(), nullable=False),
        sa.Column("expires_at", _ts(), nullable=False),
        sa.Column("attempts", sa.SmallInteger(), server_default="0", nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_dashboard_enrolment_one_row")),
        sa.CheckConstraint(
            "octet_length(code_mac) = 32", name=op.f("ck_dashboard_enrolment_code_is_a_mac")
        ),
        sa.CheckConstraint(
            "expires_at > created_at AND expires_at <= created_at + interval '10 minutes'",
            name=op.f("ck_dashboard_enrolment_ten_minutes"),
        ),
        sa.CheckConstraint(
            "attempts BETWEEN 0 AND 4", name=op.f("ck_dashboard_enrolment_five_attempts_end_it")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dashboard_enrolment")),
    )

    # Guarded, as every grant here is: a developer's throwaway database may
    # have no app role, and granting to a missing role fails the upgrade.
    # ``models.LOGIN_TABLES`` is held to what this grants by
    # tests/integration/test_schema_business_rules.py.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'algotrader_app') THEN
                GRANT SELECT, UPDATE (failures, locked_until, last_totp_step)
                    ON dashboard_login_guard TO algotrader_app;
                GRANT SELECT, INSERT, DELETE ON dashboard_session TO algotrader_app;
                GRANT SELECT, INSERT, DELETE, UPDATE (sign_count, last_used_at)
                    ON dashboard_passkey TO algotrader_app;
                GRANT SELECT, INSERT, DELETE, UPDATE (attempts)
                    ON dashboard_enrolment TO algotrader_app;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    # The grants go with the tables.
    for table in reversed(_TABLES):
        op.drop_table(table)
