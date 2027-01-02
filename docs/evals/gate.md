# The CI eval gate (3.4)

Status: built 2026-12-25; the rule is accepted in [ADR 0020](../adr/0020-ci-eval-gate.md); first baselines pinned 2026-12-28. No number in this file is
a result.

The gate re-scores recorded run records offline and fails a change whose recorded accuracy is worse than its
baseline's. It makes no model call and holds no secret (PROJECT.md 3.4). The code is
`evals/src/intake_evals/gate.py`.

## Commands (from `apps/api`)
```sh
uv run --no-sync python -m intake_evals gate --baseline B.json --candidate C.json [--tolerance 0]
uv run --no-sync python -m intake_evals gate-ci [--config ../../evals/configs/gate.json] [--require-dataset]
```

| Exit | Meaning |
|---|---|
| 0 | `eval gate: PASS`, or a printed skip (`gate-ci` only) |
| 1 | `eval gate: FAIL`: a regression, or a record whose stored results differ from the re-scored ones, or (`gate-ci`, snapshot present) stored truth that differs from the dataset |
| 2 | `eval gate: refused`: no decision. The records are not comparable, were recorded under another metric, normalisation or schema version than the code's, are the same run, have fewer than 3 repeats, score no field, or a file or the config is unreadable |

Every gate output ends with `labels audited` only when both records' overlays are audited, else `labels unaudited`
(CLAUDE.md §4).

## Call provenance (follow-up 611)
Each gated record gets a line with its model calls counted from its predictions (`harness.call_provenance`):
`baseline <run id>: calls replayed N, made in the run M`, the same for the candidate, or `calls replayed unknown` for
a record written before the call-cache marker (unknown, never counted as made in the run). A pinned baseline that was
wholly or partly replayed from the local call cache, or whose provenance is wholly or partly unknown, also gets
`eval gate: warning: baseline <run id> ...` (a workflow warning in `gate-ci`), including a baseline with no later run.
It is a warning, not a failure: the gate re-scores recorded predictions, which a replay does not change, but a pinned
baseline should say whether its outputs were its run's own. The baselines pinned on 2026-12-28 predated the
marker; those pinned on 2026-12-31 carry it, with every model call made in the run. `publish` is stricter: it
refuses a replayed or unknown record (`docs/evals/running.md`).

## The rule
Both records are re-scored from their stored truth and predictions (`harness.compute_results`); the stored summary is
never trusted. For each gated metric, with per-repeat values:

- `drop = mean(baseline) − mean(candidate)`
- `allowed = max(spread(baseline), spread(candidate)) + tolerance`, where spread is best repeat − worst repeat
- **regression if `drop > allowed`**, strictly. A drop equal to the allowance passes.

With tolerance 0 this is ADR 0014's "the baseline beats the candidate". Arithmetic is exact (fractions).

Gated metrics:
- the micro-averaged scalar field accuracy (the winner metric; computed the same way in `metric-v1` and `metric-v2`);
- each scalar field's own accuracy (`subtotal`, `tax`, `service_charge`, `discount`, `total`, `cash`, `change`):
  correct / scored for that field in that repeat. A field with no scored pair in some repeat of either record (no
  truth and no prediction for it anywhere) is printed as "not compared". Spurious values still count against the
  micro accuracy, which is always compared.

Printed but not gated (ADR 0014: they do not decide): the fully-correct rate, item precision and recall, failed calls.

The tolerance is `"0"` in `evals/configs/gate.json` and the CLI default. It is exact (`"0.01"` or `"1/100"`), at least
0 and below 1. Raising it is a decision recorded in that file's history.

## Comparability (exit 2 otherwise)
`harness.check_same_sample`, shared with the winner rule: both records state their split, dataset revision, overlay
version and sha256 (and, on dev, the sample seed), and agree on those, on the metric, normalisation and schema
versions, and on the sample ids and their truth. Those versions must also be the code's (`harness.version_differences`):
the code scores by its own metric and normaliser and reads truth with its own schema, so it never re-scores a record
under rules it was not recorded with. Unlike the winner rule, any split is accepted (both must match) and the two
records may come from different models or modes. The gate also needs at least 3 repeats in each record.

## What CI runs (job `eval-gate`, behind the `backend` path filter, which includes `docs/runs`)
1. **Mechanics on fixture records**: `gate` on the committed fixtures in `evals/tests/fixtures/gate/` must exit 0
   (`candidate-pass.json`), 1 (`candidate-drop.json`) and 2 (`candidate-incomparable.json`).
2. **Rules baseline on synthetic text**: `run` with `rules-synthetic.json` (`intake_evals.synthetic`) runs the real
   rules (`intake_api.baseline.extract_receipt`, the `extract_mode=rules` code) on hand-written receipt texts, then
   `gate` compares the fresh record with `rules-synthetic-baseline.json`. A rules change that scores worse on those
   texts fails here. It costs seconds: no parse, no stack, no model.
