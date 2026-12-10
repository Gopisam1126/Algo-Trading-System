"""Arithmetic over finished trades that more than one control reads.

**A losing streak has one definition.** The daily consecutive-loss latch
(``execution.day_ledger``) and the strategy degradation monitor
(``strategy.degradation``, E12-S10) both count one. Two copies would drift -
a scratch extending the streak in one and ending it in the other - and the
monitor would then disagree with the halt about the same trades: the SIT-001
shape, a label contradicting the control. Both call :func:`losing_streak`.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

__all__ = ["losing_streak"]


def losing_streak(nets: Iterable[Decimal]) -> int:
    """Trades that lost money, counted back from the LAST until one made money.

    ``nets`` are results net of charges, in the order the trades finished
    (oldest first). Break-even neither extends nor ends the streak: a trade
    exited at its entry price lost its charges, but whether it was a loss is
    the sign of the net, and zero is neither.
    """
    streak = 0
    for net in reversed(list(nets)):
        if net > 0:
            break
        if net < 0:
            streak += 1
    return streak
