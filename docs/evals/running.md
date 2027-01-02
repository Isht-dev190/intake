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
  with `Write:uploads` only; ADR 0017), which also queues the parse job. The importer holds its documents at
  `parsed` (`documents.hold_at_parsed`, migration 0028): no extract job follows the parse. Re-importing the same
  bytes returns the existing document, whose parse came from whatever parser ran then, so on a parse-cache miss
  it is never read: the image is **re-parsed** instead (`Importer.reparse_file`, CLI `intake-import --reparse`),
  which sends the same document back to `received` at a new generation with its own parse job, and only that
  generation's text is used (`ExtractRoleReader` refuses an artefact of any other generation, follow-up 430).
  This is how the eval reads a rebuilt parser's text for images already imported (for example the 30 dev ids
  after follow-up 144). Older generations and their artefacts are kept, never deleted (follow-up 327).
  It polls the document as `importer` until it is past `received`, and reads that generation's
  `parsed_text` artefact as the `extract` role scoped to `public-samples` (its database role and object-store keys
  from `infra/local/credentials/extract`, ADR 0013; `importer` has no artefact rights). The text is cached in the
  gitignored `evals/data/cord-v2/parsed/` per sample id, image sha256, parser version and text export (the
  sha256 of `apps/parser/src/intake_parser/child.py` and `intake_api/parse.py` as checked out), so the repeats
  and later runs reuse one parse; an edit to either file is a cache miss. The API does not need to run.
  The text itself comes from the **running parser image's** `child.py`, not the checked-out one, so the child
  reports a SHA-256 of its own source in the parser version (`+src.<12 hex>`, line endings normalised to LF), and
  a parse whose `+src.` differs from the checked-out `child.py` (`adapters.child_source_digest`) stops the run
  (`ParseCacheError`, nothing cached): rebuild the parser (`docker compose build parser parse-driver`, then
  `docker compose up -d parser parse-driver`) and run again. Cache entries of another `+src.` are a miss.
