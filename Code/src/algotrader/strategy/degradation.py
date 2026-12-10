"""Is a live strategy still the strategy that was validated? (E12-S10, STRATEGY_ENGINE.md 8).

Pure: trades, a state history and a validated expectation in; an assessment
out. :mod:`algotrader.strategy.monitor` reads the inputs, records the day's
figures and moves the strategy; nothing here does I/O.

## The design record

**The decision.** A live strategy is judged against ITS OWN validation run,
trade by trade, in R (each trade's result net of charges over the risk it was
opened with - ``execution.day_stats``'s definition, so the monitor and the day
report agree). Four triggers, STRATEGY_ENGINE 8.1:

==========================  ==================================================
consecutive losses          the current losing streak (``common.trades``, the
                            loss latch's own count) reaches the configured run
drawdown beyond validation  the deepest fall from a best point within the
                            CURRENT spell exceeds the validation's maximum
                            drawdown in R - the same measure as the baseline
Sharpe below validation     the window's per-trade Sharpe is under the
                            configured share of the validated one
win rate below validation   the window's win rate is under its configured share
==========================  ==================================================

An ACTIVE strategy is judged on its last ``rolling_window_trades`` live trades;
the two ratio triggers wait until there are that many (a Sharpe over five
trades is noise), the streak and the drawdown do not. Any trigger demotes it to
DEGRADED (half size). A DEGRADED strategy is on probation and judged only on
the trades SINCE its demotion: after ``continued_degrade_after_trades`` of
them, any trigger still firing retires it; a full window of them with none
firing restores it. A validation run that does not record a number a trigger
needs is not a baseline: an ACTIVE strategy without one is demoted, a DEGRADED
one is neither restored nor retired - and both are named every day.

**The alternatives rejected.**

* *Judging a degraded strategy on the rolling window.* After 15 trades on
  probation the window still holds the 15 that demoted it, so "still
  degrading" would be decided mostly by the trades already punished, and a
  strategy that recovered on probation would be retired for its past.
* *Drawdown over the whole live record.* A strategy restored after a deep
  fall is still below its old peak, so it would be demoted again the next
  day, and again after each restore. Over the window alone, a slide longer
  than the window is cut in pieces. The current spell - since it last became
  ACTIVE, or DEGRADED - has neither fault.
* *The fall from the best point to the last trade.* The validated figure
  is the DEEPEST fall of its run, so that would compare unlike numbers; and
  the verdict would depend on when the monitor looked - a fall of 10R that had
  come back to 7R by the evening, on an 8R baseline, would never be seen, and
  an evening the monitor missed would hide the deepest point for good. The
  deepest fall in the spell is the same whenever it is read (QA-E12-16).
* *Ratios by division.* ``realised / validated`` is undefined at a validated
  value of zero and explodes near it; the triggers compare ``realised <
  share x validated``, which is defined everywhere. The stored
  ``vs_backtest_ratio`` is computed only when the validated Sharpe is positive.
* *Restoring by a person.* E12-S02 refused it: restoring adds risk on the
  judgement this monitor exists to make. And the forward promotions -
  SHADOW to PAPER, PAPER to AWAITING_APPROVAL, AWAITING_APPROVAL to ACTIVE - are
  never the monitor's: it moves only strategies already approved for live
  capital, and only DOWN, except a restore it earns with a full clean window.

**The failure it prevents.** A strategy that stopped being what was validated
trading on at full size because nobody looked; a losing streak persisting
through inattention; a strategy with no baseline to judge it by trading as
though it had passed one.

**What would make this wrong.** The validation's statistics computed
differently from these: ``observed_sharpe`` must be the per-trade Sharpe of
net R (mean over sample standard deviation, not annualised), ``win_rate`` the
share of trades that made money net of charges, ``max_drawdown_r`` the deepest
fall of cumulative net R. The gauntlet (E12-S05..S08) does not exist yet and
must write them this way. And a DEGRADED strategy trades at half size, so its
results in R are comparable to its ACTIVE ones only because R is per unit of
risk - a sizer that changed what one R means would make them not.

**Not measured here.** STRATEGY_ENGINE 8.1's fifth trigger, "its regime has
not occurred in 60 sessions", needs a record of each session's regime, which
nothing produces (E09). Until it does, a strategy whose regime never comes
does not trade at all: ``Applicability`` gates every entry on the regime.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from typing import Any, Final

from algotrader.common.config import StrategyDegradationConfig
from algotrader.common.enums import StrategyState
from algotrader.common.text import one_safe_line
from algotrader.common.trades import losing_streak
from algotrader.strategy.lifecycle import PaperEvidence, Verdict

__all__ = [
    "Assessment",
    "Expectation",
    "Record",
    "Stats",
    "Trade",
    "Trigger",
    "assess",
    "paper_evidence",
    "split_by_state",
]

S = StrategyState
_LIVE: Final = frozenset({S.ACTIVE, S.DEGRADED})
_SHARPE_PLACES: Final = Decimal("0.0001")
_R_PLACES: Final = Decimal("0.001")
_SHARE_PLACES: Final = Decimal("0.0001")


class Trigger(StrEnum):
    STREAK = "consecutive_losses"
    DRAWDOWN = "drawdown_beyond_validation"
    SHARPE = "sharpe_below_validation"
    WIN_RATE = "win_rate_below_validation"


def _aware(value: object, name: str) -> dt.datetime:
    if not isinstance(value, dt.datetime) or value.tzinfo is None:
        raise ValueError(f"{name} must be a timezone-aware datetime, not {value!r}")
    return value


def _finite(value: object, name: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal, not {value!r}")
    return value


@dataclass(frozen=True)
class Trade:
    """One closed trade of one strategy, as the order book accounts for it."""

    position_id: int
    opened_at: dt.datetime
    closed_at: dt.datetime
    #: Rupees, net of charges - the sign is the outcome (``day_stats``).
    net: Decimal
    #: ``net`` over the risk it was opened with.
    net_r: Decimal

    def __post_init__(self) -> None:
        _aware(self.opened_at, "opened_at")
        _aware(self.closed_at, "closed_at")
        _finite(self.net, "net")
        _finite(self.net_r, "net_r")
        if self.closed_at < self.opened_at:
            raise ValueError(f"trade {self.position_id} closed before it opened")
        # R is rounded to the hundredth, so a tiny net may read 0.00 R; the
        # signs may differ by that rounding, never be opposite.
        if (self.net > 0 > self.net_r) or (self.net < 0 < self.net_r):
            raise ValueError(
                f"trade {self.position_id}: net {self.net} and {self.net_r} R disagree"
            )


@dataclass(frozen=True)
class Expectation:
    """What the strategy's latest validation run measured, per trade."""

    run_id: int
    #: Per-trade Sharpe of net R: mean over sample standard deviation.
    sharpe: Decimal | None
    #: Share of trades that made money net of charges, 0 to 1.
    win_rate: Decimal | None
    #: Deepest fall of cumulative net R, >= 0.
    max_drawdown_r: Decimal | None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Expectation:
        def num(key: str) -> Decimal | None:
            value = row.get(key)
            return None if value is None else Decimal(value)

        return cls(
            run_id=int(row["id"]),
            sharpe=num("observed_sharpe"),
            win_rate=num("win_rate"),
            max_drawdown_r=num("max_drawdown_r"),
        )

    def gaps(self) -> tuple[str, ...]:
        """What this run does not give a trigger to compare against."""
        missing = []
        if self.sharpe is None or not self.sharpe > 0:
            missing.append(f"validation run #{self.run_id} records no positive Sharpe")
        if self.win_rate is None:
            missing.append(f"validation run #{self.run_id} records no win rate")
        if self.max_drawdown_r is None:
            missing.append(f"validation run #{self.run_id} records no maximum drawdown in R")
        return tuple(missing)


