"""SQLAlchemy models — the schema, and where the business rules are enforced.

Read `EPIC01_TECHNICAL_SPEC.md §3` alongside this file. Every `CHECK`,
`UNIQUE` and `NOT NULL` below traces to a numbered business rule (BR-n), and
the rule is cited on the constraint. They are in the database rather than only
in application code because application code can be bypassed by a migration, a
manual fix, or a bug — and the database is the last line.

**Two things here are load-bearing and easy to undo by accident:**

1. ``stop_price`` on ``positions`` is ``NOT NULL`` (BR-1). A position without a
   protective stop is the single most expensive failure this system can have.
   Nothing may create one, ever, including a hand-written UPDATE.
2. The two partial unique indexes on ``positions`` are what make slot
   discipline a guarantee rather than a hope. The Redis lock is the fast path;
   these are the enforcement.

**Enum columns.** Small, stable, safety-critical vocabularies (side, direction,
timeframe, product) are `Enum(..., native_enum=False)`, which renders as
VARCHAR plus a CHECK constraint — an invalid value becomes impossible rather
than merely improbable. Larger and more volatile vocabularies (order status,
reject reason) are plain strings, so that adding a value does not force a
migration. That split is deliberate; see §2.3 F.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from enum import Enum as PyEnum
from typing import Any

import sqlalchemy as sa
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from algotrader.common.db.base import Base
from algotrader.common.db.types import (
    AdjFactor,
    Charge,
    MarketCapRs,
    Money,
    Pct5,
    Pct6,
    Pnl,
    Prob,
    Stat,
    Ts,
)
from algotrader.common.enums import (
    CorporateActionType,
    Direction,
    Exchange,
    OrderIntent,
    OrderType,
    PositionStatus,
    Product,
    Side,
    StrategyState,
    SurveillanceCategory,
    Timeframe,
)

#: JSONB payloads. Concrete type arguments so mypy can check callers; the
#: contents are validated by Pydantic at the repository boundary, never here.
#: A JSONB column is a schema escape hatch, and the only thing keeping it
#: honest is that nothing reads it without parsing it into a model first.
JsonDict = dict[str, Any]

#: The type of every JSONB column: a Python ``None`` is SQL NULL. SQLAlchemy's
#: JSONB otherwise stores ``None`` as the JSON value ``null``, which IS NOT NULL to
#: the database: a checkpoint with no output broke the table's own "output
#: exactly when COMPLETED" constraint, a ``WHERE ... IS NULL`` query (outcomes
#: not yet evaluated) would miss such a row, and a NOT NULL column would accept
#: ``None`` silently - ``score_breakdown=None`` stored as 'null' - instead of
#: refusing it (E11-S01). ``tests/unit/test_models_json_nulls.py`` holds every
#: JSONB column to it.
JsonValue = JSONB(none_as_null=True)


def _enum(py_enum: type[PyEnum], name: str) -> Enum:
    """A VARCHAR column constrained to the enum's *values*.

    ``values_callable`` matters: without it SQLAlchemy stores member *names*
    (``SELL``) rather than *values* (``SELL``) — identical for most of these
    enums but not for :class:`SystemMode`, whose values are lowercase. Being
    explicit means the column always holds exactly what ``.value`` returns,
    which is what every other layer round-trips.

    ``length`` adds deliberate headroom. By default SQLAlchemy sizes the VARCHAR
    to the longest member, which for :class:`Side` is exactly 4 characters. A
    bad value then trips *length truncation* before it reaches the CHECK, and
    the error you get is ``value too long for type character varying(4)`` —
    which says nothing about which column or what was expected. With headroom
    the CHECK fires instead and names the constraint. Same rejection either way;
    one of them is debuggable at 09:20 on a trading morning.

    ``create_constraint=True`` is REQUIRED and is the whole point of this
    helper. SQLAlchemy changed the default to **False** in 1.4, so
    ``Enum(native_enum=False)`` on its own produces a plain VARCHAR with *no
    validation whatsoever* — the column will happily accept ``'SIDEWAYS'`` as a
    side. Before the headroom above was added, the length limit had been acting
    as the only guard by accident; widening the column removed it and let an
    invalid value straight in. The test asserting that an invalid side is
    rejected is what caught that.
    """
    values = [str(member.value) for member in py_enum]
    return Enum(
        py_enum,
        name=name,
        native_enum=False,
        create_constraint=True,
        validate_strings=True,
        values_callable=lambda e: [m.value for m in e],
        length=max(len(v) for v in values) + 16,
    )


# ---------------------------------------------------------------------------
# Reference & instrument data
# ---------------------------------------------------------------------------


class Instrument(Base):
    """The symbol master, refreshed daily from the broker.

    Plain table: small, and queried by id. This is the only table that maps a
    ticker string to the integer ``symbol_id`` every other table uses; see
    §2.3 E for why that translation is centralised in one repository.
    """

    __tablename__ = "instruments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tradingsymbol: Mapped[str] = mapped_column(String(64), nullable=False)
    exchange: Mapped[str] = mapped_column(_enum(Exchange, "exchange_enum"), nullable=False)
    broker_token: Mapped[str] = mapped_column(String(32), nullable=False)
    isin: Mapped[str | None] = mapped_column(String(12))
    name: Mapped[str | None] = mapped_column(String(128))
    lot_size: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    tick_size: Mapped[Decimal] = mapped_column(Money, nullable=False)
    sector: Mapped[str | None] = mapped_column(String(64))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    first_seen: Mapped[dt.date] = mapped_column(
        Date, nullable=False, server_default=func.current_date()
    )
    last_seen: Mapped[dt.date] = mapped_column(
        Date, nullable=False, server_default=func.current_date()
    )

    __table_args__ = (
        UniqueConstraint("exchange", "tradingsymbol", name="uq_instrument"),
        CheckConstraint("lot_size >= 1", name="lot_size_positive"),
        CheckConstraint("tick_size > 0", name="tick_size_positive"),
        Index("ix_instruments_token", "broker_token"),
    )


# Partial indexes live outside the class because `postgresql_where` needs a
# column expression, which is not available while the class body is executing.
# Sector lookups only ever care about tradable instruments.
Index(
    "ix_instruments_sector",
    Instrument.sector,
    postgresql_where=text("is_active"),
)


class IndexClose(Base):
    """One NSE index's values for one session, from NSE's daily all-indices file
    (E06-S07): the sectoral indices relative strength is measured against, the
    Nifty 50 they are ranked against, India VIX (E09-S02's).

    Keyed by NSE's own index NAME - an index has no instrument token here (the
    instrument master holds what can be traded, and an index cannot). ``close``
    is required; open, high and low are NULL where NSE publishes "-" (some
    indices are computed from closes only). A close of zero is a points index's
    (Nifty50 Dividend Points restarts from 0.0 each 1 April) and so only ever
    stands alone - beside an open, high or low it cannot be stored (SIT-013).
    """

    __tablename__ = "index_close"

    index_name: Mapped[str] = mapped_column(String(80), primary_key=True)
    trade_date: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    open: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    high: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    low: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    close: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    fetched_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("close >= 0", name="close_non_negative"),
        CheckConstraint(
            "close > 0 OR (open IS NULL AND high IS NULL AND low IS NULL)",
            name="zero_close_is_close_only",
        ),
        CheckConstraint(
            "(open IS NULL OR open > 0) AND (high IS NULL OR high > 0) "
            "AND (low IS NULL OR low > 0)",
            name="values_positive",
        ),
        CheckConstraint("high IS NULL OR low IS NULL OR high >= low", name="range_coherent"),
    )


class InstrumentDailyStatus(Base):
    """India hazard flags, per symbol **per day** (BR-8).

    History matters and a single current-state row would destroy it: a backtest
    must know whether a symbol was in ASM on the day being simulated, not
    whether it is today. Getting this wrong makes every historical result
    optimistic, because today's clean symbols were not always clean.

    **Every flag is NULL until its source has reported for the day** (migration
    ``9c2f4e6a1b70``, E04-S01). The lists arrive from separate sources - the
    surveillance roster, the T2T list, the F&O ban, CAS scope, earnings - and a
    ``false`` default meant the first source to write a day's row also wrote
    "checked and clean" for every flag nobody had checked. ``False`` is
    written only by a source that read a complete list and did not find the
    symbol on it; every reader treats anything else as restricted
    (``execution.session_context.restrictions_from``, ``v_eligible_today``).
    """

    __tablename__ = "instrument_daily_status"

    symbol_id: Mapped[int] = mapped_column(Integer, ForeignKey("instruments.id"), primary_key=True)
    trade_date: Mapped[dt.date] = mapped_column(Date, primary_key=True)

    is_t2t: Mapped[bool | None] = mapped_column(Boolean)
    is_asm: Mapped[bool | None] = mapped_column(Boolean)
    is_gsm: Mapped[bool | None] = mapped_column(Boolean)

    #: GSM stages escalate: the lower ones mean a reduced band and 100% margin,
    #: the higher ones move the stock to periodic call auction and permit no
    #: upward price movement at all. A boolean cannot distinguish "restricted"
    #: from "structurally untradeable". 0 is a stage - "shortlisted" - so NULL
    #: means not in GSM (or not yet reported), never stage 0.
    gsm_stage: Mapped[int | None] = mapped_column(SmallInteger)

    #: Which ASM list. Both are hard exclusions, so this changes no filtering —
    #: it exists so "why was this excluded" has an answer.
    asm_category: Mapped[str | None] = mapped_column(
        _enum(SurveillanceCategory, "asm_category_enum")
    )
    is_fno_ban: Mapped[bool | None] = mapped_column(Boolean)
    #: Drives the per-stock square-off deadline (15:10 CAS vs 15:20 non-CAS).
    #: Unknown (NULL) takes the earlier deadline, or is refused at entry.
    is_cas_stock: Mapped[bool | None] = mapped_column(Boolean)

    #: NSE's price band (E04-S04): true - a fixed band, in ``circuit_band_pct``;
    #: false - no fixed band ("No Band": stocks with derivatives and ETFs,
    #: whose operating range NSE widens during the day), and
    #: ``circuit_band_pct`` stays NULL; NULL - not reported (migration 5a7c3e9d2b14).
    has_circuit_band: Mapped[bool | None] = mapped_column(Boolean)
    circuit_band_pct: Mapped[Decimal | None] = mapped_column(Pct5)
    upper_circuit: Mapped[Decimal | None] = mapped_column(Money)
    lower_circuit: Mapped[Decimal | None] = mapped_column(Money)
    has_earnings_today: Mapped[bool | None] = mapped_column(Boolean)
    #: NSE's market capitalisation in RUPEES (E04-S12), from the ``mcap``
    #: member of the last PR file NSE wrote before the trade date opened - the
    #: previous session's close. NULL: not published for the instrument, or
    #: not reported - unknown, which the market-cap filter refuses. Never 0:
    #: zero is not a market capitalisation, and the CHECK refuses it. The unit
    #: is in the name because the filter's floor is in crores (10^7 rupees).
    market_cap_rs: Mapped[Decimal | None] = mapped_column(MarketCapRs)
    prev_close: Mapped[Decimal | None] = mapped_column(Money)
    fetched_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_ids_date", "trade_date"),
        CheckConstraint("market_cap_rs IS NULL OR market_cap_rs > 0", name="market_cap_positive"),
    )


# ---------------------------------------------------------------------------
# Market data
# ---------------------------------------------------------------------------


class Ohlcv(Base):
    """The bar store. **Hypertable**, partitioned on ``ts``.

    ``ts`` is the bar OPEN time in UTC, aligned to the 09:15 IST session start
    rather than to wall-clock hours — a 15-minute bar runs 09:15–09:30, not
    09:00–09:15. The domain model calls this field ``open_ts``; the column keeps
    the shorter ``ts`` because it is the partitioning key and that convention is
    worth preserving (§2.3 D).
    """

    __tablename__ = "ohlcv"

    symbol_id: Mapped[int] = mapped_column(Integer, ForeignKey("instruments.id"), primary_key=True)
    timeframe: Mapped[str] = mapped_column(_enum(Timeframe, "timeframe_enum"), primary_key=True)
    ts: Mapped[dt.datetime] = mapped_column(Ts, primary_key=True)

    open: Mapped[Decimal] = mapped_column(Money, nullable=False)
    high: Mapped[Decimal] = mapped_column(Money, nullable=False)
    low: Mapped[Decimal] = mapped_column(Money, nullable=False)
    close: Mapped[Decimal] = mapped_column(Money, nullable=False)
    volume: Mapped[int] = mapped_column(BigInteger, nullable=False)
    trade_count: Mapped[int | None] = mapped_column(Integer)
    vwap: Mapped[Decimal | None] = mapped_column(Money)

    #: BR-15. The OHLC columns above are RAW, exactly as the exchange published
    #: them, and are never mutated. Adjusted price = raw * price_adj_factor.
    #:
    #: A boolean `is_adjusted` cannot support re-adjustment: when a second
    #: corporate action arrives you need the factor already applied, and a
    #: boolean does not carry it. Adjusting in place compounds silently — no
    #: error, no failing test, just a permanently wrong series. Storing the
    #: factor makes re-adjustment a recompute from the full action history,
    #: which is idempotent.
    #:
    #: Two factors, not one: a dividend moves price but leaves volume alone, so
    #: a single reciprocal factor would corrupt volume on every dividend.
    price_adj_factor: Mapped[Decimal] = mapped_column(
        AdjFactor, nullable=False, server_default="1.0"
    )
    volume_adj_factor: Mapped[Decimal] = mapped_column(
        AdjFactor, nullable=False, server_default="1.0"
    )

    synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")

    __table_args__ = (
        CheckConstraint("open > 0 AND high > 0 AND low > 0 AND close > 0", name="prices_positive"),
        CheckConstraint("volume >= 0", name="volume_non_negative"),
        CheckConstraint("trade_count IS NULL OR trade_count >= 0", name="trade_count_non_negative"),
        # The same invariant that was silently inert in the Pydantic model until
        # the second audit — a field validator could not see fields declared
        # after it, so `close > high` was never actually checked. Enforced in
        # both places on purpose: this is the one data-quality rule whose
        # violation corrupts every downstream indicator without raising.
        CheckConstraint(
            "high >= low AND high >= open AND high >= close AND low <= open AND low <= close",
            name="ohlc_coherent",
        ),
    )


class CorporateAction(Base):
    """Splits, bonuses and dividends. **The source of truth for adjustment.**

    BR-19: an action is recorded here before any price is adjusted for it, and
    the adjustment factors on ``ohlcv`` are derived from this table. That makes
    adjustment reproducible — a mis-entered action is fixed by correcting the
    row and recomputing, because the raw prices were never touched.

    ``UNIQUE (symbol_id, action_type, ex_date)`` is what makes ingestion
    idempotent: re-fetching the same announcement updates rather than
    double-counting it, and a double-counted split silently halves every
    historical price again.
    """

    __tablename__ = "corporate_action"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    symbol_id: Mapped[int] = mapped_column(Integer, ForeignKey("instruments.id"), nullable=False)
    action_type: Mapped[str] = mapped_column(
        _enum(CorporateActionType, "corporate_action_type_enum"), nullable=False
    )
    #: The first day the price trades at the new basis. Bars strictly before it
    #: are the ones needing adjustment.
    ex_date: Mapped[dt.date] = mapped_column(Date, nullable=False)

    #: Old:new share COUNTS - a 1:5 split is from=1, to=5; a bonus of one new
    #: share for each held is from=1, to=2 (corporate_actions.bonus_ratio).
    #: Required for SPLIT/BONUS/CONSOLIDATION.
    ratio_from: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    ratio_to: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    #: Per-share amount. Required for DIVIDEND.
    dividend_amount: Mapped[Decimal | None] = mapped_column(Money)

    announced_at: Mapped[dt.datetime | None] = mapped_column(Ts)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    fetched_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("symbol_id", "action_type", "ex_date", name="uq_action"),
        CheckConstraint("ratio_from IS NULL OR ratio_from > 0", name="ratio_from_positive"),
        CheckConstraint("ratio_to IS NULL OR ratio_to > 0", name="ratio_to_positive"),
        CheckConstraint("dividend_amount IS NULL OR dividend_amount > 0", name="dividend_positive"),
        # A ratio action without a ratio, or a dividend without an amount, would
        # compute a factor of 1.0 and silently do nothing — the failure mode
        # this whole design exists to prevent.
        CheckConstraint(
            "(action_type IN ('SPLIT', 'BONUS', 'CONSOLIDATION') "
            " AND ratio_from IS NOT NULL AND ratio_to IS NOT NULL) "
            "OR (action_type = 'DIVIDEND' AND dividend_amount IS NOT NULL) "
            "OR action_type = 'RIGHTS'",
            name="action_has_its_operands",
        ),
        Index("ix_action_symbol_date", "symbol_id", "ex_date"),
    )


# ---------------------------------------------------------------------------
# Daily plan
# ---------------------------------------------------------------------------


class DailyPlan(Base):
    """The session's contract, produced by the 08:45 pre-market run.

    ``locked_at`` implements BR-14: once set, the plan is immutable. That is
    enforced in the repository rather than by a constraint, because "no writes
    after this timestamp" is not expressible as a row-level CHECK.
    """

    __tablename__ = "daily_plan"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trade_date: Mapped[dt.date] = mapped_column(Date, nullable=False, unique=True)
    generated_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    locked_at: Mapped[dt.datetime | None] = mapped_column(Ts)
    #: Ties every trade back to the exact configuration that produced it.
    config_hash: Mapped[str] = mapped_column(String(32), nullable=False)

    market_thesis: Mapped[JsonDict] = mapped_column(JsonValue, nullable=False)
    macro_snapshot: Mapped[JsonDict] = mapped_column(JsonValue, nullable=False)

    model_used: Mapped[str | None] = mapped_column(String(64))
    #: False means the AI was unavailable and this is a score-only day.
    ai_available: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer)
    generation_ms: Mapped[int | None] = mapped_column(Integer)


class PlanCandidate(Base):
    """A ranked, scored symbol within a day's plan."""

    __tablename__ = "plan_candidate"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plan_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("daily_plan.id", ondelete="CASCADE"), nullable=False
    )
    symbol_id: Mapped[int] = mapped_column(Integer, ForeignKey("instruments.id"), nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    tradeability_score: Mapped[Decimal] = mapped_column(Pct5, nullable=False)
    #: Per-component, so a score can be explained rather than just asserted.
    score_breakdown: Mapped[JsonDict] = mapped_column(JsonValue, nullable=False)
    direction_bias: Mapped[str] = mapped_column(_enum(Direction, "direction_enum"), nullable=False)
    ai_confidence: Mapped[Decimal | None] = mapped_column(Prob)
    ai_rationale: Mapped[str | None] = mapped_column(Text)
    playbook: Mapped[JsonDict | None] = mapped_column(JsonValue)
    #: Filled at 09:02 once the opening print is known.
    gap_pct: Mapped[Decimal | None] = mapped_column(Pct6)
    status: Mapped[str] = mapped_column(String(20), nullable=False)

    __table_args__ = (
        UniqueConstraint("plan_id", "symbol_id", name="uq_plan_symbol"),
        CheckConstraint(
            "tradeability_score >= 0 AND tradeability_score <= 100", name="score_in_range"
        ),
        CheckConstraint(
            "ai_confidence IS NULL OR (ai_confidence >= 0 AND ai_confidence <= 1)",
            name="confidence_in_range",
        ),
        Index("ix_candidate_plan_rank", "plan_id", "rank"),
    )


class PremarketRun(Base):
    """One pre-market pipeline day (E11-S01): RUNNING while a run holds it,
    then COMPLETE (every stage completed) or DEGRADED (``reason`` names each
    stage that did not). A row still RUNNING after ``hard_stop_at`` is a run
    that died - ``premarket.pipeline.effective_status`` reads it as DEGRADED."""

    __tablename__ = "premarket_run"

    trade_date: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    finished_at: Mapped[dt.datetime | None] = mapped_column(Ts)
    hard_stop_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    #: The configuration the day's plan is built from; a change re-runs every stage.
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, server_default="")

    __table_args__ = (
        CheckConstraint("status IN ('RUNNING', 'COMPLETE', 'DEGRADED')", name="status_known"),
        CheckConstraint("attempts >= 1", name="attempted"),
        CheckConstraint("(status = 'RUNNING') = (finished_at IS NULL)", name="finished_when_ended"),
        CheckConstraint("status <> 'DEGRADED' OR reason <> ''", name="degraded_says_why"),
    )


