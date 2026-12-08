# Verification pipeline: decisions taken for the dry run

## Evidence tiers (the spec names tiers 1-5 but does not define them)

| Tier | Evidence type | Meaning |
|---|---|---|
| 1 | exec | Output of a command run in the Verifier sandbox (code, --help, help(), package metadata, PyPI JSON API). |
| 2 | file, official_doc | A sandbox file at path:line; official documentation of the project the claim is about. |
| 3 | primary_web | Standards body, government site, or the original publisher of the fact. |
| 4 | primary_web | An official source that is not the original publisher. |
| 5 | none | Model memory. Never yields VERIFIED. |

G7 enforces type<->tier consistency (exec=1, file/official_doc=2, primary_web=3-4, none=5).

## Status rules as enforced by G7 (beyond the spec's text)

- behavior needs exec evidence (G5 re-runs it): "run each claimed code path with a real input".
- number from the web needs two independent primary sources: two URLs in `ref`, separated by ` | `, on different hosts.
- Every VERIFIED/CONTRADICTED entry's evidence must reproduce mechanically: exec is re-run (G5) and the excerpt must be in its output; file excerpts must be at the cited lines; web excerpts must be on the cited page. Non-reproducing evidence is downgraded to UNVERIFIED.
- Web evidence must come from `verification/allowlist.txt`.
- A CONTRADICTED entry needs tier 1-3 evidence (a correction needs tool output or a tier 1-3 source).

## Ledger extensions (documented; the schema allows only these extra keys)

- `quote`: verbatim span of the artifact the claim was extracted from. When the quote leaves the artifact, G7 sets REMOVED, and a CONTRADICTED claim must first carry root_cause + countermeasure (JIDOKA), or G7 fails.
- `supersedes`: on a JIDOKA correction, the id of the CONTRADICTED claim it replaces.
- `history`: append-only list of {at, by, status, note}; metrics read the first Verifier verdict from it.

## Isolation

- Verifiers work in `../sut`, a mirror of the code where every `*.md` is replaced by a placeholder, with no `verification/` and no `scripts/`. They cannot read the artifact.
- Verifiers and Extractors write their JSON to `../outbox/<run>/`; `scripts/pipeline.py apply` copies verdicts into the ledger exactly as written. The Builder never sets a status.
- The seed manifest lives in `../private/` and is given only to the Auditor, after verification.

## Spec ambiguity resolved

- `extraction_recall` as written ("claims the Auditor found that the Extractor missed / all claims the Auditor found") is a miss rate, yet the threshold says "below 0.9: pause". Computed here as 1 - missed/found, so that the threshold reads correctly.
- `detection_recall` counts a seed as caught only when its Verifier returned CONTRADICTED. `detection_recall_pipeline` also counts seeds a gate caught (e.g. G6 on missing paths). The threshold applies to the Verifier-only figure.
- `hallucination_rate` counts first-pass CONTRADICTED among original claims (corrections excluded).

## Gate change G-0001 (owner-approved 19 Nov 2026)

- G5 skips the exec evidence of a VERIFIED/CONTRADICTED claim whose `quote` is no longer in its artifact (the same test G7 uses before setting REMOVED in that run). Skipped ids are listed in `.gates/g5.json` under `skipped_quote_gone`. Before this change the first gate run after a correction failed once.
- The ledger may hold one non-claim row kind, `kind: "gate_change"`, with exactly `id` (G-####), `kind`, `at`, `gate`, `approver`, `reason`, `files` ({path: {before, after}} sha256). G7 validates these rows strictly; `verdict`, metrics, `sample` and claim ids count claim rows only. Every later change to gate code adds one such row and re-freezes `gates_freeze.json`.

## This repository (installed 7 Dec 2026)

Installed from the dry run of 19 Nov 2026 (`_audit/verification_dryrun_2026-11-19/`,
gitignored), whose thresholds are `thresholds.json` (calibrated there) and whose
Verifier instructions are v3 (`verifier_instructions.txt`, paths per milestone).

- Tools: `scripts/gates.sh` (G1-G7 + verdict), `scripts/verification/gatekeeper.py`,
  `scripts/verification/pipeline.py` (sut, append, apply, add-claim, jidoka, sample,
  metrics). Run from the repository root.
- G1-G4 are CI's commands from `Code/` in the constrained venv, Docker required;
  G4 is also /sdlc Phase 8's full gate. G6 checks the ledger's artifacts only.
  Adaptations: ledger rows G-0002..G-0004, awaiting the owner's sign-off.
- The Verifier sandbox (`pipeline.py sut --sut <dir> --venv`, outside the repo)
  mirrors `Code/`: every `*.md` withheld, every Python artifact's docstrings and
  comments withheld with line numbers kept. Its venv puts the sandbox `src` first
  and borrows the constrained venv's packages, so `.venv/Scripts/python` there
  runs the sandbox's code.
- Artifacts are the prose a milestone adds: design records (module docstrings)
  and the documents. Code is the system under test, not an artifact.
- Seeded errors (5 per milestone) go in `verification/milestones/<id>/seeded.md`;
  the seed manifest stays outside the repo until the Auditor has run.
- Not high-stakes (no Reviewer) unless the story touches security, money movement,
  legal, medical or deployment; the report says which and why.