@dataclass(frozen=True)
class Stats:
    """A run of trades, oldest first."""

    trades: int
    wins: int
    net: Decimal
    avg_r: Decimal | None
    #: Mean over sample standard deviation of net R; None under two trades or
    #: with no spread at all (every trade the same R).
    sharpe: Decimal | None
    win_rate: Decimal | None
    #: The deepest fall of cumulative net R from a best point (starting
    #: at 0), anywhere in the run, >= 0 - the validation's measure.
    drawdown_r: Decimal
    streak: int

    @classmethod
    def of(cls, trades: Sequence[Trade]) -> Stats:
        rs = [t.net_r for t in trades]
        n = len(rs)
        wins = sum(1 for t in trades if t.net > 0)
        worst = peak = cumulative = Decimal(0)
        for r in rs:
            cumulative += r
            peak = max(peak, cumulative)
            worst = max(worst, peak - cumulative)
        avg = sharpe = rate = None
        if n:
            mean = sum(rs, Decimal(0)) / n
            avg = mean.quantize(_R_PLACES, rounding=ROUND_HALF_EVEN)
            rate = (Decimal(wins) / n).quantize(_SHARE_PLACES, rounding=ROUND_HALF_EVEN)
            if n >= 2:
                variance = sum(((r - mean) ** 2 for r in rs), Decimal(0)) / (n - 1)
                if variance > 0:
                    sharpe = (mean / variance.sqrt()).quantize(_SHARPE_PLACES, ROUND_HALF_EVEN)
        return cls(
            trades=n,
            wins=wins,
            net=sum((t.net for t in trades), Decimal(0)),
            avg_r=avg,
            sharpe=sharpe,
            win_rate=rate,
            drawdown_r=worst,
            streak=losing_streak(t.net for t in trades),
        )