class PremarketCheckpoint(Base):
    """One stage of a pre-market day (E11-S01): its status, its output (JSONB,
    present exactly when COMPLETED) and the digest of the inputs it was
    computed from, so a resumed run reuses it only if they are unchanged."""

    __tablename__ = "premarket_checkpoint"

    trade_date: Mapped[dt.date] = mapped_column(
        Date, ForeignKey("premarket_run.trade_date", ondelete="CASCADE"), primary_key=True
    )
    stage: Mapped[str] = mapped_column(String(32), primary_key=True)
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    output: Mapped[JsonDict | None] = mapped_column(JsonValue)
    inputs_digest: Mapped[str | None] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    started_at: Mapped[dt.datetime | None] = mapped_column(Ts)
    finished_at: Mapped[dt.datetime | None] = mapped_column(Ts)
    deadline_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, server_default="")

    __table_args__ = (
        CheckConstraint(
            "status IN ('RUNNING', 'COMPLETED', 'FAILED', 'OVERRAN', 'SKIPPED')",
            name="status_known",
        ),
        CheckConstraint("stage ~ '^[a-z][a-z0-9_]{0,31}$'", name="stage_name"),
        CheckConstraint(
            "(status = 'COMPLETED') = (output IS NOT NULL)", name="output_iff_completed"
        ),
        CheckConstraint(
            "status <> 'COMPLETED' OR inputs_digest ~ '^[0-9a-f]{64}$'",
            name="completed_has_digest",
        ),
        CheckConstraint("attempts >= 0", name="attempts"),
        CheckConstraint(
            "status = 'SKIPPED' OR (attempts >= 1 AND started_at IS NOT NULL)",
            name="ran_was_started",
        ),
        CheckConstraint("(status = 'RUNNING') = (finished_at IS NULL)", name="finished_when_ended"),
    )