- The run fills `parser_version` (the artefact's producer) and `prompt_sha256` (`baseline.config_hash()`) into
  the config, and checks the config's revision, overlay version, seed and `model_requested` against what it
  found; a mismatch stops the run before any call. The config also takes `overlay_sha256` and `labels_audited`
  from the loaded overlay (`CordSplit`): `winner` refuses a record without the sha256, and a record without
  `labels_audited: true` prints "labels unaudited". Parse provenance (artefact sha256 per sample, OCR engine,
  client-observed parse wall time, documents dead at parse) goes into the record's `configuration.notes`.
- The record names its commit (`pipeline_sha`, with the dirty flag): a run that is not a test fixture stops before
  any call when git cannot give the SHA. `working_tree_dirty` keeps its old meaning (any change, untracked files
  included; dirty when git fails); `working_tree` (follow-up 523, `intake_evals.tree_state`) keeps them apart:
  `dirty_tracked`, `untracked_count`, `untracked_other_count` (paths that are not a record),
  `untracked_records` (records only: a file directly in `docs/runs/` or `docs/incidents/` with a recorder's name,
  `tree_state.RECORD_NAME`, such as `eval-<ts>-<hex>.json`; no other untracked path is named, and any other file
  in those folders counts as other) and `dirty` (a tracked change or an untracked path that is not a record), with `verified: false` and nulls when git did not answer:
  unknown, not clean. An earlier run's untracked record alone leaves `dirty` false. Records written before it have
  no `working_tree`; nothing scores or gates on either (the gate prints the old flag, publish stores it). A
  model mode that extracts through the extract worker must start it with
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
- A run an extractor stops (`harness.StopRun`: a spent daily quota, a call-cache entry that does not read back)
  writes no run record but a **failure record** in the out dir (follow-up 175): `docs/runs/stopped-eval-<id>.json`,
  format `eval-run-stopped-v1`, `status: "stopped"`, purpose `failed: <stop class>`. It holds the configuration,
  the commit and dirty flag, the stop class, where it stopped (sample and repeat, or `prepare`), the quota ids and
  retry delay the provider named (identifiers only, never the body's text), the calls the extractor attempted in
  this run and its cache hits (null when an extractor does not report them), the outcome class of every
  prediction made so far (`extracted` or the error class) with their counts, and the served models seen. No
  receipt, truth, accuracy, latency, token or cost figure: a stopped run is not a measurement, and the registry
  cites it only as a failed attempt. `score`, `gate` and `winner` refuse it (exit 2; `harness.StoppedRunRecord`),
  `gate-ci` lists it as skipped and gates nothing on it, and `gate-changes` does not count it as a new recorded
  run (it is not `eval-*.json`). A test fixture's failure record never goes in `docs/runs/`. The CLI exits 3 with
  one line on stderr naming the record's path.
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
   If `intake-dev credentials` added a service's keys, restart the gateway: `docker compose restart s3`.
   Imports and re-parses **stop at `parsed`** unless asked (`documents.hold_at_parsed`, migration 0028): no
   extract job is queued for them, so a running extract worker, in a model mode too, makes no call for the eval's
   documents (public samples pass the data guard, so this hold is what keeps a model-mode worker off them). The
   parse-only eval (the rules baseline, and the in-process text and hybrid modes, which read only `parsed_text`)
   needs nothing more. Migration 0029 also refuses extract for a held document in the database itself (so
   `--retry` can't queue it) and settles held samples left `waiting` at `parsed`.

   To send a sample through extract and the later stages (for example for the showcase snapshot, which exports
   delivered results), release it: `intake-import --reparse --extract <files...>` parses it again at a new
   generation with the hold off, so extract follows the parse (`--extract` on a plain import works only for new
   files; an existing held document needs `--reparse`). With the extract worker in a model mode that is one model
   call per released document.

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
   earlier record, or to the running parser's version (the artefacts' `producer`, `docling-<docling>+models.<digest>
   +child.<revision>+src.<child.py digest>+tess.<tessdata digest>`) before a run that re-parses: the cache then
   accepts only that parser's entries, a re-parse reads only that producer's `parsed_text`, and a stack still
   running an older parser image stops the run (`ParseCacheError`, nothing cached) instead of handing the eval the
   older parser's text. Without the pin, the `+src.` check above still stops a run on an image whose `child.py` is
   not the checked-out one.

   Page images: since `+child.2` the parse stage stores an image input's page image as the photo at its own size
   (fitted under the driver's bound), no longer at twice it. The eval's image-first and hybrid modes never read
   those page images (they send each CORD PNG as stored, `adapters.ModelExtractor`), so that change does not
   touch their inputs; it changes what the extract worker's image and hybrid modes send in the pipeline.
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
   otherwise). receipt-v3 (2026-12-31) changed the JSON schema too (add-ons under items), so its bump retired
   receipt-v2's version and sha256 together, with metric-v1 (add-ons scored apart in metric-v2). The Gemini call cache's key names the schema version (and `prompt_hash` includes it), so a bump
   misses entries made under the old version.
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
  20.8 h; written up in `docs/research/2026-12-26-gemini-free-tier-quota.md`). The docs don't state it per model (the AI Studio rate-limit page lists a signed-in project's limits), so check the next 429 rather than this line. A 429 whose body names
  a per-day quota (a quotaId containing `PerDay`), or whose `RetryInfo` delay is over 300 s, stops the run at once,
  with no retry wait (`QuotaExhausted`); so do three samples in a row still at 429 after their retries. The CLI
  prints one line on stderr (the sample and repeat, the quota id and delay, never the body's text, the failure
  record's path, and how to resume), writes no run record, writes the failure record (above; with the quota ids,
  retry delay and HTTP status) and exits 3: a spent quota is not a measurement.
