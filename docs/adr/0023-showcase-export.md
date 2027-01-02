# 0023 Showcase export: only dataset files, checked by hash, every snapshot a registry row

Status: accepted (2026-12-27, by the maintainer). Previously: proposed (written 2026-12-25 after the review of the 8.1 export; the export is built as described here and
awaits the maintainer's decision).

## Context
- **D25** (decided, ADR at the S8 gate): the showcase is recorded JSON with run IDs and a read-only UI. ADR 0003 makes
  the site static. This ADR is that gate's record for the export, the path that takes data out of the system to the
  public internet.
- **What may be published:** public-dataset documents only (PROJECT.md §2). In the system that data is the
  `public-samples` tenant, which only the `importer` role writes and the API never reads (ADR 0004, ADR 0017,
  migration 0009). CLAUDE.md §8: data-handling rules are enforced in code, not only in policy.
- **No compliant read of `public-samples` exists:** the API refuses it, API keys and sign-in refuse it, and there is no
  read-only export role (follow-up 123). Reading the database directly would break "the UI reads state through the
  API" (CLAUDE.md §5).
- **Every published number traces to a registry run** (CLAUDE.md §4). The showcase pages show stage durations, model
  latencies and costs from the snapshot.
- The first version took a maintainer's flag (`--i-confirm-this-data-is-public`) as the guard and renamed any
  non-dataset filename to a placeholder, publishing that document's extracted content; the review of 2026-12-25 found
  that a High.

## Options
1. **No export (simplest):** the showcase shows only prose and registry links. Nothing leaves, but D25's recorded
   pages can't exist.
2. **A maintainer-confirmed tenant through the API, guarded by a flag** (the first version). Cheap; the guard is a
   person's word, and a private document is published under a placeholder name.
3. **A maintainer-named tenant through the API, guarded in code by the dataset's own files:** every document's sha256
   must be the hash of a file of the fetched dataset (the unpacked CORD v2 images, themselves checked against the
   committed parquet manifest) and its filename that file's name; any other document refuses the whole export. The
   snapshot must name registry runs, gets its own ID, and the build refuses it until that ID is a registry row.
4. **A read-only `exporter` role allowed `public-samples`** (an ADR 0017 amendment and a migration), read through a
   new API path or by the exporter as that role, allowing only `is_public_sample` documents. The cleanest boundary,
   but a new role, a policy change and a new read path.
5. **An export mode in the importer:** the importer already holds `public-samples` rights; it would gain a read path.
   Mixes a write-only ingestion role with publication.

## Decision
Option 3 now; option 4 (or 5) when follow-up 123 is decided.

- **Which data:** only documents that are files of the fetched dataset, by content hash and filename
  (`export_recorded.check_dataset_documents`). One document that fails refuses the whole export, naming document IDs
  only; nothing is renamed and published. No dataset files fetched means every export is refused.
- **By which role and how:** the exporter is a script the maintainer runs locally. It reads one tenant through the
  API with that tenant's API key (`INTAKE_EXPORT_API_KEY`, environment only, https or loopback only), or the loopback
  dev tenant with `--allow-local-dev-tenant`. Every record is copied through an allowlist; reviewer text, reviewer
  identities, webhook URLs and bodies, endpoint and event IDs and tenant IDs are dropped, and the schema check
  refuses a snapshot that still holds any of them or a credential-shaped string.
- **Which numbers:** `--registry-run-id` is required; a snapshot that isn't the test fixture must name registry runs
  (`validate_snapshot`). Each export gets `snapshot_id` (`showcase-<UTC date>-<time>`); the maintainer adds its row
  to the results registry, and `pnpm build:showcase` refuses a snapshot whose ID or runs are not rows there.
- **The fixture:** the hand-written synthetic snapshot builds only with `--fixture` (only `build:showcase:fixture`
  passes it), its filenames are `synthetic-fixture-NNNN.png` (valid only with `test_fixture: true`), and every page
  says it is a fixture. Exported snapshots go to the gitignored `apps/web/snapshots/`.

## Consequences
- No real snapshot can exist until CORD v2 is fetched and a tenant holds only dataset files uploaded through the
  API: the export refuses an empty manifest.
- Dataset files uploaded through the API land in an ordinary tenant (with `is_public_sample = false`); the hash check,
  not the flag, is what makes their export safe. `public-samples` itself stays unexported until option 4 or 5.
- A dataset file is public by its licence; its extraction, verdict and run records are ours to publish. CORD v2 is
  CC-BY-4.0, so the pages must credit it (follow-up 124).
- The build reads `docs/PROJECT.md` for registry rows: a renamed registry section breaks the build, loudly.
- Not covered: a snapshot hand-edited after export (the build re-checks the envelope, the registry rows and the
  fixture flag, not the dataset hashes); the exporter reading a different dev tenant than `LOCAL_DEV_TENANT_ID`
  without a key (follow-up 128, closed 2026-12-26: the exporter now asks `GET /whoami` before any other read
  and refuses an API acting for another tenant; the hash check still bounds what can be published).

## Revisit when
- Follow-up 123 is decided (an exporter role or an importer export mode): then only `is_public_sample` documents are
  exported and the confirmation flag goes.
- A second dataset is used: its manifest needs its own loader and filename pattern.
- The showcase gains a live backend (after S8): this static export no longer applies.

## Update 2026-12-27: the export reads `public-samples` as the `exporter` role (follow-up 123, decision A13)

Option 4 is built; it replaces the per-tenant path, which is removed. `scripts/export_recorded.py` now runs the API's
own read routes in-process (`exporter_client`): the app's code, an in-process transport that refuses every method but
GET, the tenant fixed to `public-samples`, and the database login `exporter` (ADR 0017 amendment of 2026-12-27:
SELECT only, public-samples rows only). The client refuses any other database login. There is no API key, no
`--tenant`, no `--i-confirm-this-data-is-public` and no `--allow-local-dev-tenant` any more: there is no other tenant
it could read. The fail-closed rules stay: the database login must be `exporter`, checked by the URL and by the
database itself (`check_database_login`: `current_user`, no superuser, no BYPASSRLS; review of wave 11), whose
policies show it public-samples rows only; `GET /whoami` must answer public-samples before any other read (a wiring
check only: the tenant override this script sets answers it, so it proves the routes use the override, not which
rows the database shows); every
document must be a public sample (`is_public_sample`) **and** a file of the fetched dataset by sha256 and filename, or
the whole export is refused; `--registry-run-id` is still required, the allowlist and the snapshot check are
unchanged, and so is the build's registry check. The consequences above that describe dataset files uploaded to an
ordinary tenant no longer apply: those documents are not exported; files reach the showcase through the importer.
Tests: `apps/api/tests/test_export_recorded.py` (seeded public-samples rows, another tenant's dataset file never
read, the role and GET-only refusals). Not yet done: a real snapshot from imported CORD v2 documents.