#: The hard filters' names (``premarket.hard_filters.FILTERS``, which a test
#: holds this to): the only words ``universe_filter`` stores. Spelled out
#: here because a model may not import the premarket layer.
UNIVERSE_FILTERS: tuple[str, ...] = (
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
_FILTER_ARRAY = "ARRAY[" + ", ".join(f"'{n}'" for n in UNIVERSE_FILTERS) + "]::varchar[]"


class UniverseFilter(Base):
    """The hard filters' verdict on one base-universe stock for one trade date
    (E07-S02): every filter it failed (``excluded_by``, in the filters' order)
    with a reason each, and the filters not yet applied (``pending``: the
    spread, until the pre-open). A stock is in the day's universe exactly when
    both are empty. "Why was this excluded" is one row.

    The day's rows are REPLACED when the filters run again (a changed
    configuration, the pre-open's spread): the verdict is the latest run's,
    stamped ``decided_at`` by the database."""

    __tablename__ = "universe_filter"

    trade_date: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    symbol_id: Mapped[int] = mapped_column(Integer, ForeignKey("instruments.id"), primary_key=True)
    excluded_by: Mapped[list[str]] = mapped_column(ARRAY(String(32)), nullable=False)
    reasons: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    pending: Mapped[list[str]] = mapped_column(ARRAY(String(32)), nullable=False)
    decided_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(f"excluded_by <@ {_FILTER_ARRAY}", name="excluded_by_known"),
        CheckConstraint(f"pending <@ {_FILTER_ARRAY}", name="pending_known"),
        CheckConstraint("cardinality(reasons) = cardinality(excluded_by)", name="a_reason_each"),
        CheckConstraint("NOT (excluded_by && pending)", name="excluded_or_pending"),
        CheckConstraint(
            "array_position(reasons, NULL) IS NULL AND array_position(reasons, '') IS NULL",
            name="reasons_said",
        ),
    )