- Resuming across days (the call cache, format `call-cache-v2`): each model call that ends for good (an answer,
  valid or not, or a provider refusal or bad response) is written, as soon as it ends, to the gitignored
  `evals/data/cord-v2/calls/`, one JSON file per key: sample id, repeat number, provider, `model_requested`,
  `prompt_sha256`, the sha256 of the image bytes, `max_output_tokens`, thinking, the configured prices and the
  receipt schema version. A file holds the **raw model output** of the first call and, when one was made, of the
  repair call (text, finish reason, served model, tokens, cost, the call's latency with its retries, its UTC date,
  and the sha256 of the request prompt it answered), or the call's final error class; never a validated receipt,
  the image or the prompt (follow-up 176). A read **validates the cached output again**, under the current schema
  with the current `validate_completion`, and goes on as a live call would: a valid output is the prediction; an
  invalid one takes the cached repair if that answered the same repair request (the repair prompt quotes the
  validator's problem summary, so a changed summary is a different request), else the repair call is made now. So
  a validator change shows in the result of a resumed or repeated run, and a schema version bump is a miss. The
  harness calls once per sample per repeat in a fixed order, so the n-th call for a sample is repeat n. A quota
  stop and a transient failure left after the retries are not cached; a first call that answered is kept even when
  the run stops on its repair. **To resume, run the same command again after the quota resets** (an estimate from
  that limit: 90 calls at 20 a day is five days, more with repairs and retries): cached calls are not made again
  and only the missing ones are called. The record's `configuration.notes` say how many predictions had cached
  outputs, per repeat, and the UTC dates of their calls, so a record that spans days says so; calls made in the
  final run are dated from that run's day. A changed prompt, model, image, output limit or schema version is a
  miss. A cache entry that does not read back stops the run (`CallCacheError`, exit 3, with a failure record).
  Entries of the earlier format `call-cache-v1` (validated predictions) are never read: they are left in place,
  ignored, and counted in the notes; move them aside when you like.
- **The same command run again after a complete run is wholly cached**: it returns the same predictions, not new
  repeats. For an independent run, pass `--no-cache` to `run` or set `INTAKE_EVALS_NO_CALL_CACHE=1` (the same: no
  cache read or written; a quota stop then means starting over), or move the `calls/` folder aside.
- **The record says which calls were replayed** (follow-up 87): each prediction stores `calls`, one entry per model
  call (`kind` first or repair, `cached` true when its output was replayed from the call cache, `called_on` the UTC
  date the call was made, the original call's for a replay; the cache keeps a date, not a time) and `cached` (true
  when every call behind it was replayed); `[]` when no model call was needed (the rules baseline, a sample refused
  or dead at parse). The record's `call_provenance` counts them (`calls_live`, `calls_replayed`, predictions live,
  replayed, with no call, and unknown) and the run summary and `score` print them. A prediction whose extractor
  does not report (every record written before this) is **unknown, never live**: `calls_live` and
  `calls_replayed` are null when no prediction reports. The marker sits outside `results`, so re-scoring and the
  gate are unchanged for old and new records; `score` exits 1 when a stored `call_provenance` disagrees with its
  predictions.
- **Provenance counts downstream** (follow-up 611). `score` prints every record's provenance line (one it can't
  re-score too) and whether the stored `call_provenance` agrees, or that there is none (unknown, not live); it is
  compared on the keys the harness knows, so a key an older block lacks or a later harness added is not a difference
  (follow-up 690).
  `publish` refuses (exit 2) a record whose model calls were not all made in its run: any call replayed from the
  cache, any prediction that does not say (so every record written before the marker, all of docs/runs/ so far), or
  a stored `call_provenance` its predictions don't give. A record with no model call (the rules baseline, `calls: []`)
  is not refused for this. `--allow-replayed` is refused until `eval_results` has a column that can carry call
  provenance: such a record is refused with or without it, with that reason, and on a live record it changes nothing
  (follow-up 690). To publish,
  record a run with `--no-cache`. The gate warns, never fails, on a replayed or unknown baseline (`docs/evals/gate.md`).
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
`INTAKE_EVALS_IMAGE_HASHES` (the per-image public list; for tests). Exit codes: 0 record written, 3 stopped: no run
record, a failure record `stopped-eval-<id>.json` (re-run after the quota resets to resume).

Model choice (2026-12-26, three smoke calls on single public CORD receipts, no record): `gemini-3.7-flash` timed out twice and then answered HTTP 503 on every retry; `gemini-3.5-flash` answered but the reply named `gemini-3.6-flash` as the serving model, so the alias is not a pin; `gemini-3.6-flash` answered as itself. The Eval 0 config requests `gemini-3.6-flash`, and every record keeps both the requested and the served model.

## The other Eval 0 model configurations (text-first, hybrid; Ollama)
One config file per configuration in `evals/configs/` (dev screening, the rules config's sample, seed, overlay and 3
repeats), each with its extractor factory in `intake_evals.adapters`. All of them are `adapters.ModelExtractor`, the
class the Gemini image mode above uses, so the call cache, the quota stop, the failure record, the pacing and
retries, the spend check and the data guard work as described there.

