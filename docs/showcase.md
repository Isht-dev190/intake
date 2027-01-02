# Showcase: recorded mode (S8.1) and landing page (S8.2)

The public showcase is a static site (ADR 0003): Next.js `output: "export"` into `apps/web/out/`, no server, no API,
no Vercel-only feature. It is built from a **recorded snapshot**, a JSON file written by `scripts/export_recorded.py`,
so every document, result and run on it is one that the pipeline recorded. The app itself (`pnpm build`) is unchanged.

## Only public-dataset documents (ADR 0023, accepted; its update of 2026-12-27)

Only documents from public datasets may be exported (PROJECT.md §2: the MVP uses public datasets only), and the
exporter checks it in code:

- **Only the `public-samples` tenant is read**, the tenant only `intake-import` fills (ADR 0017). The exporter runs the
  API's own read routes in its process (`exporter_client`): GET only, the tenant fixed to `public-samples`, and the
  database login the `exporter` role (migration 0026: SELECT only, public-samples rows only). It refuses any other
  login, by the URL and by asking the database (`current_user`, no superuser, no BYPASSRLS), and `GET /whoami` must
  answer `public-samples` before any other read (a wiring check). There is no `--tenant`, no API key and no
  confirmation flag: there is no other tenant it could read. Documents uploaded to an ordinary tenant (for example
  with `scripts/upload_dataset.py`) are never exported.
- **Every document must be a public sample** (`is_public_sample`, generated from its tenant) **and a file of the
  fetched dataset.** Its sha256 must be the hash of one of the unpacked CORD v2 images
  (`evals/data/cord-v2/raw/<revision>/<split>/images/`, written by `scripts/fetch_cord.py` from parquet files checked
  against the committed manifest; `--dataset-root` for another location), and its filename must be that file's name.
- **One document that fails refuses the whole export.** Nothing is renamed and published; the refusal names document
  IDs only. With no dataset files fetched, every export is refused.
- Several documents holding the same file (re-parses before migration 0028) are exported once: the newest
  (`newest_per_file`).

## Every number traces to the registry

- `--registry-run-id` is required (repeatable): the results-registry runs (PROJECT.md §12) the documents relate to. A
  snapshot that isn't the test fixture with no registry run fails the schema check.
- Each export gets a `snapshot_id`, `showcase-<UTC date>-<time>` of the export. Before building, add a registry row for
  it (row type "showcase snapshot", PROJECT.md §12: the snapshot ID, commit, document count and the run IDs it names).
- `pnpm build:showcase` refuses a snapshot whose `snapshot_id` or any `related_run_ids.registry` entry is not a row of
  the registry, so the stage durations, model latencies and costs the pages show trace to a registry row.

## What the snapshot keeps and drops

Every record is copied through an allowlist in the exporter, so a field the API adds later is dropped until it is
added there on purpose; dropped field names are listed under `stripped.dropped_fields`.

- Filenames: every one is a dataset file's name (default pattern: CORD v2 sample names such as
  `cord-v2-test-0007.png`; `--dataset-id-pattern` to change it), checked with its hash as above.
- Dropped: the rejected reason (reviewer free text), `is_public_sample` (always true here, as checked), delivery,
  endpoint and event ids. The delivery log never carries a webhook URL or body.
- Review tasks (follow-up 125): read with the read-only `GET /review/tasks` and, for a task with edits,
  `GET /review/tasks/{id}`; exported with their status and field edits, without `claimed_by`, `claimed_at`,
  `decided_by`, a rejection's `reason` or an edit's `editor` (reviewer identities and free text). The showcase's
  `/review` page lists them read-only.
- Kept: documents, each document's result (the extraction, its provenance and the validation verdict), its delivery
  log, all stage runs and model calls of the exported documents, and the run summary over the API's longest window
  (90 days before the export).

A tenant with more documents (500) or runs (20,000) than the exporter's caps is refused, not cut short; both caps are
first values, not measured.

Before writing, the exporter checks the snapshot against its schema (`validate_snapshot`): exact keys per record,
every filename a dataset id and every sha256 a sha256, registry runs named, no stripped key anywhere outside a receipt, a verdict or a review edit's values, and no string
shaped like an API key or session token.