# ---------------------------------------------------------------------------
# Orders, fills, positions
# ---------------------------------------------------------------------------


class Order(Base):
    """An order as this system knows it — not as the broker knows it.

    ``client_order_id`` is our idempotency key and is UNIQUE (BR-2). That
    constraint is what makes "query, don't blindly retry" safe after an
    ambiguous timeout: without it, a race can still double-insert and the
    recovery path would create a second real position.
    """

    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    client_order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    broker_order_id: Mapped[str | None] = mapped_column(String(64))
    #: SEBI: every algorithmic order carries an exchange-assigned Algo-ID.
    #: Client-supplied per order — confirmed against the Kite SDK signature.
    algo_id: Mapped[str | None] = mapped_column(String(64))
    correlation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)

    symbol_id: Mapped[int] = mapped_column(Integer, ForeignKey("instruments.id"), nullable=False)
    side: Mapped[str] = mapped_column(_enum(Side, "side_enum"), nullable=False)
    order_type: Mapped[str] = mapped_column(_enum(OrderType, "order_type_enum"), nullable=False)
    product: Mapped[str] = mapped_column(_enum(Product, "product_enum"), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    limit_price: Mapped[Decimal | None] = mapped_column(Money)
    trigger_price: Mapped[Decimal | None] = mapped_column(Money)
    #: Mandatory on MARKET/SL-M from 1 Apr 2026: -1 (auto) or a percentage.
    market_protection: Mapped[Decimal | None] = mapped_column(Pct6)

    #: Free-form rather than a CHECK: OrderStatus is the most likely vocabulary
    #: to gain a value, and a migration per broker quirk is not worth it.
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    filled_quantity: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    average_price: Mapped[Decimal | None] = mapped_column(Money)
    intent: Mapped[str] = mapped_column(_enum(OrderIntent, "order_intent_enum"), nullable=False)
    placed_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    last_update_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    rejection_reason: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("client_order_id", name="uq_client_order"),
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("filled_quantity >= 0", name="filled_non_negative"),
        # BR-12: catches a broker-response parsing bug before it corrupts
        # position sizing.
        CheckConstraint("filled_quantity <= quantity", name="fill_not_over"),
        Index("ix_orders_broker_id", "broker_order_id"),
        Index("ix_orders_correlation", "correlation_id"),
    )


# Reconciliation scans only live orders, never the whole history — and the
# whole history is the part that grows.
Index(
    "ix_orders_open",
    Order.status,
    postgresql_where=text("status NOT IN ('FILLED', 'CANCELLED', 'REJECTED')"),
)


