# E07-S04 seeded test artifact

A test artifact for the verification pipeline: it mixes planted false
statements with true controls, so the milestone can measure whether the
Verifiers catch errors. It documents nothing; it is not read by the system.

A survivor whose score carries no direction is not ranked; `excluded` names it with the reason "no direction: the trend has no majority".

`universe.final_watchlist_size` may not exceed `universe.shortlist_size`: a configuration that sets it larger is refused at load.

`Code/src/algotrader/premarket/scoring.py` defines the class `TradeabilityReader`.
