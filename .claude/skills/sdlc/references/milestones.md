# The verification pipeline - at a milestone's close

**What it checks.** The per-story lifecycle checks the CODE: the four QA rounds,
the gate, mutation and SIT. Nothing in it checks the PROSE a story writes:

- module docstrings that record a design decision;
- the documents' statements about what the system does;
- the facts quoted from an exchange or a vendor.

That is where "things that turned out false" begin. The verification pipeline
checks that prose.

- The builder never certifies its own claims.
- Claims are extracted from a milestone's artifacts.
- Each claim goes to a Verifier with no shared context. The Verifier works
  in a sandbox where every `*.md`, docstring and comment is withheld, and must
  reproduce its evidence: re-run commands, cite file lines, use allow-listed
  primary sources.
- Seeded errors measure whether the Verifiers catch what is wrong.
- A CONTRADICTED claim stops the line (JIDOKA). It needs a root cause and a
  countermeasure before it can be corrected.

**Where it lives.** These are in the repository, installed 7 Dec 2026:

- `scripts/gates.sh` - G1-G7 and the milestone verdict;
- `scripts/verification/gatekeeper.py`;
- `scripts/verification/pipeline.py` - `sut`, `append`, `apply`, `add-claim`,
  `jidoka`, `sample`, `metrics`;
- `verification/` - the ledger, the thresholds, and the Verifier, Reviewer and
  Auditor instructions.

`verification/README.md` holds every decision the pipeline runs by. It covers
the evidence tiers, the status rules G7 enforces, the ledger extensions, the
isolation and the gate changes. Read it before a run. The dry run that
calibrated the thresholds is in `_audit/verification_dryrun_2026-11-19/`
(git-ignored).

**When.** Once per milestone, after its last story is `QA-Success` and before
that run's Phase 12 report. A milestone is what `next_story.py --milestone`
names. M1 is the first full paper-trading day. Not per story: a Verifier costs
about 40k tokens and there is one per claim. E07-S04's 127 claims would have
cost more than the story did. The per-story gates are what a promotion needs.
The pipeline answers a different question, once per milestone: is what we
WROTE about the milestone true?

It has run once, on E07-S04 (8 Dec 2026). That run had 127 claims, all 5 seeds
caught and 0 of 12 audited claims escaped (`verification/metrics.json`). It
also found real errors in the documents, which were corrected.

**How, in outline.** The order and the details are in `verification/README.md`:

1. Build the Verifier sandbox outside the repo with `pipeline.py sut --sut
   <dir> --venv`. It mirrors `Code/` with the prose withheld and runs the
   sandbox's own `src`.
2. Extract the claims from the prose the milestone added: its design records
   and documents. Code is the system under test, not an artifact.
3. Seed 5 errors in `verification/milestones/<id>/seeded.md`. The seed
   manifest stays outside the repo until the Auditor has run.
4. Run one Verifier per claim. Apply their verdicts exactly as written
   (`pipeline.py apply`). The builder never sets a status.
5. Run `SUT_DIR=<dir> scripts/gates.sh`. Every gate runs even after a failure.
   Compare the metrics with `verification/thresholds.json`.
6. Correct each CONTRADICTED claim through `pipeline.py jidoka`. Record the
   findings in `QA Results` like SIT defects, commit the corrections (no
   trailer), and put the verdict in the Phase 12 report.

**Rules that are not negotiable:**

- **Never edit `scripts/gates.sh`, `scripts/verification/gatekeeper.py` or
  `verification/allowlist.txt` as part of /sdlc work.** A change to any of them
  needs the owner's explicit approval and a `gate_change` row in
  `verification/ledger.jsonl`, and the gates are then re-frozen. A general "do
  what is needed" is not that approval.
- **Never edit `gates.sh` while it runs.** bash reads the file as it goes.
- Still awaiting the owner's sign-off: gate changes G-0002..G-0004, and 6
  UNVERIFIABLE claims from E07-S04. Name them in the Phase 12 report of any
  milestone run until they are signed.
- High stakes means a Reviewer as well. That applies when the milestone
  touches security, money movement, legal, medical or deployment, and the
  report says which and why. M1 touches money movement and deployment.