class OrderFill(Base):
    """One fill of an order, with charges itemised (BR-13).

    Separate table because an order can fill in parts, and separate *columns*
    per charge because both tax computation and contract-note reconciliation
    need the breakdown — a single ``charges`` total cannot be reconciled
    against anything.
    """

    __tablename__ = "order_fills"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    order_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("orders.id"), nullable=False)
    fill_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    fill_price: Mapped[Decimal] = mapped_column(Money, nullable=False)
    filled_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)

    brokerage: Mapped[Decimal] = mapped_column(Charge, nullable=False, server_default="0")
    stt: Mapped[Decimal] = mapped_column(Charge, nullable=False, server_default="0")
    exchange_charges: Mapped[Decimal] = mapped_column(Charge, nullable=False, server_default="0")
    gst: Mapped[Decimal] = mapped_column(Charge, nullable=False, server_default="0")
    sebi_charges: Mapped[Decimal] = mapped_column(Charge, nullable=False, server_default="0")
    stamp_duty: Mapped[Decimal] = mapped_column(Charge, nullable=False, server_default="0")

    __table_args__ = (
        CheckConstraint("fill_qty > 0", name="fill_qty_positive"),
        Index("ix_fills_order", "order_id"),
    )


class Position(Base):
    """An open or closed position.

    Two things here are non-negotiable:

    - ``stop_price`` is ``NOT NULL`` (BR-1). There is no way to represent a
      position without a protective stop, deliberately.
    - ``squareoff_deadline`` is ``NOT NULL`` (BR-7). Without it a position gets
      force-closed by the broker at whatever price the auction produces.
    """

    __tablename__ = "positions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    correlation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    symbol_id: Mapped[int] = mapped_column(Integer, ForeignKey("instruments.id"), nullable=False)
    strategy_id: Mapped[str | None] = mapped_column(String(64))
    slot_index: Mapped[int] = mapped_column(Integer, nullable=False)
    direction: Mapped[str] = mapped_column(
        _enum(Direction, "position_direction_enum"), nullable=False
    )
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(Money, nullable=False)
    #: BR-1 — NEVER NULL.
    stop_price: Mapped[Decimal] = mapped_column(Money, nullable=False)
    target_price: Mapped[Decimal | None] = mapped_column(Money)
    opened_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    #: BR-7 — per stock, not global: 15:10 CAS / 15:20 non-CAS / 15:25 F&O.
    squareoff_deadline: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)

    status: Mapped[str] = mapped_column(
        _enum(PositionStatus, "position_status_enum"), nullable=False
    )
    closed_at: Mapped[dt.datetime | None] = mapped_column(Ts)
    exit_price: Mapped[Decimal | None] = mapped_column(Money)
    exit_reason: Mapped[str | None] = mapped_column(String(24))
    realized_pnl: Mapped[Decimal | None] = mapped_column(Pnl)
    #: Full names, matching the Pydantic model. The spec abbreviated these for
    #: no reason and the mismatch would have cost someone an afternoon.
    max_favourable_excursion: Mapped[Decimal | None] = mapped_column(Money)
    max_adverse_excursion: Mapped[Decimal | None] = mapped_column(Money)

    __table_args__ = (
        CheckConstraint("slot_index >= 0", name="slot_non_negative"),
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("entry_price > 0", name="entry_price_positive"),
        CheckConstraint("stop_price > 0", name="stop_price_positive"),
        # A CLOSED position that cannot say when, at what price, or why is an
        # unauditable hole in the trade record.
        CheckConstraint(
            "status <> 'CLOSED' OR "
            "(closed_at IS NOT NULL AND exit_price IS NOT NULL AND exit_reason IS NOT NULL)",
            name="closed_complete",
        ),
    )


# The partial unique indexes are defined outside __table_args__ because they
# need column expressions. These two ARE the slot-discipline guarantee: the
# Redis lock is the fast path, but a lock can be lost and an index cannot.
#
# ``status <> 'CLOSED'``, not ``= 'OPEN'`` (audit RSK-019, migration
# 3d12560eeba9): a CLOSING position still carries live exposure, so it holds
# its slot and its symbol until its exit fills.
Index(
    "uq_open_slot",
    Position.slot_index,
    unique=True,
    postgresql_where=text("status <> 'CLOSED'"),
)
Index(
    "uq_open_symbol",
    Position.symbol_id,
    unique=True,
    postgresql_where=text("status <> 'CLOSED'"),
)
Index(
    "ix_positions_open",
    Position.status,
    postgresql_where=text("status <> 'CLOSED'"),
)


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


class DecisionLog(Base):
    """Append-only, hash-chained decision record. **Hypertable**.

    BR-3: this table is append-only, and that is enforced by the *absence of an
    UPDATE/DELETE grant* on the application role — not by application
    convention. See the role-grants migration. An application-level promise can
    be broken by a bug; a missing grant cannot.

    **``symbol_id`` carries no foreign key, deliberately.** An FK to
    ``instruments`` reintroduces exactly the coupling the independent session
    exists to remove: PostgreSQL takes a shared lock on the referenced row to
    validate the constraint, so an audit write referencing a symbol whose row is
    still uncommitted **blocks until that business transaction commits**. During
    the daily instrument sync — one transaction upserting thousands of rows —
    every concurrent audit write for those symbols would stall, and at
    ``statement_timeout`` the entry would fall through to the disk buffer. The
    audit trail would degrade because of an unrelated bulk write.

    Referential integrity is the wrong trade here. A dangling ``symbol_id`` in a
    log is harmless and the log must also outlive delisted instruments; an audit
    entry that cannot be written is not recoverable. This was found by QA probe
    (QA-SEC-05), not by reading the schema.
    """

    __tablename__ = "decision_log"

    #: Not the primary key — a hypertable's PK must contain the partitioning
    #: column, so the PK is (ts, seq). This stays for human reference.
    #:
    #: ``Identity()`` is REQUIRED here and is not decoration. SQLAlchemy only
    #: attaches an implicit sequence to an autoincrementing *primary key*; on a
    #: non-PK column ``autoincrement=True`` is silently ignored, leaving a NOT
    #: NULL column with no default. Every INSERT then fails with "null value in
    #: column id violates not-null constraint" — which is exactly what happened
    #: the first time this table was written to.
    id: Mapped[int] = mapped_column(BigInteger, sa.Identity(always=False), nullable=False)
    ts: Mapped[dt.datetime] = mapped_column(Ts, primary_key=True, server_default=func.now())
    #: Chain ordering, assigned under an advisory lock (§11.2).
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)

    correlation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    stage: Mapped[str] = mapped_column(String(28), nullable=False)
    #: DELIBERATELY NOT A FOREIGN KEY. See the class docstring — an FK here
    #: makes the audit writer block on any uncommitted transaction that touched
    #: the referenced instrument row, which defeats the independent-session
    #: design. Confirmed by probe, not assumed.
    symbol_id: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(12), nullable=False)
    reason_code: Mapped[str | None] = mapped_column(String(48))
    payload: Mapped[JsonDict] = mapped_column(JsonValue, nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    service: Mapped[str] = mapped_column(String(24), nullable=False)

    prev_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    row_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        # "Trace one trade end to end" — the audit explorer's main query.
        Index("ix_audit_correlation", "correlation_id", "ts"),
    )


