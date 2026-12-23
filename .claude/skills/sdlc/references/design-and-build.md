# Phases 3-4 in full: architecture and development

Moved from SKILL.md on 21 Dec 2026 (E23-S12), unchanged.

## Phase 3 — Architecture

You are the architect. The question is **"what does this make hard later".**

### Design record

For anything beyond a local change, write down — in the module docstring or an
ADR — four things. A decision that crosses stories, changes what another story
consumes, or that the owner would notice is an ADR in `Documents/decisions/`
(numbered, listed in its README) and the owner's call, and every story it
affects is updated in the same commit. A decision taken only in code (never
storing the broker token) left a downstream story asking for a store that
cannot exist.

- **The decision**, in one sentence.
- **The alternative rejected**, and what it would have cost.
- **The failure it prevents**, concretely.
- **What would make this decision wrong**, so a future reader can tell whether
  it still holds.

### Structure over discipline

Reach for the highest rung available:

| Strength | Mechanism |
|---|---|
| Strongest | The dangerous state cannot be represented |
| | Construction validates (holding the object proves the property) |
| | A runtime check that raises |
| | A test asserts it |
| Weakest | A comment says so |

If you write a warning comment, ask what it would take to move one rung up.

### Architecture review checklist

- **Layering** — does anything lower import something higher? Run the import
  graph, do not eyeball it.
- **Purity** — can this path reach I/O, a clock, or randomness? If it must be
  replayable, assert that structurally.
- **Capability** — does the thing you consume actually produce what you plan
  to read? Bind to real capability at load time, loudly.
- **Schema fit** — do the names and values you are about to persist fit the
  columns? Check widths.

  > `decision_log.stage` is `String(28)`. Three of the fourteen risk-check
  > names in the architecture doc are longer. Using them would have failed the
  > audit insert *at the moment a rejection happened* — precisely when the
  > record is wanted.

- **Absence** — is every "missing value" path modelled explicitly rather than
  defaulted? `or 0`, `or False` and `except: pass` are where unknown silently
  becomes fine.

**Exit gate:** design record written; the dangerous states are unrepresentable
or guarded; no new cycle; no undeclared capability.

---

## Phase 4 — Development

### Order of work

1. **Types and contracts first** — they constrain everything downstream.
2. **The failing probe** for the riskiest claim.
3. The implementation.
4. **The control test** (see QA-1).
5. Wiring, last.

### Non-negotiable invariants

Enforced in code, tested under `tests/security/` — `test_safety_invariants.py`
and its neighbours (`test_strategy_execution_safety.py` carries 3 and 5).
Wanting to relax one means you have probably found a design conflict — stop
and raise it.

1. `Recommendation` never gains a sizing field.
2. Hard bounds in `common/config.py` are code, not configuration.
3. No `eval`, `exec` or dynamic import in the strategy path, ever.
4. Secrets never render — `SecretString`, and nothing else, holds a credential.
5. Every position has a stop and a time exit.
6. **Fail closed.**

Plus: `Decimal` for all money; timezone-aware UTC everywhere with IST only at
display and market-hours boundaries; bars aligned to the 09:15 session start;
per-stock square-off deadlines.

**Exit gate:** `ruff check .`, `ruff format --check .`, `mypy src` all clean —
CI's exact commands, over the whole tree (a narrower lint missed a migration).