## Snapshot format, version 3

Version 3 (2026-12-26, follow-up 125) puts the exported documents' review tasks under `review.tasks`, read with
`GET /review/tasks` and `GET /review/tasks/{id}`. Version 2 (2026-12-25) added `snapshot_id` and `dataset` and dropped
`stripped.filenames_replaced` (no filename is replaced any more). The web build refuses any other version.

| Key | What |
|---|---|
| `schema`, `schema_version` | `intake-recorded-snapshot`, `3`. The web build refuses anything else. |
| `snapshot_id` | `showcase-<UTC date>-<time>`, the snapshot's registry row; `showcase-test-fixture` for the fixture |
| `generator` | the exporter's name and version |
| `source` | the commit the export ran from (`git rev-parse HEAD`) and whether the tree was dirty |
| `dataset` | the filename pattern, how many dataset files the documents were checked against, and a sha256 of that list |
| `exported_at` | when, in UTC |
| `test_fixture` | true only for the hand-written fixture below |
| `data_notice` | the public-data statement shown on the landing page |
| `related_run_ids` | results-registry run ids the documents relate to (`--registry-run-id`, repeatable), and the ids of every stage run and model call included |
| `documents`, `results`, `deliveries` | per document, as the API serves them, stripped as above |
| `runs` | `summary`, `stages`, `models`, as `/runs/summary`, `/runs/stages` and `/runs/models` serve them |
| `review` | `{"exported": true, "reason": ..., "tasks": [...]}`: per task its id, document, generation, status, `decided_at`, `created_at`, `updated_at`, `corrected`, and its edits (`field_path`, `old_value`, `new_value`, `created_at`). Never `claimed_by`, `claimed_at`, `decided_by`, a rejection's `reason`, or an edit's `editor` |
| `stripped` | how many rejection notes were dropped, and the dropped field names |

## Making a snapshot and building the site

```sh
cd apps/api
uv run --no-sync python ../../scripts/export_recorded.py \
    --registry-run-id <eval run id> --out ../web/snapshots/recorded.json
# It prints the snapshot_id: add its "showcase snapshot" row to docs/PROJECT.md §12, then
cd ../web
pnpm build:showcase --snapshot snapshots/recorded.json     # or INTAKE_RECORDED_SNAPSHOT=... pnpm build:showcase
```

The export reads as the `exporter` role: its password from `infra/local/credentials/exporter/` (`uv run intake-dev
credentials`, then `uv run intake-db setup`), the database from `INTAKE_DATABASE_URL` (default: the local Compose
database as `exporter`). `apps/web/snapshots/` is gitignored: a snapshot is committed only on purpose (`git add -f`).

The result is `apps/web/out/`, a plain folder any static host serves (`trailingSlash`, so each page is
`<path>/index.html`). A snapshot with no documents is refused: there would be nothing to show.

