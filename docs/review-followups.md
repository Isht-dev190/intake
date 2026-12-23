# Review follow-ups

Findings from the review of ADRs 0006–0017 (2026-12-21) that can only be settled when their mechanism is built.
Each row is closed in the section named, with a test or a probe, and then deleted from this file.

| # | Section | Finding | Where | What closes it |
|---|---|---|---|---|
| 1 | 1.1 | A policy can't target "every role except `importer`". Write the restrictive INSERT policy `TO PUBLIC` with `WITH CHECK (current_user = 'importer' OR tenant_id <> '<public-samples id>')`, so a future `web` role is covered automatically | ADR 0017, ADR 0004 | The negative insert test runs as every non-importer role, not only `api` |
| 2 | 1.1 | Unverified Postgres rules: `USING` reused as the `WITH CHECK` when none is given; SELECT needed on columns named in `INSERT ... RETURNING`; an `after_begin` hook on an async session can run `set_config` | ADR 0017, ADR 0009 | A psql test and an async session test |
| 3 | 1.3 or 1.6 | Reviewer approve and reject are guarded transitions but not jobs. The review form must submit the generation it showed, so an approval can't land on a re-extracted document whose new fields the reviewer never saw | ADR 0012 | A test: re-extract while a review is open, then approve; the approval is refused |
| 4 | 1.3 | A `retrying` stage whose Procrastinate job has already failed or been deleted shows "Retrying" forever, and no queue-age alert fires. The sweeper marks such a stage `dead`; reprocess resets the stage status to `ok` | ADR 0011, ADR 0012, ADR 0015 | A test: delete the job of a retrying stage; the next sweep marks it dead |
| 5 | 1.3 | A re-extract at generation g+1 reads the parse artefact written at g. The extract input is the document's current parse artefact, not a lookup by (document, generation) | ADR 0015, ADR 0012 | A re-extract test |
| 6 | 1.3 | "Enqueue only, no read access" may not be grantable if Procrastinate's defer returns the job ID (`RETURNING` needs SELECT) | ADR 0017 | Read Procrastinate's defer SQL; adjust the grants and the ADR |
| 7 | 1.4 | Recycling the container relies on a Docker restart, which the 10-second rule may not cover. If the supervisor is PID 1 it must reap orphans, or zombie entries fail the "no process remains" check | ADR 0010 | A probe of the restart path; a zombie-reaping test |
| 8 | 1.4 | SysV IPC objects (shared memory, semaphores, message queues) outlive the child that made them and are not files. Clear them between children | ADR 0010 | Add `ipcs` (or `/proc/sysvipc/*`) to the leftover-state test; probe `--ipc=none` |
| 9 | 1.4 | Unverified Docker behaviour: a writable `/dev/shm` by default; what `ipc: none` mounts; same-user tracing under the default seccomp profile on Docker Desktop's kernel | ADR 0010 | `docker run --read-only --ipc=none` probes |
| 10 | 3.3 | "Tokens per doc" and "Cost per doc" carry no spread in the registry; tokens vary across repeats, especially with thinking on | PROJECT.md §12 | Add spread columns before the first registry row |