# "Why isn't it trading?" is the highest-value debugging query in the system.
#
# Bound to its COLUMNS (27 Oct 2026). Declared from `text()` expressions alone,
# this Index attached to no table: it was never in the metadata, so neither
# `create_all` nor Alembic's comparator saw it, no migration ever created it,
# and its predicate filtered on 'REJECT' while the risk engine writes
# 'rejected'. It did not exist and would have indexed nothing if it had.
# tests/integration/test_schema_matches_models.py now fails on any Index the
# metadata does not carry.
#: Every ``decision_log.outcome`` that means "this signal did not trade" -
#: one list, read by ``recent_rejections`` AND by the index below, so the two
#: cannot disagree again. ``rejected`` is the risk engine's row; ``REJECTED``
#: and ``REFUSED`` are the execution service's (``execution.service.Outcome``).
#: The reader filtered on ``'REJECT'``, which nothing writes, so "why isn't it
#: trading?" always answered "no rejections" (audit ENG-026, 17 Nov 2026).
REJECTION_OUTCOMES: tuple[str, ...] = ("rejected", "REJECTED", "REFUSED")

Index(
    "ix_audit_reason",
    DecisionLog.ts.desc(),
    DecisionLog.reason_code,
    postgresql_where=text("outcome IN (" + ", ".join(f"'{o}'" for o in REJECTION_OUTCOMES) + ")"),
)


# ---------------------------------------------------------------------------
# Strategy registry
# ---------------------------------------------------------------------------


class Strategy(Base):
    """A strategy definition — declarative data, never code.

    BR-5 is the constraint that matters: a strategy cannot reach ``ACTIVE``
    without a recorded human approval, and that is a CHECK rather than an
    application rule so that a bad UPDATE cannot promote one either.
    """

    __tablename__ = "strategy"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    parent_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("strategy.id"))
    origin: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)

    dsl: Mapped[JsonDict] = mapped_column(JsonValue, nullable=False)
    dsl_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    hypothesis: Mapped[JsonDict] = mapped_column(JsonValue, nullable=False)
    #: Frozen BEFORE any backtest runs. This ordering is what stops a
    #: hypothesis being written to fit results already seen.
    hypothesis_frozen_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    applicable_regimes: Mapped[list[str]] = mapped_column(ARRAY(String), nullable=False)

    created_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(64))
    approved_at: Mapped[dt.datetime | None] = mapped_column(Ts)
    state_changed_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    retirement_reason: Mapped[str | None] = mapped_column(Text)
    #: The reason for the NEXT change of state, set in the same UPDATE; the
    #: ``strategy_state_transition`` trigger records it and clears it (E12-S02).
    state_reason: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        # BR-5: the human approval gate, enforced by the database - for every
        # state that places live orders. It covered ACTIVE alone until E12-S01
        # (3 Nov 2026), and DEGRADED places live orders too
        # (StrategyState.places_live_orders), so one UPDATE to DEGRADED put an
        # unapproved strategy on live capital past this CHECK.
        CheckConstraint(
            "state NOT IN ('ACTIVE', 'DEGRADED') "
            "OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)",
            name="live_states_need_approval",
        ),
        CheckConstraint(
            "state IN (" + ", ".join(f"'{s.value}'" for s in StrategyState) + ")",
            name="known_state",
        ),
        # E12-S01: the registry's structure, stated where a bad write meets it.
        # One registered strategy per behaviour - a REJECTED strategy cannot
        # come back under a new id - and lineage that is a chain from a v1.
        UniqueConstraint("dsl_hash", name="uq_strategy_dsl_hash"),
        CheckConstraint("dsl_hash ~ '^[0-9a-f]{64}$'", name="dsl_hash_is_sha256"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("parent_id IS NOT NULL OR version = 1", name="root_is_version_one"),
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="not_its_own_parent"),
    )


Index(
    "ix_strategy_state",
    Strategy.state,
    postgresql_where=text("state IN ('ACTIVE', 'DEGRADED', 'SHADOW', 'PAPER')"),
)


class StrategyStateChange(Base):
    """Every change of a strategy's state, written by the database itself in
    the statement that makes it (trigger ``strategy_state_transition``,
    E12-S02): from, to, why, when (the database's clock) and who - the role
    the writer acted as and the login it connected with. Append-only."""

    __tablename__ = "strategy_state_change"

    id: Mapped[int] = mapped_column(BigInteger, sa.Identity(always=True), primary_key=True)
    strategy_id: Mapped[str] = mapped_column(String(64), ForeignKey("strategy.id"), nullable=False)
    dsl_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    from_state: Mapped[str] = mapped_column(String(24), nullable=False)
    to_state: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    changed_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False, server_default=func.now())
    changed_as: Mapped[str] = mapped_column(String(64), nullable=False)
    changed_login: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        CheckConstraint("reason <> ''", name="says_why"),
        CheckConstraint("from_state <> to_state", name="is_a_change"),
        Index("ix_strategy_state_change_strategy", "strategy_id", "changed_at"),
    )


class StrategyApproval(Base):
    """A human's approval of ONE strategy document (BR-5). Append-only, and not the app's.

    ``approved_by`` / ``approved_at`` on ``strategy`` used to be the whole
    gate: two columns the application role could itself write, so any holder
    of the app's credentials - every service, and one day an AI proposer -
    could promote a DRAFT straight to ACTIVE (audit RSK-007, 17 Nov 2026). An
    approval is now a row here, which:

    - only ``common.roles.APPROVER_ROLE`` can INSERT - the application has SELECT -
      and only AS that role (``SET ROLE``): a member writing under its own
      name is refused, because the registry would refuse what it wrote;
    - names the document approved (``dsl_hash``), so an approval does not
      carry over to another version;
    - can only be written while the strategy is ``AWAITING_APPROVAL``;
    - records the role that wrote it (``approved_as``) and the login that
      took that role (``approved_login``), both set by the trigger, not by
      the writer - ``approved_by`` is only the name the writer typed.

    ``strategy`` refuses ACTIVE or DEGRADED without one (a trigger, so it
    holds for every writer), and copies the approver onto the row; the
    registry refuses to load a live strategy without one too.
    """

    __tablename__ = "strategy_approval"

    strategy_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("strategy.id"), primary_key=True
    )
    dsl_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_by: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False, server_default=func.now())
    approved_as: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default=text("CURRENT_USER")
    )
    approved_login: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default=text("SESSION_USER")
    )

    __table_args__ = (
        CheckConstraint("dsl_hash ~ '^[0-9a-f]{64}$'", name="approved_hash_is_sha256"),
        CheckConstraint("length(btrim(approved_by)) >= 2", name="approver_is_named"),
    )