| Config | `name` | Extractor | Sends |
|---|---|---|---|
| `eval0-dev-rules.json` | `rules` | `rules_extractor` | no model call |
| `eval0-dev-gemini-text.json` | `gemini/text-first` | `gemini_text_extractor` | parsed text |
| `eval0-dev-gemini-image.json` | `gemini/image-first` | `gemini_image_extractor` | CORD PNG |
| `eval0-dev-gemini-hybrid.json` | `gemini/hybrid` | `gemini_hybrid_extractor` | CORD PNG + parsed text |
| `eval0-dev-ollama-text.json` | `ollama/text-first` | `ollama_text_extractor` | parsed text, `think: false` |
| `eval0-dev-ollama-image.json` | `ollama/image-first` | `ollama_image_extractor` | CORD PNG, `think: false` |
| `eval0-dev-ollama-hybrid.json` | `ollama/hybrid` | `ollama_hybrid_extractor` | CORD PNG + parsed text, `think: false` |
| `eval0-dev-ollama-image-pages.json` | `ollama/image-first/page-images` | `ollama_image_pages_extractor` | the parse's page images, `think: false` |
| `eval0-dev-ollama-hybrid-pages.json` | `ollama/hybrid/page-images` | `ollama_hybrid_pages_extractor` | the parse's page images + parsed text, `think: false` |
| `eval0-dev-ollama-text-thinking.json` | `ollama/text-first+thinking` | `ollama_text_thinking_extractor` | parsed text, `think: true` |

- **Text**: the text modes read the same `parsed_text` artefact as the rules baseline, through the same parse cache
  (`evals/data/cord-v2/parsed/`; a miss parses through the stack as in step 3). The prompt is the extract stage's
  (`model_request("text" | "hybrid", ...)`, cut by whole lines). The record fills `parser_version` and lists the
  artefact sha256 per sample in its notes. A document dead at parse is a failed prediction `DocumentDeadError` with
  no call. The record also fills `text_export_sha256`, and `winner` refuses records that read text from different
  parser versions or text exports (`harness.check_same_parse`; older records are read from their notes).
- **Image bytes off the public list** (a replaced or corrupt PNG, in any mode): Gemini's data guard refuses the sample
  before anything else; Ollama gives a failed prediction `NotPublicSample`, never parsed, sent or read from the call
  cache, since such bytes are not the pinned revision's and have no truth to be scored against.
- **Hybrid**: the CORD PNG as stored plus the parsed text. The extract worker's hybrid mode sends the parse stage's page
  images instead, so the eval's image and hybrid modes share the same image and differ only by the text.
- **Image source** (`image_source` in the record; follow-up 220): `file` (the configs above without `-pages`) sends the
  CORD PNG as stored; `parse-page-images` (the `-pages` configs and extractors) sends what the extract worker sends: the
  `page_image` artefacts of the same parse the text comes from, the first `MAX_PAGE_IMAGES` in page order. They are read
  once as `extract` (`ExtractRoleReader.read_pages`: the generation whose `parsed_text` has the cached text's sha256 and
  producer, refused if another producer wrote parse output for it, each object checked against its row) and kept beside
  the parse cache entry: `<entry>.pages` (format `parse-pages-v1`, the page images' sha256) and `<entry>.page<N>.png`.
  The entries themselves are unchanged (`parse-cache-v2`), so the rules, the text modes and the grounding report read
  them as before; an entry cached before the pages were kept gets them from its own parse, with no re-parse (its
  document must still be in the local database). Image-first with page images reads the parse too, so the record
  fills `parser_version` and a document dead at parse is `DocumentDeadError`; a parse that stored no page image is a
  failed prediction `NoPageImages` (the worker fails such a document in image mode and extracts it from its text in
  hybrid mode, follow-up 976; a run is of one mode, so the eval scores the failure). The call cache key carries the images' sha256
  (`images_sha256`), so a call made with other page images is a miss; the file-mode keys are unchanged. Like the
  adversarial PDF cases' page images, they go only to a provider that allows no human review (Ollama). The committed
  file-mode image configs, the dev winner `ollama/hybrid` and its test-split config included, pin `image_source: file`,
  so a `-pages` extractor under them is refused before any call. Each sample of a `parse-page-images` record states
  the page images sent (`page_images`: their sha256 in page order, and `parse_pages`, how many the parse made); the
  `.pages` file pins them by sha256 once read, so a later re-parse that wrote the same text with other images is not
  seen until the entry is parsed again. The winner rule and the gate refuse image-mode records that sent different
  images (a missing `image_source` in an image mode counts as `file`; the text modes send none). `grounding-report`
  refuses any record whose images were not the dataset's files: its limits say the eval sent each CORD PNG as stored.
  The adversarial PDF cases record `running-parser-pages` (the running parser's page images, read directly, not through
  the stack); their records of 2026-12-29 predate the field.
- **Cache key**: the input mode, the prompt hash of the mode, and in the text modes the parsed text's sha256 are in
  the key, so modes never share an entry and a new parse is a miss. Keys made by the image-first adapter before these
  fields existed are unchanged (the new fields are left out when empty).
- **Ollama model pin**: set `INTAKE_OLLAMA_MODEL` to the config's `model_requested` (`qwen3.5:9b`; an explicit tag,
  never `latest`, as `ProviderSettings` checks). At the start of the run the extractor reads the tag's full digest
  from Ollama's `/api/tags`; with no digest (not pulled, Ollama unreachable) the run stops before any call. The record
  fills `model_source` (the tag) and `model_digest_requested` (that digest), and every prediction's `model_served` is
  `name@digest` from the digest the provider reads after each chat. A served digest that differs, or cannot be read,
  stops the run (`ModelDigestChanged`, exit 3, a failure record) and that call is not cached. The digest is in the
  call cache key, so a re-pull misses every cached call.
