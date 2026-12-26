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

## Gemini in image mode (`gemini_image_extractor`)
- What it does: each CORD PNG goes straight to Gemini, as stored (original resolution; no parse step, so not the
  parse stage's page images), with the extract stage's image-mode request (`intake_api.extract.model_request`),
  its reply validation (`validate_completion`) and its one repair call (`repair_request`, ADR 0015). The calls
  are made in-process by the eval, not through the extract worker: nothing is written to `extraction_runs`, and
  no stack (database, object store, parser) is needed. The record's `prompt_sha256` is `prompt_hash("image")`;
  `parser_version` stays null.
- Data guard (ADR 0004): every sample goes through `ProviderRouter.choose` with `is_public_sample=True` (CORD v2
  is a public dataset). The free tier allows human review, so a non-public input is refused before any call.
- Key and model: the extract service's provider settings (`providers.load_provider_settings("extract")`). The
  key is the file `intake_gemini_api_key` in the extract service's credentials folder (gitignored), or
  `INTAKE_GEMINI_API_KEY`; never print it or paste it into a command line that is logged. Set
  `INTAKE_GEMINI_MODEL` (env, or the file `intake_gemini_model` in the same folder) to the config's
  `model_requested`; a different model stops the run before any call. Leave `INTAKE_GEMINI_COST_PER_1K_*` at 0 on
  the free tier: with the default $0 spend caps a priced call is refused (`SpendEstimateOverCap`, a failed
  prediction). The eval's per-day total is its own spend only (its calls are not in `extraction_runs`).
- Thinking: the config's `thinking: false` means no thinking config is sent (the provider refuses
  thinking-on for Gemini), so the model's own default applies; thought tokens are counted as output tokens.
- Pacing (the free tier's limits are not published): at least `INTAKE_EVALS_MIN_CALL_INTERVAL_S` (default 7.0)
  between call starts, repairs and retries included. A transient error (HTTP 429, 408, 5xx, a timeout) is
  retried up to 3 times: after the Retry-After when one is sent (up to 300 s; a longer one fails the sample at
  once), else 10, 20, 40 s with up to 10 % jitter. Still failing: a failed prediction whose error is the class and
  status (for example `ProviderUnavailableError HTTP 429`). Three samples in a row still at 429 stop the run with no
  record (`QuotaExhausted`): a spent daily quota is not a measurement. Retries are printed to stderr (sample id
  and error class only). A run of 30 documents x 3 repeats makes at least 90 calls, plus repairs and retries.
- Latency is the time inside the model calls (every attempt and the repair); pacing and backoff waits are not
  counted. A request over Gemini's 20 MB inline limit (the base64 image plus prompt and schema) is a failed
  prediction `ImageTooLarge` and is never sent; nothing is downscaled. An image that is not PNG is
  `UnsupportedImageType`. Both are listed in the record's notes.

From `apps/api`, with the snapshot fetched:
```sh
INTAKE_GEMINI_MODEL=gemini-3.6-flash uv run --no-sync python -m intake_evals run \
  --config ../../evals/configs/eval0-dev-gemini-image.json \
  --samples intake_evals.adapters:dev_sample \
  --extractor intake_evals.adapters:gemini_image_extractor
```

Model choice (2026-12-26, three smoke calls on single public CORD receipts, no record): `gemini-3.7-flash` timed out twice and then answered HTTP 503 on every retry; `gemini-3.5-flash` answered but the reply named `gemini-3.6-flash` as the serving model, so the alias is not a pin; `gemini-3.6-flash` answered as itself. The Eval 0 config requests `gemini-3.6-flash`, and every record keeps both the requested and the served model.
