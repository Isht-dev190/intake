# Review follow-ups

Findings that can only be settled when their mechanism is built (review of ADRs 0006–0017, 2026-12-21; 0.6, 2026-12-23).
Each row is closed in the section named, with a test or a probe, and then deleted from this file.

| # | Section | Finding | Where | What closes it |
|---|---|---|---|---|
| 3 | 1.3 or 1.6 | Reviewer approve and reject are guarded transitions but not jobs. The review form must submit the generation it showed, so an approval can't land on a re-extracted document whose new fields the reviewer never saw | ADR 0012 | A test: re-extract while a review is open, then approve; the approval is refused |
| 4 | 1.3 | A `retrying` stage whose Procrastinate job has already failed or been deleted shows "Retrying" forever, and no queue-age alert fires. The sweeper marks such a stage `dead`; reprocess resets the stage status to `ok` | ADR 0011, ADR 0012, ADR 0015 | A test: delete the job of a retrying stage; the next sweep marks it dead |
| 5 | 1.3 | A re-extract at generation g+1 reads the parse artefact written at g. The extract input is the document's current parse artefact, not a lookup by (document, generation) | ADR 0015, ADR 0012 | A re-extract test |
| 6 | 1.3 | "Enqueue only, no read access" may not be grantable if Procrastinate's defer returns the job ID (`RETURNING` needs SELECT) | ADR 0017 | Read Procrastinate's defer SQL; adjust the grants and the ADR |
| 7 | 1.4 | Recycling the container relies on a Docker restart, which the 10-second rule may not cover. If the supervisor is PID 1 it must reap orphans, or zombie entries fail the "no process remains" check | ADR 0010 | A probe of the restart path; a zombie-reaping test |
| 8 | 1.4 | SysV IPC objects (shared memory, semaphores, message queues) outlive the child that made them and are not files. Clear them between children | ADR 0010 | Add `ipcs` (or `/proc/sysvipc/*`) to the leftover-state test; probe `--ipc=none` |
| 9 | 1.4 | Unverified Docker behaviour: a writable `/dev/shm` by default; what `ipc: none` mounts; same-user tracing under the default seccomp profile on Docker Desktop's kernel | ADR 0010 | `docker run --read-only --ipc=none` probes |
| 10 | 3.3 | "Tokens per doc" and "Cost per doc" carry no spread in the registry; tokens vary across repeats, especially with thinking on | PROJECT.md §12 | Add spread columns before the first registry row |
| 13 | 3.4 | `pnpm audit` fails on high and above, while `uv audit` fails on any advisory. Align the thresholds once real advisories show which is too noisy | ADR 0008 | One threshold recorded in ADR 0008 |
| 14 | 5.1 | SeaweedFS's per-bucket `Write` includes overwrite and delete, so the API key can replace or delete an upload; `uploads` is immutable by convention only (ADR 0013 known gap) | ADR 0013 | `test_api_cannot_delete_uploads` stops failing (it is a strict xfail): policy-based IAM with `s3:PutObject` only, or object lock |
| 15 | 1.3 | Keyset pagination on (created_at, id) is untested for rows sharing one timestamp, and `documents_inbox` has no `id` column; check the plan under RLS with EXPLAIN | `documents.py` list | A test that inserts several documents in one transaction, then pages through them; an EXPLAIN note |
| 16 | 5.4 | `intake-db setup` creates the `local-dev` tenant in every environment | `dbadmin.py` | Gate it behind a flag (or a dev-only command) before any non-local database exists |
| 17 | 2.3 | No rate limit on `POST /documents`; each request holds up to 20 MB in memory (CLAUDE.md §8) | `documents.py` upload | A per-tenant limit and a concurrency cap, with a 429 test |
| 18 | 2.2 | An object put whose document insert then fails is an orphan with no cleanup (it is reused by an identical later upload) | `documents.py` upload | A maintenance task that deletes upload objects with no document row older than a grace period |
| 19 | 1.4 | `settings.py` imports dev tooling to find `infra/local/` via `parents[4]`, which points into site-packages in a non-editable install (harmless: the folder check fails) | `settings.py`, `devsetup.py` | Containerised services set `INTAKE_CREDENTIALS_DIR`, or the lookup moves out of settings |
| 20 | 1.3 | The CI Postgres service repeats compose.yaml's digest; Dependabot updates only compose.yaml, so the two can drift silently | `ci.yml` | A ci-scripts check that the two digests match |