- **Ollama URL**: `INTAKE_OLLAMA_URL` must be `http(s)://<address>[:port]` with a Tailscale address (100.64.0.0/10) or
  loopback (`127.0.0.0/8`, `::1`, `localhost`); a LAN or public address, a host name (MagicDNS included: use the
  address), credentials, a path or a query is refused before any request. The error names the setting, never its
  value. The URL is not recorded. Since follow-up 218 this is the extract worker's own rule (`ProviderSettings`
  refuses such a URL at load, `providers.ollama_url_problem`), which the eval imports. ADR 0004's exposure controls on the Ollama machine are follow-up 88.
- **Ollama calls**: one at a time (the harness is sequential), no pacing by default (`INTAKE_EVALS_MIN_CALL_INTERVAL_S`
  still applies when set), the per-call timeout `INTAKE_OLLAMA_TIMEOUT_S` and output limit
  `INTAKE_OLLAMA_MAX_OUTPUT_TOKENS` (`num_predict`, thinking included) from the extract settings, cost $0, tokens as
  Ollama reports them (`prompt_eval_count`, `eval_count`), latency per call as for Gemini. No request-size limit is
  applied. The URL's class (`loopback` or `tailnet`, never the address) is in the notes and the cache key, so a resume
  on the other machine class calls again instead of mixing latencies. A digest the chat's deadline left no time to read
  is read once more (10 s) before the run stops for it.
- **Per-call timeout of one run** (follow-up 979): a config may set `"call_timeout_s"`, 1 to 600 seconds (first
  values), for that run's model calls in place of `INTAKE_OLLAMA_TIMEOUT_S` or `INTAKE_GEMINI_TIMEOUT_S`; the first
  call and its repair each get the whole of it. The record keeps it in `configuration`, the notes and the summary, which
  also say when it is over the extract worker's own bound (140 s, `providers.MAX_CALL_TIMEOUT_S`): the worker would cut
  a call such a run waits for. It is in the call cache key when set, so its calls and a default run's are never
  mixed; it is not in the prompt hash. Left out or null, the extract settings apply as before, and every earlier cache
  key is unchanged. The winner rule and the gate refuse to compare model records with different values (left out is a
  value of its own), so give such a run its own configuration name. Two runs that both left it out under different
  `INTAKE_OLLAMA_TIMEOUT_S` values are not told apart by that check; their notes state the value. On the test split it
  must equal the one the recorded winner's dev runs ran under (`intake_evals.winners`), and `publish` refuses a run
  that sets it (follow-up 1001). The rules baseline refuses it, and so does an extractor that makes no model call.
- **Prompt candidates**: a dev config may set `"prompt_candidate"`, which sends one stated edit of the extraction prompt
  under a name, hash and cache entries of its own; `compare-prompts CONTROL CANDIDATE` lists what changed per document.
  The candidates, the commands and how to read them: `docs/evals/prompt-candidates.md`.
- **Ollama context window**: `INTAKE_OLLAMA_NUM_CTX` (default 8192, a first value) is sent as `num_ctx` on every call
  and is in the notes and the cache key. A call whose `prompt_eval_count + eval_count` reach 95 % of it is a failed
  prediction `ContextLimit` with no repair (Ollama may have cut the prompt without an error); a reply stopped by the
  output limit (`done_reason: length`) that still fails validation after the repair is `OutputLimit`, not
  `SchemaValidation`. Whether `prompt_eval_count` counts a prefix Ollama reused from its cache is not verified
  (follow-up 221), so the check can miss a cut.