class StrategyTrial(Base):
    """Every backtest ever run, including parameter sweeps. Append-only (BR-4).

    Deleting a failed trial corrupts the Deflated Sharpe denominator and
    inflates every future validation — which is why the application role has
    INSERT but no DELETE. There is deliberately **no foreign key** to
    ``strategy``: a trial can exist for a candidate that was never registered,
    and those trials still count toward the denominator.
    """

    __tablename__ = "strategy_trial"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    trial_ts: Mapped[dt.datetime] = mapped_column(Ts, nullable=False, server_default=func.now())
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    origin: Mapped[str] = mapped_column(String(32), nullable=False)
    generation_batch_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))

    observed_sharpe: Mapped[Decimal | None] = mapped_column(Stat)
    deflated_sharpe: Mapped[Decimal | None] = mapped_column(Stat)
    pbo: Mapped[Decimal | None] = mapped_column(Prob)
    trade_count: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(12), nullable=False)
    failed_check: Mapped[str | None] = mapped_column(String(8))
    report: Mapped[JsonDict] = mapped_column(JsonValue, nullable=False)

    __table_args__ = (Index("ix_trial_hash", "strategy_hash"),)


#: Newest trials first — the DSR count and the "what did I just run" view.
# Bound to its column for the same reason as ix_audit_reason.
Index("ix_trial_ts", StrategyTrial.trial_ts.desc())


class StrategyValidation(Base):
    """One run of the validation gauntlet - recorded only while its strategy is
    VALIDATING (trigger ``strategy_validation_while_validating``, E12-S10), and
    never changed after: the latest run is the baseline the strategy is judged
    against for the rest of its life."""

    __tablename__ = "strategy_validation"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    strategy_id: Mapped[str] = mapped_column(String(64), ForeignKey("strategy.id"), nullable=False)
    run_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    checks: Mapped[JsonDict] = mapped_column(JsonValue, nullable=False)

    observed_sharpe: Mapped[Decimal | None] = mapped_column(Stat)
    deflated_sharpe: Mapped[Decimal | None] = mapped_column(Stat)
    pbo: Mapped[Decimal | None] = mapped_column(Prob)
    #: The DSR denominator at the moment of the run, recorded so the result
    #: stays interpretable after more trials accumulate.
    trial_count_at_run: Mapped[int] = mapped_column(Integer, nullable=False)
    trade_count: Mapped[int | None] = mapped_column(Integer)
    max_drawdown_pct: Mapped[Decimal | None] = mapped_column(Pct6)
    #: The degradation monitor's baseline (E12-S10), per trade in net R like
    #: ``observed_sharpe`` (mean over sample standard deviation, not annualised):
    #: the share of trades that made money net of charges, and the deepest fall
    #: of cumulative net R. ``strategy.degradation`` compares the live record
    #: with these; a run without them is no baseline and the strategy is demoted.
    win_rate: Mapped[Decimal | None] = mapped_column(Prob)
    max_drawdown_r: Mapped[Decimal | None] = mapped_column(Stat)
    regimes_covered: Mapped[list[str] | None] = mapped_column(ARRAY(String))
    holdout_result: Mapped[JsonDict | None] = mapped_column(JsonValue)
    equity_curve: Mapped[JsonDict | None] = mapped_column(JsonValue)

    __table_args__ = (
        CheckConstraint(
            "win_rate IS NULL OR (win_rate >= 0 AND win_rate <= 1)", name="win_rate_is_a_share"
        ),
        CheckConstraint(
            "max_drawdown_r IS NULL OR max_drawdown_r >= 0", name="drawdown_r_non_negative"
        ),
    )


class StrategyPerformance(Base):
    """Daily realised performance per strategy."""

    __tablename__ = "strategy_performance"

    strategy_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("strategy.id"), primary_key=True
    )
    as_of: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    trades: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    wins: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    realized_pnl: Mapped[Decimal | None] = mapped_column(Pnl)
    avg_r: Mapped[Decimal | None] = mapped_column(Pct6)
    realized_sharpe: Mapped[Decimal | None] = mapped_column(Stat)
    #: Realised vs backtested performance — the key degradation signal.
    vs_backtest_ratio: Mapped[Decimal | None] = mapped_column(Pct6)

    __table_args__ = (
        CheckConstraint("trades >= 0", name="trades_non_negative"),
        CheckConstraint("wins >= 0 AND wins <= trades", name="wins_within_trades"),
    )


class ShadowSignal(Base):
    """A signal a shadow-mode strategy would have taken, and what happened."""

    __tablename__ = "shadow_signal"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    strategy_id: Mapped[str] = mapped_column(String(64), ForeignKey("strategy.id"), nullable=False)
    symbol_id: Mapped[int] = mapped_column(Integer, ForeignKey("instruments.id"), nullable=False)
    signalled_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    direction: Mapped[str] = mapped_column(
        _enum(Direction, "shadow_direction_enum"), nullable=False
    )
    price_at_signal: Mapped[Decimal] = mapped_column(Money, nullable=False)
    hypothetical_stop: Mapped[Decimal] = mapped_column(Money, nullable=False)
    hypothetical_outcome: Mapped[JsonDict | None] = mapped_column(JsonValue)


# ---------------------------------------------------------------------------
# Trade journal
# ---------------------------------------------------------------------------


class TradeJournal(Base):
    """Per-trade qualitative record — the input to strategy review."""

    __tablename__ = "trade_journal"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    position_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("positions.id"))
    trade_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    setup_type: Mapped[str] = mapped_column(String(32), nullable=False)
    strategy_id: Mapped[str | None] = mapped_column(String(64))
    market_regime: Mapped[str] = mapped_column(String(20), nullable=False)
    ai_confidence: Mapped[Decimal | None] = mapped_column(Prob)
    outcome: Mapped[str] = mapped_column(String(8), nullable=False)
    r_multiple: Mapped[Decimal | None] = mapped_column(Pct6)
    thesis_held: Mapped[bool | None] = mapped_column(Boolean)
    notes: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (Index("ix_journal_setup", "setup_type", "market_regime"),)


# Bound to its column for the same reason as ix_audit_reason.
Index("ix_journal_date", TradeJournal.trade_date.desc())


# ---------------------------------------------------------------------------
# Dashboard login (E17-S01)
# ---------------------------------------------------------------------------


class DashboardLoginGuard(Base):
    """The one row every login attempt locks, reads and writes (E17-S01).

    One row for the one user, so attempts are judged one at a time whatever
    the method, session or process. ``failures`` counts refusals in a row; the
    fifth sets ``locked_until`` and starts the count again, so five failures
    without a lock cannot be stored. ``last_totp_step`` is the last RFC 6238
    time step a code was accepted for: it and every earlier one are spent.

    The migration writes the row and the application can neither add nor remove
    it. A missing row means "unknown", and the login refuses on it.
    """

    __tablename__ = "dashboard_login_guard"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    failures: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")
    locked_until: Mapped[dt.datetime | None] = mapped_column(Ts)
    last_totp_step: Mapped[int | None] = mapped_column(BigInteger)

    __table_args__ = (
        CheckConstraint("id = 1", name="one_row"),
        CheckConstraint("failures BETWEEN 0 AND 4", name="five_failures_lock"),
    )


