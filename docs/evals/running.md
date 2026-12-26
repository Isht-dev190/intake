# Running Eval 0 (section 3.3)

No number in this file is a result. Results live in the run records (`docs/runs/eval-<id>.json`) and the
PROJECT.md registry.

## What a run does
- `--samples intake_evals.adapters:dev_sample` loads the seeded 30-document dev sample (ADR 0016) from the
  unpacked snapshot; `intake_evals.adapters:test_split` loads all of test. The snapshot folder is
  `$INTAKE_EVALS_CORD_DIR` (default `evals/data/cord-v2/raw/<pinned revision>`; the folder must carry the pinned
  revision's name).
- `--extractor intake_evals.adapters:rules_extractor` runs the rules baseline on the Docling text of **our** parse
  stage. Before the timed repeats it imports each image in-process with the dataset importer
  (`intake_api.importer`: the `importer` role, the `public-samples` tenant, the importer's own object-store keys
  with `Write:uploads` only; ADR 0017), which also queues the parse job. Re-importing the same bytes returns the
  existing document. It polls the document as `importer` until it is past `received`, and reads its
  `parsed_text` artefact as the `extract` role scoped to `public-samples` (its database role and object-store keys
  from `infra/local/credentials/extract`, ADR 0013; `importer` has no artefact rights). The text is cached in the
  gitignored `evals/data/cord-v2/parsed/` per sample id, image sha256, parser version and text export (the
  sha256 of `apps/parser/src/intake_parser/child.py` and `intake_api/parse.py` as checked out), so the repeats
  and later runs reuse one parse; an edit to either file is a cache miss. The API does not need to run.
- The run fills `parser_version` (the artefact's producer) and `prompt_sha256` (`baseline.config_hash()`) into
  the config, and checks the config's revision, overlay version, seed and `model_requested` against what it
  found; a mismatch stops the run before any call. The config also takes `overlay_sha256` and `labels_audited`
  from the loaded overlay (`CordSplit`): `winner` refuses a record without the sha256, and a record without
  `labels_audited: true` prints "labels unaudited". Parse provenance (artefact sha256 per sample, OCR engine,
  client-observed parse wall time, documents dead at parse) goes into the record's `configuration.notes`.
- The record names its commit (`pipeline_sha`, with the dirty flag): a run that is not a test fixture stops before
  any call when git cannot give the SHA. A model mode that extracts through the extract worker must start it with
  `INTAKE_PIPELINE_VERSION=$(git rev-parse --short HEAD)`: a prediction whose `extraction_runs` row carries the
  default `dev`, or another commit's SHA, stops the run at its first call and writes no record (follow-up 41).
- A run that is not a test fixture needs at least 3 repeats and the purpose its split allows: `"selection only
  (dev)"` on dev, `"published (test)"` on test (`harness.PURPOSE_FOR_SPLIT`; PROJECT.md §12, ADR 0014). Anything else
  stops the run before any call.
- Tokens and cost are recorded per repeat with their spread (best minus worst repeat), as accuracy and latency are;
  the registry's token and cost columns take the mean and that spread.
- A document dead at parse is a failed prediction (error `DocumentDeadError`), with the measured time the
  extractor took to return it as its latency (no extraction runs). An unreachable database or object store, or a
  document not parsed within 600 s, stops the run and writes no record.
- CORD documents land in the **`public-samples` tenant**, flagged `is_public_sample` by the schema: the API's
  local-dev tenant never sees them, and the provider data guard (ADR 0004) treats them as public. The rules
  baseline calls no model.

## Commands (from the repo root unless stated)
1. Fetch the snapshot, **once the maintainer approves the download** (`docs/evals/dataset.md`):
   ```sh
   cd apps/api && uv run --with pyarrow python ../../scripts/fetch_cord.py
   ```
2. Start the stack (README "Run it locally"):
   ```sh
   (cd apps/api && uv run intake-dev credentials)   # adds keys for new services, rotates nothing
   docker compose up -d --build        # db, object store, parser, parse driver
   cd apps/api && uv run intake-db setup
   ```
   If `intake-dev credentials` added a service's keys, restart the gateway: `docker compose restart s3`. Do
   **not** start an extract worker in a model mode for this run: each import queues extract after parse, and such
   a worker would call a model on every CORD document (public samples pass the data guard). Leave extract stopped
   (documents wait at `parsed`) or run it as `INTAKE_EXTRACT_MODE=rules uv run intake-worker extract`.

   To import files by hand (prints `imported` or `exists`, the document id and the hash prefix; the label is
   stored in `documents.source_label` on new documents, and a re-import keeps the first label):
   ```sh
   uv run --no-sync python -m intake_api.importer --label cord-v2@<revision> <files...>
   ```
   (`uv run intake-import ...` once the venv is re-synced with the new script entry.) A document whose stage
   went dead (a re-import returns it as it is) is run again with
   `uv run --no-sync python -m intake_api.importer --retry <document-id>`.
3. Run the rules baseline on the dev sample (from `apps/api`; `intake_evals` is a locked dev dependency of the
   API's environment, installed by `uv sync`). On Windows the running API holds files in the same venv, so if
   `uv run` wants to sync, sync before step 2 or add `--no-sync` here:
   ```sh
   uv run python -m intake_evals run \
     --config ../../evals/configs/eval0-dev-rules.json \
     --samples intake_evals.adapters:dev_sample \
     --extractor intake_evals.adapters:rules_extractor
   ```
   Parsing is one document at a time; the parse-soak records in `docs/runs/` (for example
   `parse-soak-20261224-103349`) hold the measured time per synthetic document, a measurement, not a result. A
   second run reads the cache. To pin the parser, set `INTAKE_EVALS_PARSER_VERSION` to the `parser_version` of an
   earlier record.
4. Re-score the record offline (no stack needed) and check it matches:
   ```sh
   uv run python -m intake_evals score ../../docs/runs/eval-<id>.json
   ```
   A record of a retired metric, normalisation or schema version (`harness.RETIRED_*`) is not re-scored
   (`NotRescorable`, "recorded under ...: not re-scored"): check out the commit it names (`pipeline_sha`) to re-score
   it. A version that is neither the code's nor retired is an error (`UnknownVersion`, exit 2). A PR that bumps a
   version, or edits `receipt.py` so the schema sha256 changes, adds the old value to the `RETIRED_*` map with its
   last commit.
5. Add the run ID to the PROJECT.md results registry, marked "dev, selection only" (ADR 0014).
6. Gate the new record against its baseline (`docs/evals/gate.md`): exit 0 pass, 1 regression, 2 not comparable.
   ```sh
   uv run python -m intake_evals gate --baseline ../../docs/runs/<baseline>.json --candidate ../../docs/runs/eval-<id>.json
   ```
   To make a recorded run the CI baseline for its configuration and split, add its run ID to `baselines` in
   `evals/configs/gate.json`; CI's `gate-ci` then gates every later run of that configuration against it.