- **Image-use check (ADR 0014)**: `ollama_image_extractor` and `ollama_hybrid_extractor` refuse to start until
  `docs/runs/` holds a passing `image-check-*.json` for the requested tag at the pinned digest. Make one with
  `uv run --no-sync python -m intake_evals.image_check` (three synthetic one-colour PNGs, one call each; a model that
  ignores the image cannot pass; `intake_evals/image_check.py`), commit it, and the run notes cite its run ID. Text-first
  needs none; Gemini is not gated.
- **Thinking**: Ollama gets `think` as the config says, `false` included. The Gemini provider refuses thinking on, so
  the Gemini configs keep `thinking: false` (ADR 0014 screens thinking on `qwen3.5:9b` only).
- **Winner rule**: each model's records and the rules record go to `winner` together; `check_comparable` takes one
  model (provider, `model_requested`, `model_source`, `model_digest_requested`), so the Ollama records must share one
  digest: a re-pull between them makes them incomparable, and the runs are made again.
- **GPU (follow-up 660)**: Ollama does not report which GPU served a call, so the operator states it:
  `run --gpu "<GPU model>"`, or `INTAKE_EVALS_GPU`, for example the name `nvidia-smi` prints (1 to 80 printable ASCII
  characters, no tab or newline, no leading or trailing space, no `|` or backtick, none of the prefixes log redaction
  treats as a credential). The run prints the GPU and where it came from before anything loads. It goes in the record
  as `configuration.gpu` and on every model call, and the summary prints it. An Ollama run (the adversarial set's
  too) refuses to start without it, before the samples load; `--gpu` on a rules or Gemini run is refused, and the
  variable is ignored there. It is not in the call cache key or the prompt hash, so the same calls on another GPU are
  replayed from the cache; each cache entry keeps the GPU it was made on (entries written before this say nothing:
  "unknown"), each replayed call in the record names it, and the model-calls summary line lists them. `winner`
  (`check_comparable`) refuses records that ran on different GPUs or replay calls made on another or an unknown GPU,
  since it breaks ties on latency: run with `--no-cache` when the latency is to be the named GPU's. Records written
  before it have no `gpu` (the summary says "not recorded").

From `apps/api`, for example:
```sh
INTAKE_OLLAMA_URL=http://<tailscale address>:11434 INTAKE_OLLAMA_MODEL=qwen3.5:9b \
  uv run --no-sync python -m intake_evals run \
  --config ../../evals/configs/eval0-dev-ollama-text.json \
  --samples intake_evals.adapters:dev_sample \
  --extractor intake_evals.adapters:ollama_text_extractor --gpu "<GPU model>"
```

## The published test-split runs (3.3, ADR 0014)
Each model's winning mode and the rules baseline run on the whole CORD v2 test split (100 documents, no seed;
`--samples intake_evals.adapters:test_split`), 3 repeats. The winners are recorded in `evals/configs/winners.json`
(`intake_evals.winners`): per provider and model, the configuration that runs on the test split, the decision's
reference and the dev records it rests on. For Ollama `qwen3.5:9b` the maintainer chose **hybrid** (ADR 0014 note
of 2026-12-29), citing `eval-20261227-161641-598-2228` (hybrid) with the runner-up `eval-20261227-121951-199-9ee0`
(image-first) and the modes it ruled out, `eval-20261227-161223-738-1dd0` (text-first) and
`eval-20261227-162646-554-c2af` (text-first with thinking on); the rules baseline has its own entry citing
`eval-20261229-072454-623-6508`. Under `receipt-v3` the same winner is re-screened by `eval-20261231-135027-894-b5b3`
(image-first `eval-20261231-135908-958-0ef3`, text-first `eval-20261231-140818-219-4446`; thinking on was not re-run),
and the rules baseline by `eval-20261231-184123-127-5940`. The configs are `evals/configs/eval0-test-ollama-hybrid.json` and
`eval0-test-rules.json` (same names, modes and prompts as their dev configs; purpose "published (test)"). Gemini has
no winner and no test config: they wait for its dev screening, which stops at the free-tier daily quota.

**The guards**, checked before the samples load (`harness.check_run_config`), on the test split of every dataset but
the synthetic fixtures' (a fixture purpose does not exempt real test documents):
- the config must be its provider and model's winner in `winners.json`, its `winner_decision` must equal the entry's
  reference, and every cited record must be in `docs/runs/` as that model's dev screening (the winner's under the
  winner's name); anything else, the runner-up's config included, is refused;
