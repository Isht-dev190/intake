# Run records

Every file here is a recorded run, cited by its run ID (the file name) in the PROJECT.md results registry. Files
are written by the tools that ran them and are never edited by hand; a correction is a new run.

- `parse-soak-*.json`: parse soak runs (`scripts/parse_soak.py`) on synthetic documents.
- `eval-*.json`: eval runs (`python -m intake_evals run`, `docs/evals/running.md`). Each holds the truth values of
  the samples it ran on and every model output for them. Records written from 2026-12-28 (wave 16) also say per
  model call whether it was made in the run or replayed from the local call cache (`calls`, `call_provenance`;
  follow-up 87); in earlier records that is unknown, not live. Same `record_format` (`eval-run-v1`): the fields are
  additive and outside `results`, so every earlier record re-scores as before.
- `stopped-eval-*.json`: failure records of eval runs that stopped before finishing (quota, a cache error; follow-up 175). Not results: no accuracy, latency, tokens or cost; `score`, `winner`, `gate` and `gate-ci` refuse or skip them.
- `ollama-probe-*.json`: Ollama exposure probes (`scripts/probe_ollama.py`, `docs/runbooks/ollama.md`; ADR 0004, follow-up 88): checks of the GPU machine's reachability from the development laptop, and the maintainer's answers to the checks only a person can make (`"source": "maintainer"`). They hold no address and make no model call unless `generate_requested` is true (one token). Not eval results: never scored or gated (`gate-ci` and `gate-changes` read only `eval-*.json`).
- `image-check-*.json`: image-use checks of an Ollama model (`python -m intake_evals.image_check`, ADR 0014, follow-up 219): three synthetic one-colour PNGs and the colour the model named for each, for one tag at one digest. No document data; not eval results, never scored or gated. A passing one for the pinned digest is required before an Ollama image-first or hybrid run.
- `scrypt-timing-*.json`: timings of the sign-in password check (`scripts/time_scrypt.py`, ADR 0021, follow-up 111): `sessions.verify_password` at the configured scrypt cost, one call at a time and as many at once as the sign-in pool runs, at least 5 repeats with min, median and max, on the machine its `host` field describes generically. No network, database or secret; not eval results, never scored or gated.
- `label-audit-*.json`: label audits of the CORD v2 ground truth (`python -m intake_evals audit-labels`, `docs/evals/label-audit.md`). They are deterministic checks of the labels, with no model call: not results, and never scored or gated. They quote CORD label values, so the licence section below applies to them as it does to `eval-*` records, and each one carries its `attribution` field.
- `grounding-report-*.json`: the validate rules on an image-first or hybrid Eval 0 record's predictions, exact and with OCR-tolerant grounding (`python -m intake_evals grounding-report`, `docs/evals/running.md`, follow-ups 353 and 500). Deterministic, no model call: not accuracy results, never scored, gated or published. They name their source record (run ID and sha256) and the parsed text's sha256 per sample, and copy the source's `attribution`.
- `paired-comparison-*.json`: a paired bootstrap comparison of two eval records on the same documents by a plan committed before the runs (`python -m intake_evals paired`, `docs/evals/dev-holdout.md`). Recomputed offline from the two records it names (run ID and sha256); per document it holds field counts, no receipt value. Never gated or published.
- `e2e-*.json`: end-to-end slice runs (`scripts/e2e_slice.py`, `docs/runbooks/e2e-slice.md`, roadmap 1.5): a few CORD v2 dev receipts uploaded through the API and processed by the real parse, extract, validate and deliver workers, with the final state, stage timings, extraction runs (model requested and served, digest, prompt hash, tokens, latency, cost), the validation verdict and a metric-v1 per-field comparison per document. An end-to-end smoke, not an eval result: one repeat, no spread, labels unaudited; never scored or gated (`gate-ci` and `gate-changes` read only `eval-*.json`). No Ollama address, only its class. They hold model outputs derived from CORD documents (the labels only as per-field statuses), so the licence section below applies and each carries its `attribution` field. A record with `provider.fake` true is a test of the script, not a model run.
- `browser-check-*.json`: browser smokes of the web app's screens (`tools/browser-check/check_screens.py`, its `README.md`): per screen the HTTP status, console and page errors, failed requests, 4xx/5xx responses and cheap markup and keyboard checks, in the local Chrome (headless), with the commit, dirty flag, Chrome version and viewport. A browser smoke, not an accessibility audit; not eval results, never scored or gated. No page text beyond error messages and element descriptions; the screenshots stay in the gitignored `tools/browser-check/screenshots/`.

Working tree (follow-up 523): each recorder keeps its old dirty flag (`working_tree_dirty`, or `tree_dirty` in
`e2e-*` and the showcase snapshot's `source`) with its old meaning, any change at all, untracked files included,
dirty when git fails. Records written from 2026-12-28 (wave 16) by `intake_evals run` (and its failure records),
`audit-labels`, `intake_evals.image_check`, `e2e_slice.py`, `export_recorded.py`, `parse_soak.py`,
`probe_ollama.py` and `time_scrypt.py` add `working_tree` (`intake_evals.tree_state`): tracked changes and
untracked paths apart, only untracked records named (a file directly in `docs/runs/` or `docs/incidents/` with a
recorder's name, `tree_state.RECORD_NAME`; any other file there counts as an other untracked path), `verified: false`
with nulls when git did not answer. Its `dirty` is false when only other runs' records are untracked.
`browser-check-*` record version 2 does the same in its own fields.

## Licence of `eval-*` records
The repository's licence (FSL-1.1-ALv2, `LICENSE`, ADR 0005) covers the project's own work. It does not cover the
CORD v2 content inside `eval-*` records:

- The truth values are CORD v2 labels by NAVER Clova AI, licensed under CC BY 4.0
  (https://creativecommons.org/licenses/by/4.0/), mapped to Intake's receipt schema and changed only by the label
  overlay the record names (`docs/evals/dataset.md`). They stay under CC BY 4.0.
- The recorded model outputs are derived from CORD documents. Our policy (ADR 0016; a policy, not a legal
  conclusion) is that they carry the same CC BY 4.0 attribution.
- Each record states its attribution in its `attribution` field, with the dataset revision and overlay version it
  used. Reuse of these values needs that attribution.
