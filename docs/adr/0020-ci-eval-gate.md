# 0020 CI eval gate: re-score recorded runs offline, fail on a drop larger than the spread

Status: accepted (2026-12-27, by the maintainer). Previously: proposed (2026-12-25).

## Context
- PROJECT.md 3.4 (decided 2026-12-21): the CI gate re-scores recorded model outputs offline, so CI makes no model
  calls and holds no secrets.
- Run records (`docs/runs/eval-*.json`) store the truth and every prediction of every repeat, so any metric can be
  recomputed without the dataset or a model.
- ADR 0014 already fixes how two configurations are compared: A beats B if mean(A) − mean(B) > max(spread(A),
  spread(B)), with spread = best repeat − worst repeat over at least 3 repeats.
- No eval run is recorded yet (the CORD download awaits approval), so the gate has no real baseline to start with.

## Options
1. **Simplest: re-score only.** CI checks that each record's stored results equal a fresh re-score. It catches a
   metric change without a version bump or a hand-edited record, but never a worse run.
2. **Re-score, then ADR 0014's rule against a pinned baseline**, on the micro field accuracy and each scalar field,
   with an optional exact tolerance (default 0).
3. An absolute floor (for example "field accuracy at least X"). It needs a number we do not have; any value now would
   be invented.
4. Live model calls in CI. Rejected by PROJECT.md 3.4: secrets in CI, cost, rate limits and non-determinism.
5. A significance test (bootstrap or McNemar on per-document outcomes). Defensible, but with 3 repeats and 30
   documents it adds machinery the winner rule does not use, and two comparison rules would disagree at the edges.

## Decision
Option 2, which includes option 1 (`docs/evals/gate.md` has the exact rule and exit codes):
- `python -m intake_evals gate` compares two records: exit 0 pass, 1 regression or stale stored results, 2 refused
  (not comparable under `harness.check_same_sample`, same run, fewer than 3 repeats).
- Per-field accuracy is gated as well as the micro accuracy, so a collapse in one field (say `total`) cannot hide
  behind gains elsewhere. Line items and fully-correct stay reported, not gated, as in ADR 0014.
- Baselines are pinned by run id in `evals/configs/gate.json`; CI (`gate-ci`) gates the newest later run of each
  baseline's configuration and split, and prints "skipped: no recorded baseline" while none is pinned.
- CI gates on the truth stored in the records. Where a CORD snapshot is present the stored truth is also checked
  against it; `--require-dataset` makes a missing snapshot a printed skip.
- The rules baseline runs in CI on synthetic receipt texts only (seconds, no stack); on CORD text it needs the parse
  stack and runs locally.

## Consequences
- **Easier:** a worse recorded run, a metric edit without a version bump and a tampered record all fail CI with no
  secret and no model.
- **Harder:** accepting a regression means moving the baseline in a reviewed diff. Fixture records need regenerating
  after schema, metric or rules changes.
- **Not covered:** a model-mode change without a new recorded run. CI cannot see it; the PR template or review has to
  ask for the run.
- **Regret risk:** with 3 repeats the spread underestimates noise for model modes, so the gate may pass small real
  drops or flag noise. Mitigation: the tolerance knob, and more repeats in the run config.

## Cost
$0 at 1x, 10x and 100x: re-scoring is pure Python over JSON on the free public runners.

## Revisit when
- The first real baseline is pinned (check that the rules baseline's spread is 0, as ADR 0014 expects).
- A model mode's spread makes the gate flaky on re-runs of the same configuration.
- Eval runs move beyond 30 dev documents or 3 repeats.