- `sample_seed` must be null (every document);
- a configuration that already has a test-split record in `docs/runs/` or the out dir (failure records aside) is a
  second attempt: refused unless `--rerun-reason TEXT` says why, and the record keeps the reason (a reason with no
  earlier record is refused);
- `winner_decision` and `rerun_reason` on any other split are refused; label exclusions stay refused on the test
  split (follow-up 188). `publish` refuses a test-split record that is not a recorded winner's too.

From `apps/api`:
```sh
INTAKE_OLLAMA_URL=http://<tailscale address>:11434 INTAKE_OLLAMA_MODEL=qwen3.5:9b \
  uv run --no-sync python -m intake_evals run --no-cache \
  --config ../../evals/configs/eval0-test-ollama-hybrid.json \
  --samples intake_evals.adapters:test_split \
  --extractor intake_evals.adapters:ollama_hybrid_extractor --gpu "<GPU model>"
uv run --no-sync python -m intake_evals run --config ../../evals/configs/eval0-test-rules.json \
  --samples intake_evals.adapters:test_split --extractor intake_evals.adapters:rules_extractor
```

## The dev holdout (9B or 27B)
`--samples intake_evals.adapters:dev_holdout` is the 70 dev documents outside the seeded sample, for one question: which
Ollama model. The pre-registered rule, the commands and the contamination list are in `docs/evals/dev-holdout.md`.

## The synthetic adversarial set (follow-up 87)
The same `run` command runs the Ollama image-first, text-first and hybrid configurations on the synthetic adversarial
set (`evals/configs/adversarial-ollama-{image,text,hybrid}.json`, `--samples intake_evals.adversarial:samples`,
`--extractor intake_evals.adversarial:ollama_{image,text,hybrid}_extractor`). It needs no stack and no CORD snapshot:
the text modes read each sample's committed text, not a parse. Its records (`docs/runs/eval-adversarial-*.json`,
dataset `adversarial-synthetic`) carry the injection scores and are never gated, compared by the winner rule or
published. The exact commands, the scoring and what the record holds are in `docs/evals/adversarial.md`.

## Label audit and opt-in label exclusions (3.1)
- `uv run --no-sync python -m intake_evals audit-labels` (from `apps/api`) checks the CORD v2 dev and test labels for
  internal consistency. It makes no model call and needs no stack. It writes `docs/runs/label-audit-<id>.json`, and
  `--verify RECORD` re-runs the checks and compares (`docs/evals/label-audit.md`). The audit does not change any run:
  the overlay stays `audited: false`, so records still print "labels unaudited".
- A run config may set `"label_exclusions": "<version>"` (default `null`: nothing excluded). The run then drops the
  samples listed in `evals/configs/label-exclusions-<version>.json` before `prepare` and before any call. A listed
  sample whose label sha256 differs from the list's stops the run. The record carries the list's version and sha256 in
  `configuration` and the dropped ids in `notes`. No committed config opts in. Whether published runs may opt in is
  the maintainer's call; until then a test-split run that opts in stops, and `publish` refuses a record that used
  exclusions (follow-ups 188, 214).

## Grounding report: exact vs OCR-tolerant grounding (follow-ups 353, 500, 480, 481)
`uv run --no-sync python -m intake_evals grounding-report ../../docs/runs/eval-<id>.json --parse-cache DIR` (from
`apps/api`; no stack, no model call) runs the validate stage's own verdict function (`validate.verdict_of`, no layout,
the text cut by `grounding_text`) on an image-first or hybrid record's stored predictions twice: `exact` (as deployed,
`INTAKE_VALIDATE_OCR_TOLERANCE` off) and `tolerant` (`ocr_image=True`, as the setting would run it for a PNG). The
tolerant pass also reads the text through `rules.markdown_plain`, so a change between the two is OCR tolerance or that
unescape, not tolerance alone. No eval record measures `ocr_image` otherwise (follow-up 481); this measures the
tolerance's first values (480) on predictions already recorded. It writes `docs/runs/grounding-report-<id>.json`
(`intake_evals.grounding`, classes `grounding-classes-v2`).
- **Classes** per metric-v1 scalar field: `correct_` or `wrong_` plus `trusted`, `ungrounded` (failed `grounded`) or
  `other_rule` (found, but in another failed rule: arithmetic, `near_label`, ...), or `absent`; each field lists the
  failed rules that hit it, each document its failed rules under both passes. Per document: the decision under both,
  accepted holding a wrong value, accepted not fully correct, and `review_fully_correct` (the false-review count).
  Counts per repeat with min, max, mean and spread.