@dataclass(frozen=True)
class Record:
    """A strategy's closed trades, sorted by the state each was opened in."""

    #: Opened while ACTIVE or DEGRADED: on live capital.
    live: tuple[Trade, ...]
    #: Opened while PAPER.
    paper: tuple[Trade, ...]
    #: Live trades opened since the strategy last entered its current state.
    spell: tuple[Trade, ...]


def split_by_state(
    trades: Sequence[Trade], history: Sequence[Mapping[str, Any]], state: StrategyState
) -> Record:
    """Sort ``trades`` (oldest first) by the state their strategy was in when
    each opened, from ``history`` (``strategy_state_change`` rows, oldest
    first). A strategy is DRAFT until its first recorded change.

    The spell is the live trades opened since the last change INTO ``state``.
    A live strategy with no such change predates the history (E12-S02); its
    spell is then every live trade - the longer run, so its drawdown is the
    deeper of the two, never the shallower.

    Two clocks meet here: ``changed_at`` is the DATABASE's (the lifecycle
    trigger stamps it), ``opened_at`` the execution path's. The monitor moves
    a strategy after the close (E23-S08), hours from any entry, so a skew of
    seconds cannot carry a trade across a change. A trade stamped AFTER the
    move that it preceded would count in the new spell - which is how the SIT
    harness, dating its trades hours ahead, first judged a probation early.
    """
    changes = sorted(
        ((_aware(h["changed_at"], "changed_at"), S(h["to_state"])) for h in history),
        key=lambda c: c[0],
    )

    def state_at(moment: dt.datetime) -> StrategyState:
        current = S.DRAFT
        for at, to in changes:
            if at > moment:
                break
            current = to
        return current

    live = tuple(t for t in trades if state_at(t.opened_at) in _LIVE)
    paper = tuple(t for t in trades if state_at(t.opened_at) is S.PAPER)
    entered = [at for at, to in changes if to is state]
    since = entered[-1] if entered else None
    spell = live if since is None else tuple(t for t in live if t.opened_at >= since)
    return Record(live=live, paper=paper, spell=spell)


def paper_evidence(paper: Sequence[Trade]) -> PaperEvidence:
    """The PAPER -> AWAITING_APPROVAL gate's reading of the paper record."""
    stats = Stats.of(paper)
    return PaperEvidence(
        trades=stats.trades,
        expectancy_r=stats.avg_r if stats.avg_r is not None else Decimal(0),
        max_drawdown_r=stats.drawdown_r,
    )


@dataclass(frozen=True)
class Assessment:
    """One live strategy, judged."""

    strategy_id: str
    state: StrategyState
    #: What the monitor should do; None: leave it where it is.
    verdict: Verdict | None
    #: Each trigger that fired, with its numbers.
    fired: tuple[str, ...]
    #: Why it cannot be judged fully: a missing baseline, an unpriceable trade.
    gaps: tuple[str, ...]
    #: The trades the ratio triggers read, and what they read.
    judged: Stats
    #: In words: which trades those were.
    sample: str
    #: Realised Sharpe over validated, when both exist and the validated is positive.
    vs_backtest: Decimal | None

    @property
    def detail(self) -> str:
        """One line for the history, the alert and the log."""
        parts = [f"{self.sample}: {self.judged.trades} trades"]
        if self.judged.avg_r is not None:
            parts.append(f"avg {self.judged.avg_r}R")
        if self.vs_backtest is not None:
            parts.append(f"Sharpe {self.vs_backtest}x validation")
        what = "; ".join(parts)
        if self.fired:
            what += " - " + "; ".join(self.fired)
        if self.gaps:
            what += " - cannot judge: " + "; ".join(self.gaps)
        return one_safe_line(what)


