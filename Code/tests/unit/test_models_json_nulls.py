"""Every JSONB column stores a Python ``None`` as SQL NULL (E11-S01).

SQLAlchemy's JSONB writes ``None`` as the JSON value ``null`` unless the type
says ``none_as_null``. To the database that value IS NOT NULL: a pre-market
checkpoint with no output broke its own table's "output exactly when
COMPLETED" constraint (found by the integration test, not the unit tests,
whose stand-in store mapped None to None); an ``IS NULL`` query would miss
such a row; and a NOT NULL column would accept ``None`` silently. One type,
``models.JsonValue``, for every JSONB column - held here, so a column added
next year cannot slip back to the default.
"""

from __future__ import annotations

from sqlalchemy.dialects.postgresql import JSONB

from algotrader.common.db.base import Base
from algotrader.common.db.models import JsonValue


def _jsonb_columns() -> list[tuple[str, object]]:
    return [
        (f"{table.name}.{column.name}", column.type)
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if isinstance(column.type, JSONB)
    ]


def test_there_are_jsonb_columns_to_check() -> None:
    """The control: the check below is not vacuous."""
    names = [name for name, _ in _jsonb_columns()]
    assert "premarket_checkpoint.output" in names and "plan_candidate.score_breakdown" in names
    assert len(names) >= 13


def test_every_jsonb_column_stores_none_as_null() -> None:
    wrong = [name for name, kind in _jsonb_columns() if not getattr(kind, "none_as_null", False)]
    assert not wrong, f"these JSONB columns store None as JSON null: {wrong}"


def test_the_shared_type_says_so() -> None:
    assert isinstance(JsonValue, JSONB) and JsonValue.none_as_null is True
