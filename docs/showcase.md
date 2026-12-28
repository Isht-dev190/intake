# Showcase: recorded mode (S8.1) and landing page (S8.2)

The public showcase is a static site (ADR 0003): Next.js `output: "export"` into `apps/web/out/`, no server, no API,
no Vercel-only feature. It is built from a **recorded snapshot**, a JSON file written by `scripts/export_recorded.py`,
so every document, result and run on it is one that the pipeline recorded. The app itself (`pnpm build`) is unchanged.

## Only public-dataset documents (ADR 0023, proposed)

Only documents from public datasets may be exported (PROJECT.md §2: the MVP uses public datasets only), and the
exporter checks it in code:

- **Every document must be a file of the fetched dataset.** Its sha256 must be the hash of one of the unpacked CORD v2
  images (`evals/data/cord-v2/raw/<revision>/<split>/images/`, written by `scripts/fetch_cord.py` from parquet files
  checked against the committed manifest; `--dataset-root` for another location), and its filename must be that
  file's name. A filename alone proves nothing (the client chose it); the hash does.
- **One document that fails refuses the whole export.** Nothing is renamed and published; the refusal names document
  IDs only. With no dataset files fetched, every export is refused.

The dataset's own tenant, `public-samples`, can't be read here: the `api` role is refused it (migration 0009), API
keys and sign-in refuse it too, and no read-only export role exists (follow-up 123). Reading the database directly
would break "the UI reads state through the API" (CLAUDE.md §5). So the exporter reads one tenant that the maintainer
names, holding dataset files uploaded through the API:

- `--tenant <uuid>` names the tenant, and `--i-confirm-this-data-is-public` confirms it. Without the confirmation
  nothing is read.
- The credential must belong to that tenant. Set `INTAKE_EXPORT_API_KEY` to an `intake-keys` key of the tenant (it is
  read from the environment only, never a flag, never printed or written); the key's own tenant must equal
  `--tenant`, and the key is sent only over https or to a loopback API.
- Without a key the API serves its loopback dev tenant. That tenant is **refused by default**: it holds whatever was
  uploaded while developing. `--allow-local-dev-tenant` lifts that; the dataset check still applies.
- `--tenant` naming `public-samples` is refused with the reason above.
- Before any other read the export asks the API which tenant it acts for (`GET /whoami`) and refuses unless it is
  `--tenant`: the API's dev tenant is a setting, so the local-dev ID alone does not say which tenant answers.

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
- Dropped: the rejected reason (reviewer free text), `is_public_sample` (always false through the API), delivery,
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
INTAKE_EXPORT_API_KEY=... uv run --no-sync python ../../scripts/export_recorded.py \
    --tenant <uuid> --i-confirm-this-data-is-public --registry-run-id <eval run id> \
    --out ../web/snapshots/recorded.json
# It prints the snapshot_id: add its "showcase snapshot" row to docs/PROJECT.md §12, then
cd ../web
pnpm build:showcase --snapshot snapshots/recorded.json     # or INTAKE_RECORDED_SNAPSHOT=... pnpm build:showcase
```

`apps/web/snapshots/` is gitignored: a snapshot is committed only on purpose (`git add -f`).

The result is `apps/web/out/`, a plain folder any static host serves (`trailingSlash`, so each page is
`<path>/index.html`). A snapshot with no documents is refused: there would be nothing to show.

How the build works: `INTAKE_RECORDED_SNAPSHOT` switches `next.config.ts` to the showcase config, which builds only
route files named `*.showcase.tsx` (`pageExtensions`). The app's own routes, its proxy, instrumentation and Server
Actions are not in that build. The showcase routes are `/` (the landing page), `/documents`, one page per document,
`/runs`, and `/review` and `/sign-in` as read-only explanations; every page shows a banner with the snapshot's date
and commit. Next.js generates page route types only for `page.tsx` files, so the showcase build type-checks with
`tsconfig.showcase.json` (the app's route files left out); `pnpm typecheck` checks every file against the app's route
types.

## The test fixture

`apps/web/fixtures/showcase-test-snapshot.json` is a hand-written, synthetic snapshot for testing the build
(`pnpm build:showcase:fixture`) and the schema (`apps/api/tests/test_export_recorded.py`). It is marked
`test_fixture: true`, its filenames are `synthetic-fixture-NNNN.png` (valid only in a fixture), and the site then says
"Test fixture: synthetic data, not results" on every page. Nothing in it is a recorded run; never deploy a build made
from it. `pnpm build:showcase` refuses it; only `build:showcase:fixture` passes the `--fixture` flag that allows it.
A deploy workflow (8.0) must build with `build:showcase`, never the fixture script.

## Open

- No real snapshot exists yet: no extraction of a public dataset has been exported (the one recorded CORD run,
  `eval-20261226-081234-447-91ec`, is an eval run, not an export).
- CORD v2 is CC-BY-4.0: every page of a snapshot whose dataset is CORD carries the credit (`DatasetCredit`,
  `apps/web/src/lib/attribution.ts`); the fixture has none. Not yet seen in a browser (follow-up 126).
- The landing page names registry entries from `apps/web/src/lib/showcase.ts` but quotes no figure: §12 allows only
  published eval rows to be quoted as results, and those rows are measurements (follow-up 129).
  `apps/api/tests/test_showcase_registry.py` checks each run ID is a registry row and each number in an entry is in it.
- `tools/browser-check/check_screens.py --showcase-only --showcase-url <url>` checks every showcase page, light and
  dark, with Tab focus. The faults it found on a fixture build are fixed; browser check pending (follow-ups 530, 126):
  a fixture build is never a `docs/runs` record, so no recorded check exists yet. No build from a real snapshot, and
  no real static host (8.0), yet (follow-up 126).
- On Windows, `next build` writes the segment prefetch files under nested folders instead of the flat names the
  router asks for, so every prefetch would be a 404; `build:showcase` moves them to the flat names after the build
  (`scripts/showcase-segments.mjs`, follow-up 560).