- **By rule** (format `grounding-report-v2`, follow-up 400): `other_rule_by_rule` splits the `other_rule` fields, correct
  and wrong apart, by the rule that failed them (`near_label`, `change_from_cash`, ...): per rule the fields it failed
  and the fields it alone failed (a field failing two rules counts under each). `line_amount_items` counts the line
  items failing `line_amount` as exact (equal to a CORD item on name, quantity, unit price and price, metric-v1's
  one-to-one exact matching) or not. A `grounding-report-v1` report's summary still reads (`summary_lines`), but
  `--verify` refuses it, as it refuses any report made from other source than the tree's (see Refused, below).
- **Text**: the gitignored parse cache (`--parse-cache DIR`, default `evals/data/cord-v2/parsed/`), only entries of the
  image's pinned sha256. A record that names its parsed_text sha256 per sample (hybrid) gets exactly those bytes. An
  image-first record read no text: the report takes one parser version (`--parser-version`, else the one running this
  tree's `child.py` and text export, else the only one cached; several otherwise is refused). The report says per text
  whether its parser runs this tree's `child.py` and text export; whether the running parser image does is not checked.
  A sample with no matching text makes the report partial: refused unless `--allow-missing`, and then `complete: false`
  with `samples_left_out`.
- **What it cannot know** is written in the report's `limits`: the eval sent the CORD PNG as stored, the pipeline sends
  the parse stage's page images (follow-up 220); correct means metric-v1's match with unaudited labels.
- **Refused** (exit 2): a failure record, another dataset or input mode, a dev holdout run, a record of another metric, normalisation or
  schema version or stating another rules version, a malformed record or prediction, an unreadable cache entry (named,
  never quoted). `--verify REPORT [RECORD]` re-runs a report (exit 1 if it differs) and refuses one made under another
  rules version, rules source sha256 (`RULES_SOURCES`: the rules, validate, the receipt schema and the report module) or
  classes version, a changed source record or texts, and `--parser-version` (the report names its own). To verify an
  older report, check out its commit, or a later one before its sources changed: the `receipt-rules-v10` report
  `grounding-report-20261231-184118-394-5e92` and `rule-candidates-20261231-190733-456-9068` last verify at 90aa9b4
  (the next commit changed `validate.py` and `grounding.py`, not the rules). Recomputed by hand on that change, 2027-01-01,
  both gave the same numbers; no new record was made.
- Run it on a clean commit for a committed record; the numbers go in the PROJECT.md registry only from that record.

## Rule candidates: what stricter rules would newly review (follow-ups 1011, 1012, 1013, 1016)
`uv run --no-sync python -m intake_evals rule-candidates RECORD.json... --parse-cache DIR --parser-version V` (from
`apps/api`; no stack, no model call) asks, for each stored prediction of image-first or hybrid dev records, which
candidate rules would send it to review. No rule changes: it is evidence for a decision. The module's docstring
(`intake_evals.rule_candidates`) states each candidate in one sentence, and `evals/tests/test_rule_candidates.py`
(`STOPPED`, `HONEST`) which attack and honest receipts each one stops. It writes `docs/runs/rule-candidates-<id>.json`
with names of rules and candidates only, no document text; `--verify REPORT` re-runs one (exit 1 if it differs).
- **Views**: as deployed; with OCR tolerance; ignoring grounding failures (most photos fail grounding); every
  prediction, accepted or not (`*_all`); and the rules and candidates on the lines CORD's annotators typed from the
  photo in place of our OCR (`printed_lines`), which needs the local snapshot (`INTAKE_EVALS_CORD_DIR`) and holds the
  item and summary lines, not every printed line.
- **Counts** per repeat: accepted receipts a candidate would newly review, split into fully correct (false reviews) and
  holding an error (catches; and how many of those have a wrong total), and `not_judged`: receipts whose values the text
  lacks, so a 0 beside it is missing evidence. A catch can be a coincidence: the error need not be what the rule saw.
- **Refused** (exit 2), beyond the grounding report's refusals: any split but dev and any sample outside the 30-document
  selection sample, so the test split and the dev holdout are never read.
