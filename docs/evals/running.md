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
   last commit. The schema version names the validator too: a change to what validation accepts or returns, with the
   JSON schema unchanged, bumps `SCHEMA_VERSION` and lists the old one in `RETIRED_SCHEMA_VERSIONS` (receipt-v1 to
   receipt-v2, 2026-12-26; `apps/api/tests/test_schemas.py` pins a validator fingerprint per version and fails
   otherwise). A bump changes `prompt_hash`, so the Gemini call cache misses entries made under the old version.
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
- Pacing: at least `INTAKE_EVALS_MIN_CALL_INTERVAL_S` (default 7.0, a first value) between call starts, repairs
  and retries included. A transient error (HTTP 429, 408, 5xx, a timeout) is retried up to 3 times: after the
  Retry-After header, else the error body's `RetryInfo` delay, when one is sent (up to 300 s; a longer Retry-After
  fails the sample at once), else 10, 20, 40 s with up to 10 % jitter. Still failing: a failed prediction whose
  error is the class and status (for example `ProviderUnavailableError HTTP 429`). Retries are printed to stderr
  (sample id, repeat and error class only). A run of 30 documents x 3 repeats makes at least 90 calls, plus
  repairs and retries.
- Daily quota (follow-up 160): the free tier allowed **20 `generateContent` requests per day per project per
  model** for `gemini-3.6-flash`. Source: the HTTP 429 body of 2026-12-26 (`QuotaFailure` violation, quotaId
  `GenerateRequestsPerDayPerProjectPerModel-FreeTier`, quotaValue "20"; `RetryInfo` retryDelay "74808s", about
  20.8 h); Google does not publish it per model, so check the next 429 rather than this line. A 429 whose body names
  a per-day quota (a quotaId containing `PerDay`), or whose `RetryInfo` delay is over 300 s, stops the run at once,
  with no retry wait (`QuotaExhausted`); so do three samples in a row still at 429 after their retries. The CLI
  prints one line on stderr (the sample and repeat, the quota id and delay, never the body's text, and how to
  resume), writes no record and exits 3: a spent quota is not a measurement.
- Resuming across days (the call cache): every final prediction (a receipt, a `SchemaValidation` failure after the
  repair call, or a provider refusal or bad response) is written to the gitignored `evals/data/cord-v2/calls/`,
  one JSON file per key: sample id, repeat number, provider, `model_requested`, `prompt_sha256`, the sha256 of the
  image bytes, `max_output_tokens`, thinking and the configured prices. A file holds the prediction as it was made
  (receipt, error, latency, tokens, cost, served model, repair calls) and the UTC date of the call; never the image
  or the prompt. The harness calls once per sample per repeat in a fixed order, so the n-th call for a sample is
  repeat n. A quota stop and a transient failure left after the retries are not cached. **To resume, run the same
  command again after the quota resets** (an estimate from that limit: 90 calls at 20 a day is five days, more
  with repairs and retries): cached pairs are returned with no call and only the missing ones are called.
  The record's `configuration.notes` say how
  many predictions came from the cache, per repeat, and the UTC dates of their calls, so a record that spans days
  says so; calls made in the final run are dated from that run's day. A changed prompt, model, image or output
  limit is a miss. A cache entry that does not read back stops the run (`CallCacheError`, exit 3).
- **The same command run again after a complete run is wholly cached**: it returns the same predictions, not new
  repeats. For an independent run, set `INTAKE_EVALS_NO_CALL_CACHE=1` (no cache read or written; a quota stop then
  means starting over) or move the `calls/` folder aside. A quota stop inside a sample (on its repair call, say)
  loses that sample's first call: it is made again on resume.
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
Environment switches for this mode: `INTAKE_GEMINI_MODEL` (required), `INTAKE_EVALS_MIN_CALL_INTERVAL_S` (pacing,
0 to 3600 s), `INTAKE_EVALS_NO_CALL_CACHE=1` (no call cache), `INTAKE_EVALS_CORD_DIR` (the snapshot folder) and
`INTAKE_EVALS_IMAGE_HASHES` (the per-image public list; for tests). Exit codes: 0 record written, 3 stopped with no
record (re-run after the quota resets to resume).

Model choice (2026-12-26, three smoke calls on single public CORD receipts, no record): `gemini-3.7-flash` timed out twice and then answered HTTP 503 on every retry; `gemini-3.5-flash` answered but the reply named `gemini-3.6-flash` as the serving model, so the alias is not a pin; `gemini-3.6-flash` answered as itself. The Eval 0 config requests `gemini-3.6-flash`, and every record keeps both the requested and the served model.
