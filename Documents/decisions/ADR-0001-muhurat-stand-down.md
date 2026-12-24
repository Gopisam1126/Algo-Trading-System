# ADR-0001: The system stands down on the Muhurat special session

- **Status:** Accepted
- **Date:** 23 Dec 2026 · **Decided by:** the owner · **Source:** SPRINT02 Q5;
  E04-S07 task 3 and Build Concerns; confirmed in the requirements review,
  OQ-4 ("stand down as now")
- **Stories affected:** E04-S07 (calendar). No other story reads special
  sessions.

## Decision

The system does not trade the Muhurat session NSE holds on Diwali. That day's
regular session is a holiday, and the special session is treated as closed.
`config/nse_holidays.yaml` lists it under `special_sessions` with
`trade: false`. Setting `trade: true` stops the system at load with
`HolidayDataError`, because a Muhurat session is not modelled
(`common/calendar.py`, `_reject_unimplemented_special_sessions`).

## Alternatives rejected

- **Trade it.** It would need the session's own hours modelled, and its timings
  are announced late (2027's are still "to be announced"). It is about an hour
  long, with liquidity and spreads unlike every session the strategies were
  validated against.
- **A `trade:` flag that does nothing.** This was the state before the load
  check: the field read as though it worked. A setting that misstates its
  own effect invites a decision it cannot carry out.

## The failure it prevents

Trading a session no strategy was tested against. It also prevents a later
"fix" that teaches the calendar the session and quietly starts trading it.

## What would make it wrong

The owner choosing to trade Muhurat, after its hours are modelled and the
strategies are validated on its conditions. Note for the 2027 list: Muhurat
falls on Friday 29 Oct 2027, not a Sunday. That date must be in `holidays` as
well as `special_sessions`. The function's docstring ("which falls on a
Sunday") must be corrected when the 2027 list is added (E04-S07).

**Applied 24 Dec 2026 (E04-S07).** Both are done, and the loader now refuses a
special session on a weekday that `holidays` does not close
(`_require_special_sessions_closed`).
