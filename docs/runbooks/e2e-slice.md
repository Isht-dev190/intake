# End-to-end slice (roadmap 1.5)

`scripts/e2e_slice.py` sends a few CORD v2 dev receipts through the real pipeline: upload through the API, the
sandboxed parser, the extract worker with a real model call, validate, and deliver for each document that
validate accepts (a webhook whose signature the script checks). A run where no document reaches `delivered` says
so: `delivery_exercised` false and a `not_covered` line. It
writes one record, `docs/runs/e2e-<ts>-<hex>.json`. It is the evidence 1.5 waits for ("not done until a first
real model call"), with the model call made by the extract stage itself, not by the eval's in-process adapter.

It is an end-to-end smoke, not an eval result: 3 documents, one repeat, no spread, labels unaudited. Never quote
its per-field comparison as accuracy; Eval 0 (`docs/evals/running.md`) measures that.

## Before you start

- Compose `db`, `objects`, `s3` and `parser` running and healthy; the `parse-driver` image carries the current
  `intake_api`, built from the commit you run on with its revision label (after a change to it, and before a
  run for the record):

  ```powershell
  $env:INTAKE_GIT_REVISION = git describe --always --dirty --abbrev=40 --exclude="*"
  docker compose build parse-driver
  ```

  A plain `docker compose build` labels the image "unknown", and the record then says so (see "The record").
  The slice starts its own one-off container of that service against its scratch database, as the fault drill
  does.
- Local credentials present (`uv run intake-dev credentials`).
- The CORD v2 dev split fetched (`scripts/fetch_cord.py`; `INTAKE_EVALS_CORD_DIR` if it is not in the default
  folder).
- For Ollama: the GPU machine awake and its URL and model in the extract worker's credentials folder
  (`docs/runbooks/ollama.md` step 11). The slice reads them the way the worker does and hands the same values to
  the worker it starts. For image and hybrid modes, a passing image-use check committed for the served digest
  (`python -m intake_evals.image_check`, ADR 0014).
- A clean tree: a run on a dirty tree is recorded, but it can never pass.

## Run

```powershell
cd apps/api
uv run --no-sync python ../../scripts/e2e_slice.py --expect-digest <digest from the latest passing probe>
```

This runs the pipeline's own default mode (Ollama: hybrid): the extract worker is started with no
`INTAKE_EXTRACT_MODE` and picks it itself, and the record's mode check compares its choice with the expected one
(follow-up 984). A document whose parse stored no page image is then extracted from its text and fails that check and the prompt-hash check.

Options: `--documents N` (default 3: the first N of the eval's dev selection sample), `--mode image|text|hybrid`
(default: the pipeline's own default for the provider; a named mode is set as `INTAKE_EXTRACT_MODE`), `--expect-digest` (refuse
unless Ollama serves the model at this digest), `--timeout-s` (default 1200, for all documents together; a first
value), `--database intake_e2e_x` (must start with `intake_e2e`; the dev database is refused), `--out-dir`
(default `docs/runs`), `--log-dir` (worker logs; default a new temp folder, never committed), `--keep-db`
(leave the scratch database and the run tenant's objects in the store; see "After the run").

`--fake-model` replaces Ollama with the fault drill's fake on loopback (a fixed reply, no model). Use it to test
the script; such a record has `provider.fake: true` and fails its real-model check. Its record goes to a new temp
folder by default, and an `--out-dir` in `docs/runs` is refused: a fake run is no evidence.

The real-model check passes only for Ollama on the tailnet (`url_class` `tailnet`, the GPU machine): a loopback
Ollama may be a stand-in, so a run against one never passes, with or without `--fake-model`.

Gemini is refused (`--provider gemini`) unless `--allow-gemini` is given. Even then the data guard (ADR 0004)
refuses it for the slice's documents, which are not in the public-samples tenant: they go `dead` with
`DataGuardRefusal` before any call. That is a check of the guard, not a Gemini run.

Exit codes: 0 every check passed; 1 a check failed, or the run stopped or was interrupted (the record says which);
2 refused before anything started (no record): a service down or unhealthy, Gemini without its flag, an Ollama URL that is not a
Tailscale (100.64.0.0/10) or loopback address, no pinned model, no full digest in `/api/tags` or not the expected
one, no image-use check, or a sample whose bytes are not the committed CORD v2 image.

## What it does

1. Builds the scratch database (default `intake_e2e`) with the tests' admin bootstrap and the migrations, and one
   tenant with a random ID (its objects never share keys with the dev tenant's).
2. Starts the API on a free loopback port, acting for that tenant (`INTAKE_DEV_TENANT_ID`, the dev-tenant path),
   the extract worker (`INTAKE_EXTRACT_PROVIDER=ollama`, `INTAKE_EXTRACT_MODE` only with `--mode`, Gemini switched off),
   validate, deliver (loopback webhooks for the script's receiver only) and the parse-driver container.
   `INTAKE_PIPELINE_VERSION` is the commit (`+dirty` on a dirty tree). No maintenance worker: its orphan sweep
   judges the shared object store by its own database's rows, and this is not the dev database (a maintenance
   worker started from the drill's helpers gets `INTAKE_ORPHAN_SWEEP=off`; `workers.md`).
3. Registers a webhook endpoint at the script's receiver, uploads each receipt (`POST /documents`, an
   `Idempotency-Key` of `<run id>:<sample id>`) and polls `GET /documents/{id}` every 2 s until each is
   `delivered`, `needs_review`, `rejected` or `dead`, or the timeout passes (then the record marks it
   `timed_out`).
4. Reads `GET /documents/{id}/result` through the API, and the stage runs, extraction runs, parse producer and
   deliveries from the scratch database, and the webhooks its receiver got (signature checked), and scores the
   extraction against the CORD label (`intake_evals.metrics`, metric-v1). A document whose record can't be read
   keeps its final state and an `error`.
5. Stops every process it started, removes the container, deletes the run tenant's objects from the `uploads` and
   `artefacts` buckets with the maintenance keys (listing from that tenant's prefix only; `store_cleanup` gives the
   counts removed and left) and drops the scratch database, then writes the record, also when that cleanup failed
   (`teardown_error`). Each cleanup step runs even if an earlier one failed. With `--keep-db` the objects are kept
   with the database (its rows point at them): `store_cleanup` is `{"skipped": "keep-db"}`.

The run passes only when: the tree is clean, the model is real (Ollama on the tailnet), nothing failed during
setup or teardown and no object of the run is left in the store (so a `--keep-db` run never passes: its teardown
check says the objects were kept), every document reached a final state without timing out and none is
`dead`, every document got a model reply (`model_served` set, outcome `valid` or `invalid`) and at least one is
`valid`, every served call was at the pinned digest (over a non-empty set), every run has the requested provider,
mode, thinking, prompt hash and schema version, and every `delivered` document has a `delivered` delivery row and a
webhook answered 2xx with a valid signature.

## The record

`record_format` `e2e-slice-v1`, `kind` "end-to-end smoke, not an eval result". Top level: `commit`,
`tree_dirty`, `pipeline_version`, `stack` (Python, Procrastinate, Postgres, the Compose services' images, the
parse-driver image), `provider` (name, `fake`, and for Ollama the model, the pinned digest, `url_class`
`tailnet` or `loopback`, `num_ctx`, timeout, output cap, the image-check run ID), `extract_mode`, `extract_mode_is_default` (true: the worker
chose the mode itself), `prompt_hash`,
schema, metric and normalisation versions, `dataset` (revision, overlay, `labels_audited`, sample IDs),
`attribution`, `config` (with the run's `tenant_id` and `database_dropped`), `checks`, `passed`,
`delivery_exercised`, `setup_error`, `interrupted`, `store_cleanup`, `teardown_error`, `not_covered`, `events`.

`stack.parse_driver_image_revision` (follow-up 810): `label` (the image's
`org.opencontainers.image.revision`), `commit`, `matches_commit` and `note`; null if the container never started.
`matches_commit` is true only when the label names the recorded commit (7 or more hex characters, one a prefix of
the other). It checks the label, not the image's contents: a label of "unknown" (built without
`INTAKE_GIT_REVISION`), none, another commit, or `<sha>-dirty` (built with uncommitted tracked changes; untracked
files are not seen) is not a match, and `note` says which; an `events` line marks it too. The running Compose
`parser` service's image is recorded the same way, as `stack.parser_image` and `stack.parser_image_revision` (null
when no `parser` container runs; follow-up 366). A mismatch never fails a
check: the run still counts, but its parse step may have run other code than the commit's, so rebuild and run
again before quoting the record.

Per document: `final_state`, `timed_out`, `final_after_s` (from the end of the uploads), `last` (position and
stage status last read), the API's document, `stage_runs` (attempt, outcome, error class, seconds),
`parse_producers` (the parser version), `extraction_runs` (provider, model requested and served, digest, mode,
prompt hash, tokens, latency, cost, outcome, repairs), `validation` (decision, rules version, the rules that did
not pass, the verdict), `deliveries`, `webhooks_received`, `output` (the extraction) and `comparison` (per-field
statuses; no label values).

The record never holds the Ollama address: any trace of it (an error message, say) is replaced by `<withheld>`,
and such a record has `ollama_address_withheld` true and a failed check, so it cannot pass. The console lines have
it withheld too. It holds no local path either: the log folder becomes `<log-dir>` and the home folder `~`.

## After the run

- Commit the record; add its run ID to the results registry in `docs/PROJECT.md` before quoting anything from it.
- A failed check is a finding: record it and open a row in `docs/review-followups.md`.
- A `needs_review` document is a valid final state: open it on `/documents/{id}` and `/review` for the 1.7
  browser check, by uploading the same receipt to the dev stack (preferred), or from a second run with
  `--keep-db` and the web app pointed at the scratch database. A `--keep-db` run keeps the database and the run
  tenant's objects, so it fails its teardown check and is not the 1.5 evidence: make the passing run without it.
  The script prints the kept database and tenant ID; afterwards drop the database as in `fault-drill.md` and leave
  the tenant's objects for the cleanup follow-up 329 proposes (deleting them is the maintainer's decision), or
  remove them with the maintenance keys under that tenant's prefix only.

## If it is interrupted

Ctrl+C runs the cleanup and still writes the record, with `interrupted` true and a failed `no setup error`
check (a second Ctrl+C during the cleanup stops it part way: `teardown_error` says so; clean up as below). If the
script itself is killed: `docker ps --filter name=intake-drill-parse` and
`docker rm -f <name>`; stop the leftover `python` processes started from `apps/api` (PIDs in the console
output); drop the scratch database as in `fault-drill.md`, with `intake_e2e` in place of `intake_drill`. The run
tenant's objects then stay in the store under its ID: nothing reads them once the scratch database is gone, and
they are left for the cleanup follow-up 329 proposes (a deletion, decided by the maintainer).