How the build works: `INTAKE_RECORDED_SNAPSHOT` switches `next.config.ts` to the showcase config, which builds only
route files named `*.showcase.tsx` (`pageExtensions`). The app's own routes, its proxy, instrumentation and Server
Actions are not in that build. The showcase routes are `/` (the landing page), `/documents`, one page per document,
`/runs`, and `/review` and `/sign-in` as read-only explanations; every page shows a banner with the snapshot's date
and commit. Next.js generates page route types only for `page.tsx` files, so the showcase build type-checks with
`tsconfig.showcase.json` (the app's route files left out); `pnpm typecheck` checks every file against the app's route
types.

## Making a real snapshot (end to end)

No hand-written SQL: the receipts reach `public-samples` through `intake-import`, the only writer of that tenant, and
leave through the exporter. First run 2026-12-29 on clean 1014266: snapshot `showcase-20261229-142124`, checked by
`browser-check-20261229-143557-ff18` (both in the registry). Commands are PowerShell, from `apps/api` unless named.

**Before you start.** A clean commit (the snapshot records `source.tree_dirty`). Compose `db`, `objects`, `s3` and
`parser` healthy (`docker compose ps`). CORD v2 dev fetched (`scripts/fetch_cord.py`). Ollama ready on the GPU machine
with its URL and model in the extract worker's credentials folder, a passing probe on this commit and its digest
(`docs/runbooks/ollama.md` steps 11 to 13), and, for hybrid mode, a passing image-use check for that digest
(`python -m intake_evals.image_check`, ADR 0014).

1. **Choose the recorded run the snapshot names.** The Ollama hybrid run on the dev selection sample,
   `eval-20261227-161641-598-2228` (selection only, labels unaudited). The snapshot names it with
   `--registry-run-id`; its own extractions are new pipeline runs, not that eval's predictions, and the landing page
   quotes no figure from it.
2. **List that run's files.** Every one is checked against the committed CORD v2 hashes
   (`evals/data/cord-v2/images-sha256.json`) first, or nothing is listed (exit 2). No key and no network:

   ```powershell
   $files = uv run --no-sync python ../../scripts/upload_dataset.py --split dev `
       --sample-ids-from ../../docs/runs/eval-20261227-161641-598-2228.json --list
   $files.Count   # the record's sample size
   ```
3. **Import them into `public-samples`, released for extract.** Public samples stop at `parsed` unless `--extract`
   (follow-up 64). `--reparse` because the dev database may already hold these files, held at parsed (the eval's
   parse cache imports them): it puts a new generation on the newest document of each, so the parser running now
   reads it and extract follows; files not there yet are imported as usual. Every line should end `not held`.

   ```powershell
   uv run --no-sync intake-import --label cord-v2@7f0115a4b758a71d6473b8d085751692da2fef98 --reparse --extract $files
   ```
4. **Run the stages** (`docs/runbooks/workers.md`), each in its own terminal: the parse driver
   (`docker compose up -d parse-driver` from the repo root), then

   ```powershell
   $env:INTAKE_EXTRACT_MODE = "hybrid"; $env:INTAKE_EXTRACT_PROVIDER = "ollama"
   $env:INTAKE_PIPELINE_VERSION = (git rev-parse --short HEAD)
   uv run --no-sync intake-worker extract
   ```

   and `uv run --no-sync intake-worker validate`, `deliver` and `maintenance`. If a Gemini key is in the extract
   credentials folder, also set `$env:INTAKE_GEMINI_MODEL` (for example `gemini-3.6-flash`): the worker refuses to
   start with a key and no model, even with Ollama pinned (seen 2026-12-29). `INTAKE_EXTRACT_PROVIDER=ollama` pins
   the provider (`ProviderRouter.choose`): public samples pass the data guard (ADR 0004), so without it a configured
   Gemini key would also be allowed for them. OCR-tolerant grounding stays off (its default; follow-up 500), so
   most photo receipts are expected to go to review (follow-up 353); `public-samples` has no webhook endpoint, so an
   accepted document is delivered with an empty delivery log.
5. **Wait until every released document has stopped.** The API never reads `public-samples`, so check read-only, as
   the superuser over the db container's socket (as `workers.md` does), from the repo root:

   ```powershell
   docker compose exec -T db psql -U intake -d intake -c "SELECT position, stage_status, count(*) FROM documents WHERE tenant_id = '00000000-0000-4000-8000-000000000001' AND NOT hold_at_parsed GROUP BY 1, 2 ORDER BY 1, 2"
   ```

   Done when every row is `delivered`, `needs_review` or `rejected`, or `dead` (run that stage again with
   `uv run --no-sync intake-import --retry <document id>`, or record it: a dead document is exported as it is).
   Stop the workers.
6. **Export** (the command in "Making a snapshot" above):

   ```powershell
   uv run --no-sync python ../../scripts/export_recorded.py `
       --registry-run-id eval-20261227-161641-598-2228 --out ../web/snapshots/recorded.json
   ```

   It exports every public-samples document, one per file (`newest_per_file`), so a document imported earlier and
   still held at parsed is in the snapshot with no extraction. Note the printed `snapshot_id`, document count and
   sha256 (also in `recorded.json.sha256`).
7. **Registry row.** Add the "showcase snapshot" row to `docs/PROJECT.md` §12 (format there): the `snapshot_id`, its
   `source.commit` and dirty flag, the document count, the registry run it names, `dataset.manifest_sha256` and
   the snapshot file's own sha256 as ``Snapshot sha256 `<hex>` ``: the hash the export printed when it wrote the
   file, also written beside it as `snapshots/recorded.json.sha256` (`<hex>  recorded.json`). Take it from there,
   never from a later hash of the file, which would vouch for whatever the file holds by then.
8. **Build** from `apps/web`: `pnpm build:showcase --snapshot snapshots/recorded.json`. It refuses a snapshot whose ID
   or registry run is not a §12 row, or whose bytes don't match the sha256 its row names or its `.sha256` file
   holds (follow-up 127: a snapshot edited after export is not built).
9. **Browser check.** Serve the build (from the repo root:
   `uv run --project apps/api --no-sync python -m http.server 4000 --bind 127.0.0.1 --directory apps/web/out`), then
   from `tools/browser-check`:
   `uv run --no-sync python check_screens.py --showcase-only --showcase-url http://127.0.0.1:4000`. It writes a
   `docs/runs/browser-check-*.json` record; add its registry row, and look at the CORD credit on every page
   (follow-up 126).

### Real receipts in an ordinary tenant (not exported)

For working with CORD receipts in the app itself (the inbox, the review queue), without SQL:

```powershell
uv run --no-sync intake-tenants create --name "CORD demo"      # prints the new tenant's id
uv run --no-sync intake-keys create --tenant <that id> --name upload
$env:INTAKE_UPLOAD_API_KEY = "<the key it printed>"
uv run --no-sync python ../../scripts/upload_dataset.py --split dev --sample-ids-from ../../docs/runs/<eval run>.json
```

`intake-tenants` (`intake_api.tenants`, as `migrator`) refuses the fixed tenants' slugs and a slug or name already
used; `intake-tenants list` lists every tenant. `upload_dataset.py` reads the key from the environment only, sends it
only over https or to a loopback API (`--api-url`, default `http://127.0.0.1:8000`), refuses a public-samples or
local-dev key and any API that `GET /whoami` shows acting for another tenant, uploads only files whose bytes are the
committed CORD v2 images, and skips a file the tenant already holds (re-running uploads nothing new). `--limit N` takes
the first N. These documents are never in a showcase snapshot: the export reads `public-samples` only.

## The test fixture

`apps/web/fixtures/showcase-test-snapshot.json` is a hand-written, synthetic snapshot for testing the build
(`pnpm build:showcase:fixture`) and the schema (`apps/api/tests/test_export_recorded.py`). It is marked
`test_fixture: true`, its filenames are `synthetic-fixture-NNNN.png` (valid only in a fixture), and the site then says
"Test fixture: synthetic data, not results" on every page. Nothing in it is a recorded run; never deploy a build made
from it. `pnpm build:showcase` refuses it; only `build:showcase:fixture` passes the `--fixture` flag that allows it.
A deploy workflow (8.0) must build with `build:showcase`, never the fixture script.

## Open

- The first real snapshot, `showcase-20261229-142124`, is local only (`apps/web/snapshots/` is gitignored) and
  nothing is hosted yet (8.0).
- CORD v2 is CC-BY-4.0: every page of a snapshot whose dataset is CORD carries the credit (`DatasetCredit`,
  `apps/web/src/lib/attribution.ts`); the fixture has none. Not yet seen in a browser (follow-up 126).
- The landing page names registry entries from `apps/web/src/lib/showcase.ts` but quotes no figure: §12 calls only
  published eval rows results; its amendment of 2026-12-29 allows labelled measurement figures with their run IDs,
  which the page may add later.
  `apps/api/tests/test_showcase_registry.py` checks each run ID is a registry row and each number in an entry is in it.
- `tools/browser-check/check_screens.py --showcase-only --showcase-url <url>` checks every showcase page, light and
  dark, with Tab focus. The faults it found on a fixture build are fixed; browser check pending (follow-up 126):
  a fixture build is never a `docs/runs` record, so no recorded check exists yet. No build from a real snapshot, and
  no real static host (8.0), yet (follow-up 126).
- On Windows, `next build` writes the segment prefetch files under nested folders instead of the flat names the
  router asks for, so every prefetch would be a 404; `build:showcase` moves them to the flat names after the build
  (`scripts/showcase-segments.mjs`, follow-up 560).
