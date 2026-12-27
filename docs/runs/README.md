# Run records

Every file here is a recorded run, cited by its run ID (the file name) in the PROJECT.md results registry. Files
are written by the tools that ran them and are never edited by hand; a correction is a new run.

- `parse-soak-*.json`: parse soak runs (`scripts/parse_soak.py`) on synthetic documents.
- `eval-*.json`: eval runs (`python -m intake_evals run`, `docs/evals/running.md`). Each holds the truth values of
  the samples it ran on and every model output for them.
- `stopped-eval-*.json`: failure records of eval runs that stopped before finishing (quota, a cache error; follow-up 175). Not results: no accuracy, latency, tokens or cost; `score`, `winner`, `gate` and `gate-ci` refuse or skip them.
- `ollama-probe-*.json`: Ollama exposure probes (`scripts/probe_ollama.py`, `docs/runbooks/ollama.md`; ADR 0004, follow-up 88): checks of the GPU machine's reachability from the development laptop, and the maintainer's answers to the checks only a person can make (`"source": "maintainer"`). They hold no address and make no model call unless `generate_requested` is true (one token). Not eval results: never scored or gated (`gate-ci` and `gate-changes` read only `eval-*.json`).
- `image-check-*.json`: image-use checks of an Ollama model (`python -m intake_evals.image_check`, ADR 0014, follow-up 219): three synthetic one-colour PNGs and the colour the model named for each, for one tag at one digest. No document data; not eval results, never scored or gated. A passing one for the pinned digest is required before an Ollama image-first or hybrid run.
- `scrypt-timing-*.json`: timings of the sign-in password check (`scripts/time_scrypt.py`, ADR 0021, follow-up 111): `sessions.verify_password` at the configured scrypt cost, one call at a time and as many at once as the sign-in pool runs, at least 5 repeats with min, median and max, on the machine its `host` field describes generically. No network, database or secret; not eval results, never scored or gated.
- `label-audit-*.json`: label audits of the CORD v2 ground truth (`python -m intake_evals audit-labels`, `docs/evals/label-audit.md`). They are deterministic checks of the labels, with no model call: not results, and never scored or gated. They quote CORD label values, so the licence section below applies to them as it does to `eval-*` records, and each one carries its `attribution` field.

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
