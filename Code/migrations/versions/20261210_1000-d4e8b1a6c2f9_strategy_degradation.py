"""Strategy degradation: the validated baseline, and the day's figures held honest (E12-S10).

Three changes, each to a table the degradation monitor reads or writes:

* ``strategy_validation`` gains ``win_rate`` and ``max_drawdown_r`` - with
  ``observed_sharpe``, the per-trade baseline a live strategy is judged
  against (``strategy.degradation``), each CHECKed to its domain.
* ``strategy_validation`` becomes APPEND-ONLY for the application: a gauntlet
  run is that baseline, and one the application could UPDATE or DELETE would
  let anything holding its credentials lower the bar - or erase a failed run so
  an earlier pass reads as the latest. Nothing in ``src`` ever updated a run.
* ...and a run is RECORDED only while its strategy is VALIDATING, the one
  state the gauntlet runs in (trigger ``strategy_validation_while_validating``,
  for every writer). Append-only alone left INSERT: the monitor and the
  lifecycle read the LATEST run, so a newer, weaker run added to a live
  strategy would have lowered its baseline as surely as an UPDATE
  (QA-SEC-51). The strategy's row is read FOR SHARE, so a run cannot land
  after a concurrent move out of VALIDATING has committed.
* ``strategy_performance`` refuses a row whose wins exceed its trades, or a
  negative count.

Revision ID: d4e8b1a6c2f9
Revises: f3b7c2d9e8a1
Create Date: 2026-12-10 10:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4e8b1a6c2f9"
down_revision: str | None = "f3b7c2d9e8a1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_WHILE_VALIDATING_SQL = """
        CREATE FUNCTION strategy_validation_while_validating() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            current_state text;
        BEGIN
            SELECT state INTO current_state FROM strategy
            WHERE id = NEW.strategy_id FOR SHARE;
            IF current_state IS DISTINCT FROM 'VALIDATING' THEN
                RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = format(
                    'a validation run is recorded only while its strategy is VALIDATING; '
                    || 'strategy %s is %s (E12-S10)',
                    NEW.strategy_id, coalesce(current_state, 'not registered'));
            END IF;
            RETURN NEW;
        END $$
"""


def upgrade() -> None:
    op.add_column("strategy_validation", sa.Column("win_rate", sa.Numeric(5, 4), nullable=True))
    op.add_column(
        "strategy_validation", sa.Column("max_drawdown_r", sa.Numeric(8, 4), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_strategy_validation_win_rate_is_a_share"),
        "strategy_validation",
        "win_rate IS NULL OR (win_rate >= 0 AND win_rate <= 1)",
    )
    op.create_check_constraint(
        op.f("ck_strategy_validation_drawdown_r_non_negative"),
        "strategy_validation",
        "max_drawdown_r IS NULL OR max_drawdown_r >= 0",
    )
    op.execute("REVOKE UPDATE, DELETE ON strategy_validation FROM algotrader_app")
    op.execute(_WHILE_VALIDATING_SQL)
    op.execute(
        "CREATE TRIGGER strategy_validation_while_validating BEFORE INSERT "
        "ON strategy_validation FOR EACH ROW EXECUTE FUNCTION "
        "strategy_validation_while_validating()"
    )

    op.create_check_constraint(
        op.f("ck_strategy_performance_trades_non_negative"),
        "strategy_performance",
        "trades >= 0",
    )
    op.create_check_constraint(
        op.f("ck_strategy_performance_wins_within_trades"),
        "strategy_performance",
        "wins >= 0 AND wins <= trades",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_strategy_performance_wins_within_trades"), "strategy_performance", type_="check"
    )
    op.drop_constraint(
        op.f("ck_strategy_performance_trades_non_negative"), "strategy_performance", type_="check"
    )
    op.execute("DROP TRIGGER strategy_validation_while_validating ON strategy_validation")
    op.execute("DROP FUNCTION strategy_validation_while_validating()")
    op.execute("GRANT UPDATE, DELETE ON strategy_validation TO algotrader_app")
    op.drop_constraint(
        op.f("ck_strategy_validation_drawdown_r_non_negative"), "strategy_validation", type_="check"
    )
    op.drop_constraint(
        op.f("ck_strategy_validation_win_rate_is_a_share"), "strategy_validation", type_="check"
    )
    op.drop_column("strategy_validation", "max_drawdown_r")
    op.drop_column("strategy_validation", "win_rate")