3. **The real gate**, `gate-ci`, over `docs/runs/`:
   - refuses (exit 2) if any `eval-*` record there is a test fixture;
   - re-scores **every** `eval-*` record of the code's metric, normalisation and schema versions and fails if any
     differs from its stored results. A record of a **retired** version (listed in `harness.RETIRED_*` by the PR that
     bumped it, with its last commit) is printed as `recorded under ...: not re-scored`, with a workflow warning, and
     skipped, never failed: a version bump must not force an edit of a recorded run (`docs/runs/README.md`). A
     missing, malformed or unknown version is refused (exit 2, `eval gate: FAIL: refused: ...`), never skipped;
   - if `evals/configs/gate.json` pins no baseline, prints **`eval gate: skipped: no recorded baseline`** and a
     workflow notice. CI printed this until 2026-12-28, when the first baselines were pinned (the rules baseline under
     `receipt-rules-v7` and Ollama hybrid and image-first on dev; re-pinned 2026-12-31 to the `receipt-v3`,
     `metric-v2` dev runs; `evals/configs/gate.json`);
   - otherwise, for each pinned baseline, gates the newest later record with the same configuration name, split and
     sample set (a dev holdout record, `docs/evals/dev-holdout.md`, is never a selection-sample baseline's candidate)
     **and the checked-out code's prompt hash** (`gate.current_prompt_sha256`: `extract.prompt_hash` of the input
     mode, or the rules baseline's config hash): a later run under another prompt, such as a control run of an older
     prompt, is never the candidate. A baseline with no later run is re-scored only, and says so; one whose later runs
     are all under another prompt prints `no later run under the current prompt`, names them, adds a workflow
     notice, and is re-scored only.

### The dataset
CI has no CORD snapshot (it is gitignored and never downloaded in CI). The records are self-contained: they store
the truth for every sample they scored, so `gate-ci` gates on that stored truth by default and prints that the truth
was not checked against the dataset. Where the snapshot is present (`$INTAKE_EVALS_CORD_DIR`, a local machine),
`gate-ci` also checks each gated record's stored truth against the snapshot and the current overlay, when the record
names that revision and overlay sha256, and fails on a difference. `--require-dataset` turns a missing snapshot into a
printed skip (`eval gate: skipped: dataset not available`) instead; CI does not pass it, so the real gate is not
skipped once a baseline is pinned.

### The rules baseline on real CORD text
Not run in CI: it needs the snapshot and the parse stack (Docling text of each image through our parse stage,
`docs/evals/running.md`), which CI does not have. Locally, a fresh rules run is gated like any candidate:
```sh
uv run --no-sync python -m intake_evals run --config ../../evals/configs/eval0-dev-rules.json \
  --samples intake_evals.adapters:dev_sample --extractor intake_evals.adapters:rules_extractor
uv run --no-sync python -m intake_evals gate --baseline ../../docs/runs/<baseline>.json \
  --candidate ../../docs/runs/<new>.json
```

## Pinning and moving a baseline
- Pin: add the run id of a recorded `eval-*` run (in the PROJECT.md registry) to `baselines` in
  `evals/configs/gate.json`. One baseline per configuration name, split and sample set.
- A PR that changes extraction records a new run of the configuration it affects; the gate compares it with the
  baseline.
- Accepting a regression: keep the worse run recorded (negative results stay, CLAUDE.md §4), and move the baseline to
  it in the same PR, with the reason in the PR and the registry. The move is visible in the file's history.
- A new overlay, metric, normalisation or schema version makes old baselines incomparable (exit 2 once a later run
  exists): record a new baseline and pin it in the same PR. Old records stay in `docs/runs/` as written.

## Limits
- The gate only sees recorded runs. A change to a model mode (a prompt, say) that comes without a new recorded run is
  not gated: CI cannot call a model. The rules baseline is the exception, on synthetic text only. To make the gap
  visible, `gate-changes --base <ref>` prints a warning (a workflow warning in Actions; exit 0) when the diff from the
  merge base changes a file in `gate.EXTRACTION_PATHS` (prompt and providers, rules baseline, receipt schema, parsed
  text export, the API's and parser's `uv.lock`: a Docling or provider SDK bump, and the parser image's
  `apps/parser/Dockerfile` and `models.sha256`: a base-image or tesseract-ocr bump, or a model change, moves OCR text)
  and adds no `docs/runs/eval-*.json` (a run on the adversarial set or the dev holdout doesn't count); it exits 2 when git cannot give the diff (a shallow clone needs
  the base fetched). It warns, never fails: whether a change can move a score is the PR review's call. The `eval-gate` job runs on
  backend and parser changes alike.
  ```sh
  uv run --no-sync python -m intake_evals gate-changes --base origin/main
  ```
- With 3 repeats and a 30-document sample the spread is a coarse noise estimate; ADR 0020 says when to revisit.

## Fixtures
Everything in `evals/tests/fixtures/gate/` is synthetic (`dataset` "synthetic", purpose "test fixture (not a
result)"): hand-written truth, scripted predictions, a fixed date and clock. `write_record` refuses to write such a
record into `docs/runs/`, and `gate-ci` refuses to run if one is there. Regenerate them after a schema, metric or
rules change makes them stale (step 1 or 2 then fails or refuses):
```sh
uv run --no-sync python ../../evals/tests/gate_fixtures.py
```
Regenerating `rules-synthetic-baseline.json` accepts the current rules' score on the synthetic texts as the new
fixture baseline; do it only when the change is intended.