def _fired(
    *,
    streak: int,
    drawdown: Stats,
    ratio: Stats | None,
    expectation: Expectation | None,
    policy: StrategyDegradationConfig,
) -> tuple[str, ...]:
    """The triggers that fire. ``ratio`` is None while the sample is too small
    for the two ratio triggers."""
    out = []
    if streak >= policy.consecutive_losses:
        out.append(f"{Trigger.STREAK}: {streak} losses in a row (>= {policy.consecutive_losses})")
    if expectation is None:
        return tuple(out)
    if expectation.max_drawdown_r is not None and drawdown.drawdown_r > expectation.max_drawdown_r:
        out.append(
            f"{Trigger.DRAWDOWN}: {drawdown.drawdown_r}R down > the validated "
            f"{expectation.max_drawdown_r}R"
        )
    if ratio is None:
        return tuple(out)
    share = Decimal(policy.sharpe_below_pct_of_backtest) / 100
    if expectation.sharpe is not None and expectation.sharpe > 0:
        floor = expectation.sharpe * share
        if ratio.sharpe is None:
            # No spread: every trade the same R. Its Sharpe is unbounded in the
            # direction of that R - fine if positive, a failure if not.
            if ratio.avg_r is not None and ratio.avg_r <= 0:
                out.append(f"{Trigger.SHARPE}: every trade {ratio.avg_r}R")
        elif ratio.sharpe < floor:
            out.append(
                f"{Trigger.SHARPE}: Sharpe {ratio.sharpe} < {policy.sharpe_below_pct_of_backtest}% "
                f"of the validated {expectation.sharpe}"
            )
    if expectation.win_rate is not None and ratio.win_rate is not None:
        wr_share = Decimal(policy.win_rate_below_pct_of_backtest) / 100
        if ratio.win_rate < expectation.win_rate * wr_share:
            out.append(
                f"{Trigger.WIN_RATE}: win rate {ratio.win_rate} < "
                f"{policy.win_rate_below_pct_of_backtest}% of the validated {expectation.win_rate}"
            )
    return tuple(out)


def _vs(stats: Stats, expectation: Expectation | None) -> Decimal | None:
    if expectation is None or expectation.sharpe is None or not expectation.sharpe > 0:
        return None
    if stats.sharpe is None:
        return None
    return (stats.sharpe / expectation.sharpe).quantize(_R_PLACES, rounding=ROUND_HALF_EVEN)


def assess(
    strategy_id: str,
    state: StrategyState,
    *,
    record: Record | None,
    expectation: Expectation | None,
    policy: StrategyDegradationConfig,
) -> Assessment:
    """Judge a live strategy. ``record`` None: a trade the order book cannot
    account for; ``expectation`` None: no validation run at all."""
    if state not in _LIVE:
        raise ValueError(f"only a live strategy is judged; {strategy_id} is {state.value}")
    gaps: list[str] = []
    if expectation is None:
        gaps.append("no validation run")
    else:
        gaps.extend(expectation.gaps())
    if record is None:
        gaps.append("a closed trade the order book cannot account for")
        record = Record(live=(), paper=(), spell=())
    window = policy.rolling_window_trades

    if state is S.ACTIVE:
        judged = Stats.of(record.live[-window:])
        fired = _fired(
            streak=losing_streak(t.net for t in record.live),
            drawdown=Stats.of(record.spell),
            ratio=judged if len(record.live) >= window else None,
            expectation=expectation,
            policy=policy,
        )
        sample = f"the last {min(len(record.live), window)} live trades"
        if len(record.live) < window:
            sample += f" (ratios wait for {window})"
        verdict = Verdict.DEGRADED if fired or gaps else None
        vs = _vs(judged, expectation)
        return Assessment(strategy_id, state, verdict, fired, tuple(gaps), judged, sample, vs)

    # DEGRADED: judged on the trades since its demotion, and only once enough.
    since = record.spell
    after = policy.continued_degrade_after_trades
    judged = Stats.of(since[-window:])
    sample = f"{len(since)} trades since its demotion"
    if gaps or len(since) < after:
        if not gaps:
            sample += f" (judged at {after})"
        return Assessment(
            strategy_id, state, None, (), tuple(gaps), judged, sample, _vs(judged, expectation)
        )
    fired = _fired(
        streak=losing_streak(t.net for t in since),
        drawdown=Stats.of(since),
        ratio=judged,
        expectation=expectation,
        policy=policy,
    )
    if fired:
        outcome: Verdict | None = Verdict.RETIRE
    elif len(since) >= window:
        outcome = Verdict.RECOVERED
    else:
        outcome = None
        sample += f" (restored at {window} clean)"
    return Assessment(
        strategy_id, state, outcome, fired, (), judged, sample, _vs(judged, expectation)
    )