class DashboardSession(Base):
    """A signed-in browser. The cookie's token is never stored (E17-S01).

    ``token_mac`` is an HMAC of the token under a key only api-server holds, so
    reading this table does not yield a session. ``seal`` is one over the row, so
    writing it does not either: with another method or another time it is no
    session. The CHECK on the 12 hours compares the row with itself, and holds
    api-server to them. What is left to someone with the services' login is to
    delete a row, and to put it back as it was until its 12 hours are over
    (ADR-0002).
    """

    __tablename__ = "dashboard_session"

    token_mac: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    method: Mapped[str] = mapped_column(String(8), nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    expires_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    seal: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)

    __table_args__ = (
        CheckConstraint("octet_length(token_mac) = 32", name="token_is_a_mac"),
        CheckConstraint("octet_length(seal) = 32", name="seal_is_a_mac"),
        CheckConstraint("method IN ('passkey', 'totp')", name="method_known"),
        CheckConstraint(
            "expires_at > created_at AND expires_at <= created_at + interval '12 hours'",
            name="absolute_12_hours",
        ),
    )


class DashboardPasskey(Base):
    """A WebAuthn credential that may sign in (E17-S01).

    ``seal`` is an HMAC over the credential, its public key and its label under
    a key only api-server holds: every service shares one database login, and a
    row any of them could write must not be a way in. One that was deleted, put
    back as it was, still is one, and ``sign_count`` and the two dates are not
    sealed (ADR-0002).
    """

    __tablename__ = "dashboard_passkey"

    credential_id: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    public_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    sign_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    label: Mapped[str] = mapped_column(String(64), nullable=False)
    seal: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    last_used_at: Mapped[dt.datetime | None] = mapped_column(Ts)

    __table_args__ = (
        CheckConstraint("octet_length(credential_id) BETWEEN 1 AND 1023", name="credential_id"),
        CheckConstraint("octet_length(public_key) BETWEEN 1 AND 2048", name="public_key"),
        CheckConstraint("sign_count >= 0", name="sign_count"),
        CheckConstraint("octet_length(seal) = 32", name="seal_is_a_mac"),
    )


class DashboardEnrolment(Base):
    """The one outstanding code that lets a signed-in browser add a passkey.

    Minted only by ``python -m algotrader.api.manage enrol``, on the host
    (E17-S01). Stored as an HMAC over the code and the row's times, good for ten
    minutes, gone when it is used or at the fifth wrong guess. ``attempts`` is not
    sealed (ADR-0002).
    """

    __tablename__ = "dashboard_enrolment"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    code_mac: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    expires_at: Mapped[dt.datetime] = mapped_column(Ts, nullable=False)
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")

    __table_args__ = (
        CheckConstraint("id = 1", name="one_row"),
        CheckConstraint("octet_length(code_mac) = 32", name="code_is_a_mac"),
        CheckConstraint(
            "expires_at > created_at AND expires_at <= created_at + interval '10 minutes'",
            name="ten_minutes",
        ),
        CheckConstraint("attempts BETWEEN 0 AND 4", name="five_attempts_end_it"),
    )


#: Tables the application role must be able to modify. The two that are
#: deliberately absent — ``decision_log`` and ``strategy_trial`` — are what
#: BR-3 and BR-4 come down to; ``strategy`` is in LIFECYCLE_COLUMNS instead.
MUTABLE_TABLES: tuple[str, ...] = (
    "instruments",
    "instrument_daily_status",
    "corporate_action",
    "ohlcv",
    "index_close",
    "daily_plan",
    "plan_candidate",
    "premarket_run",
    "premarket_checkpoint",
    "universe_filter",
    "orders",
    "order_fills",
    "positions",
    "trade_journal",
    "strategy_performance",
    "shadow_signal",
)

#: Append-only tables: SELECT and INSERT only, no UPDATE, no DELETE.
#: ``strategy_validation`` since E12-S10: a gauntlet run is the baseline a
#: live strategy is judged against; one the application could rewrite would let
#: anything holding its credentials lower the bar its strategies are held to.
#: INSERT stays open to the gauntlet, but only while the strategy is VALIDATING
#: (a trigger): a newer, weaker run added later would be as good as an UPDATE.
APPEND_ONLY_TABLES: tuple[str, ...] = (
    "decision_log",
    "strategy_trial",
    "strategy_state_change",
    "strategy_validation",
)

#: Tables the application may READ and nothing else: their writer is another
#: role. ``strategy_approval`` is written by :data:`APPROVER_ROLE` (RSK-007).
READ_ONLY_TABLES: tuple[str, ...] = ("strategy_approval",)

#: Tables whose rows are permanent records with a lifecycle: SELECT and INSERT,
#: UPDATE on exactly these columns, and no DELETE (E12-S01). A strategy's
#: document - its DSL, hash, hypothesis and lineage - is what its validation,
#: shadow history and approval were granted to; an UPDATE that changed it
#: would keep all three for a strategy nobody validated. A rejected or retired
#: strategy is archived, never deleted (STRATEGY_ENGINE.md §5).
#:
#: ``approved_by`` and ``approved_at`` are NOT among them since RSK-007: the
#: approval is a ``strategy_approval`` row the app cannot write, copied onto
#: the strategy by a trigger when it moves to ACTIVE or DEGRADED.
LIFECYCLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "strategy": (
        "state",
        "state_changed_at",
        "retirement_reason",
        "state_reason",
    ),
}

#: The dashboard's login tables (E17-S01): for each, the table-level rights the
#: application holds and the columns it may UPDATE - and nothing more. They hold
#: a mistake in the code, not an attacker: every service has them, api-server must
#: be able to clear a lock, and so can the others (ADR-0002). What keeps a row
#: they wrote from being a way in is its seal (``api/keyring.py``).
LOGIN_TABLES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "dashboard_login_guard": (("SELECT",), ("failures", "locked_until", "last_totp_step")),
    "dashboard_session": (("SELECT", "INSERT", "DELETE"), ()),
    "dashboard_passkey": (("SELECT", "INSERT", "DELETE"), ("sign_count", "last_used_at")),
    "dashboard_enrolment": (("SELECT", "INSERT", "DELETE"), ("attempts",)),
}

#: Tables that become TimescaleDB hypertables, with their chunk intervals.
HYPERTABLES: dict[str, str] = {
    "ohlcv": "7 days",
    "decision_log": "30 days",
}
