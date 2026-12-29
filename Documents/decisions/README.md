# Architecture and owner decision records (ADRs)

One file per decision, numbered in the order written: `ADR-NNNN-short-title.md`.
Owner's answer to the 23 Dec 2026 requirements review (OQ-29); the delivery
skill points here (`.claude/skills/sdlc/SKILL.md`, Phase 3).

**What gets an ADR.** A decision that crosses stories, changes what another
story consumes, or that the owner would notice. It is the owner's call. Update
every story it affects in the same commit. A local design choice stays in its
module docstring.

**Status values.** Proposed (waiting for the owner) · Accepted · Superseded by
ADR-NNNN. An accepted ADR is never edited to say something new: write a new one
that supersedes it.

## Index

| ADR | Decision | Status | Date |
|---|---|---|---|
| [ADR-0001](ADR-0001-muhurat-stand-down.md) | The system stands down on the Muhurat special session | Accepted | 23 Dec 2026 |
| [ADR-0002](ADR-0002-phone-access-over-wireguard.md) | The phone reaches the system over WireGuard only | Accepted | 24 Dec 2026 |

Planned once their review questions are settled: the broker-token handover
(OQ-2), where the plan lock is enforced (OQ-6), and what happens when the AI
budget runs out (OQ-3).

## Template

```markdown
# ADR-NNNN: <decision in a few words>

- **Status:** Proposed | Accepted | Superseded by ADR-NNNN
- **Date:** <date> · **Decided by:** the owner · **Source:** <review question, story>
- **Stories affected:** <IDs>, each updated in the same commit

## Decision
<one or two sentences>

## Alternatives rejected
<each, and what it would have cost>

## The failure it prevents
<what goes wrong without it>

## What would make it wrong
<the evidence that should reopen it>
```
