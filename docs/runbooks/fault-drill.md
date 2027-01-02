# Fault drill (ADR 0015, 2.4)

`scripts/fault_drill.py` runs the real API and `intake-worker` processes against a scratch database and injects the
faults ADR 0015 names that need no paid service. It makes no model call and spends nothing: extract talks to a fake
Ollama served by the script on loopback. Run it after a change to retries, timeouts, the stage runner, the
maintenance worker or delivery, and record each run in `docs/incidents/`.

## Before you start

- Compose `db`, `objects`, `s3` and `parser` running and healthy (`docker compose ps`). The `parse-driver` image must
  carry the current `intake_api`, built from the commit you run on with its revision label (after a change to it,
  and before a run for the record):

  ```powershell
  $env:INTAKE_GIT_REVISION = git describe --always --dirty --abbrev=40 --exclude="*"
  docker compose build parse-driver
  ```

  A plain `docker compose build` labels the image "unknown". The drill starts its own one-off container of that
  service, so the running one keeps serving the dev database.
- Local credentials present (`uv run intake-dev credentials`, run once).
- About 1 GB of free memory: the API, four host workers and one parse-driver container (512 MB cap), plus the
  parser's own use.
- Nothing else needed: no Ollama, no Gemini key, no network beyond loopback and the Compose services.

## Run

```sh
cd apps/api
uv run --no-sync python ../../scripts/fault_drill.py
```

It took about 8 to 10 minutes before the webhook-500 fault became a 5-minute outage (2026-12-27); it now takes at least 5 minutes longer, and the fault alone can wait up to 300 s plus deliver's 2555 s bound plus 120 s (an estimate from the bounds; the new form has not been run). The four faults added for follow-up 84 (peer-unreachable, quota-429, bulkhead-default, queue-age) add roughly 10 to 15 minutes more (an estimate from their waits, not a recorded run). The long-outage fault (follow-up 641) waits out two outages of a pause and two backoffs each and the third pause of the second: its own wait bounds come to about 27 minutes at most (`long_outage_limit_s`, 510 s, for each half, 180 s for the bridge document and up to 390 s for the recovery), an estimate from the bounds; it has not been run. Options: `--database intake_drill_x` (the name must start with `intake_drill`; the
dev database is refused), `--out-dir` (default `docs/incidents`), `--log-dir` (worker logs; default a new temp
folder, never committed), `--keep-db` (leave the scratch database for inspection, and the drill tenant's objects
in the store, since its rows point at them; the script prints both; drop the database by hand afterwards, and leave
the objects to follow-up 329's cleanup or remove them under that tenant's prefix only).
Exit code 0 means every fault passed; 1 means a fault failed, setup stopped or a teardown step failed (the record
says which: `setup_error`, `teardown_error`).

## What it does

1. Builds the scratch database (default `intake_drill`) with the tests' admin bootstrap and the Alembic
   migrations, and adds one drill tenant (a random ID, so its objects never mix with the dev tenant's).
2. Starts, each as its own database role with its own credentials folder: the API on a free loopback port (acting
   for the drill tenant), the extract worker (`text` mode, `--concurrency 5`, pointed at the fake Ollama, Gemini
   switched off), validate, deliver (loopback webhooks allowed for the receiver's port only), maintenance (with
   `INTAKE_ORPHAN_SWEEP=off`: the object store is shared with the dev database), and a `docker compose run`
   container of `parse-driver` pointed at the scratch database.
3. Registers a webhook endpoint at the script's receiver and runs the faults in order, each on its own synthetic
   receipts (hand-built PDFs; 18 documents in all):

| Fault | Injected | Passes when |
|---|---|---|
| baseline | nothing | the receipt is delivered once, signature valid |
| subtotal-receipt | nothing: the same receipt with `SUBTOTAL 7.75` printed, the fake model answering it with that subtotal (follow-up 610) | the document reaches `delivered` with one verdict, `accepted`, whose total is `trusted`, and is delivered once (the baseline's end-state checks). The parser's layout gives SUBTOTAL and TOTAL on one visible line; `receipt-rules-v8` places the total by its own label there. Under v6 and v7 (`rules.label_kinds` labelled no total on such a line) this receipt went to `needs_review`, a false review; no drill has yet run this check under v8 |
| worker-killed | the extract worker hard-killed while its model call is held open | the job is left `doing`, the maintenance worker's stalled check retries it, the lost run closes as `WorkerLost`, the document is delivered once |
| provider-down | the fake Ollama's listener closed until the provider pause has started and the document is waiting, then restored | 3 attempts, all `ProviderUnavailableError`, start the pause; the document defers (`waiting`, `ProviderPaused`; with `INTAKE_EXTRACT_FREE_PROBES` above 0 a failed probe's `ProviderProbeFailed` also counts as waiting on the pause, `fault_drill.waits_on_pause`) instead of going `dead`; after the restore the probe succeeds, the pause is cleared and the document is delivered with no operator retry, within 5 attempts |
| peer-unreachable | the fake Ollama's port taken over by a tarpit (a loopback listener that accepts every connection and never answers), the extract worker restarted with `INTAKE_OLLAMA_TIMEOUT_S=15` (default 120); then the working fake back on the same port | 3 attempts, each waiting the 15 s timeout (a hang, not a refusal), all `ProviderUnavailableError`, start the pause; the time from upload and from the first connection to the pause is recorded; the document defers (`ProviderPaused`) instead of going `dead`; after the restore the probe clears the pause and the document is delivered with no operator retry, within 5 attempts. The extract worker is restarted with the default timeout afterwards |
| long-outage | the extract worker restarted with `INTAKE_EXTRACT_FREE_PROBES=0` and the fake Ollama stopped until the document is `dead`; the fake back, the pause's end set to now on the scratch database and a new document uploaded (a fresh pause for the second half); the worker restarted with `INTAKE_EXTRACT_FREE_PROBES=3` (`LONG_OUTAGE_FREE_PROBES`, a first value for the drill) and the fake stopped until the second document has made 2 failed probes, then restored; the worker restarted with the drill's default afterwards | free probes off (ADR 0015 as accepted): 3 failures, then 2 failed probes, each an attempt, so the document is `dead` at extract after 5 attempts, all `ProviderUnavailableError`, its waits `ProviderPaused` only, and it stays dead once the provider is back (an operator retry, row 93): recorded as the expected behaviour, not a failure. The new document's probe clears the pause. Free probes on: the same 3 failures and 2 failed probes, but the probes defer it (`ProviderProbeFailed`, no attempt), so it waits at `parsed`; after the restore it is delivered with no operator retry, within 5 attempts, and the pause is cleared |
| quota-429 | the fake answering one chat 429 (Retry-After 30, a per-minute quota id), then for a second document one chat 429 (Retry-After 45, a `PerDay` quota id, RetryInfo 50 s), Google-style bodies; `INTAKE_EXTRACT_PAUSE_ON_QUOTA=true` (the default) set explicitly; then the pause's end set to now on the scratch database and a third document uploaded | rate limit: the document defers for the Retry-After (30 s), one failure counted, no pause, delivered after the wait. Quota: one 429 starts the pause at once, set for 900 s (the 15 min floor over the 50 s RetryInfo) with reason `ProviderUnavailableError 429`; the document's own deferral waits the Retry-After (45 s); `/healthz/ready` is `degraded` (HTTP 200) with `ollama` `paused`; the document's retry defers on the pause (`ProviderPaused`) without a call. With the pause's end brought forward (a stand-in for waiting 900 s), the third document's probe clears the pause and wakes the waiting document; both delivered once |
| bulkhead-default | the extract worker restarted with `--concurrency 3` and `INTAKE_OLLAMA_MAX_CONCURRENCY` unset (default 1) once 3 documents were parsed; each chat held 20 s until the other jobs had deferred | one call in flight at most; the other 2 jobs defer as `ProviderBusy` after the 10 s slot wait, using no attempt; all 3 delivered, each with one provider call |
| queue-age | the validate worker stopped, one document's validate job queued, its queue time set back 960 s on the scratch database (the shipped 900 s threshold; there is no setting for it); then the worker restarted | no validate alert in the maintenance log before; the maintenance worker logs `queue age alert: oldest due validate job ...` as a warning within 90 s; the document is delivered once the worker is back; the next queue-age check (a succeeded `intake.maintenance.queue_age` job started after that) logs no validate alert |
| webhook-500 | the receiver answering 500 for 300 s (`WEBHOOK_OUTAGE_S`) from the document's first delivery attempt, then 200 | deliver retries on its own schedule (`queue.retry_policy("deliver")`: 10 attempts, 5 s base, 30 min cap), at least 2 attempts with one event ID during the outage, the stage never goes `dead`, and the document is delivered once with no operator retry (follow-ups 93, 265). Up to about 50 min in the worst case (300 s + 2555 s + 120 s, from the bounds). Drills before 2026-12-27 ran the older form (500 until `dead` after 5 attempts, then an operator retry) |
| held-replies | every model reply held 90 s, 5 extract jobs in flight (`INTAKE_OLLAMA_MAX_CONCURRENCY` raised to the worker's 5; the default is 1) | 5 calls held at once, no extract session idle in a transaction, every API read answered, all 5 delivered |

Throughout, a sampler reads `/healthz/ready`, `/documents` and the current document every 0.25 s; a read counts as
answered if it returns 2xx within 2 s (a first value for the drill, not a service level). The record keeps the
spread per phase.

   The record keeps the working tree as `working_tree` (follow-up 523; the shared `intake_evals.tree_state` block):
   tracked changes (`dirty_tracked`) apart from untracked paths (`untracked_count`); untracked records (a file
   directly in `docs/runs/` or `docs/incidents/` with a recorder's name, `tree_state.RECORD_NAME`) are named
   (`untracked_records`) and do not make `dirty` true; any other untracked path, there or elsewhere, is counted,
   never named, and makes `dirty` true; a git failure gives `verified: false` and `dirty: null`, never a clean
   tree. `tree_dirty` keeps its old meaning (any change, untracked files included), as in the other recorders.

   The record keeps the parse-driver container's image label as `parse_driver_image_revision` (follow-up
   810): `label`, `commit`, `matches_commit` and `note`; null if the container never started. `matches_commit` is
   true only when the label names the recorded commit (7 or more hex characters, one a prefix of the other). It
   checks the label, not the image's contents: "unknown" (built without `INTAKE_GIT_REVISION`), no label, another
   commit or `<sha>-dirty` (uncommitted tracked changes; untracked files are not seen) is not a match, `note` says
   which, and the `<run id>.md` summary gets a "Parse-driver image: ..." line. A mismatch never fails a fault, but
   the parse step may have run other code than the commit's: rebuild and drill again before quoting it. The running
   Compose `parser` service's image is recorded the same way, as `parser_image` and `parser_image_revision` (null
   when no `parser` container runs), with a "Parser image: ..." summary line on a mismatch (follow-up 366).

4. Kills every process it started, removes the container, deletes the drill tenant's objects from the `uploads`
   and `artefacts` buckets with the maintenance keys (listing from the tenant's prefix only; `store_cleanup` in the
   record gives the counts removed and left; `{"skipped": "keep-db"}` with `--keep-db`), drops the scratch
   database, and writes `<run id>.json` and `<run id>.md` to the output folder. Each step runs even if an earlier
   one failed; the failed steps are named in `teardown_error`. Local paths (the log folder, the home folder) are replaced in the record.

## After the run

- Add the postmortem sections (`docs/incidents/README.md` template) under the summary in `<run id>.md`.
- Add the run ID to the results registry in `docs/PROJECT.md` before quoting any timing from it.
- A failed check is a finding: record it, and open a row in `docs/review-followups.md` for the fix.

## If it is interrupted

Ctrl+C runs the cleanup. If the script itself is killed, clean up by hand:
- `docker ps --filter name=intake-drill-parse` and `docker rm -f <name>`;
- stop the leftover `python` processes started from `apps/api` (their PIDs are in the console output);
- drop the scratch database: `cd apps/api && uv run --no-sync python -c "import psycopg; from intake_api.dbadmin import AdminSettings, libpq_dsn; c = psycopg.connect(libpq_dsn(AdminSettings().admin_database_url), autocommit=True); c.execute('DROP DATABASE IF EXISTS intake_drill WITH (FORCE)')"`.

If the script is killed before its teardown, the drill tenant's objects stay in the `uploads` and `artefacts`
buckets (a few KB per document; nothing reads them once the database is dropped). Drills before 2026-12-27 left
theirs there; they are counted, not deleted, in follow-up 329.

## Not covered

The drill record lists these on every run (`NOT_COVERED`): a real Ollama over Tailscale (fakes only: a closed port
and a loopback tarpit stand in; dropped packets with no SYN-ACK are not injected), the peer-unreachable fault's cut
timeout, a real 429 (the fake sends Google-style ones; Gemini is off) and the quota pause's floor not waited out,
the long-outage fault restoring the provider after the failed probes that send a document dead by default rather than at the backoff cap, free probes used up (covered by `tests/test_free_probes.py`) and its fresh pause between halves set on the scratch database, the queue-age alert by a backdated job rather
than a 15-minute wait and not through Sentry, the bulkhead at its default in one process only (the cross-process
slot leases are covered by tests), the `/runs` provider line not looked at (follow-up 105), the deliver dead letter,
and killing the parse driver mid-parse (covered by `tests/test_crash_recovery.py` with a test worker, not by the
drill). The faults' pieces are tested in `tests/test_fault_drill.py` and `tests/test_fault_drill_faults.py` (the
tarpit, the fake's 429s through the real client and pause, the queue-age injection against the shipped threshold,
the tree state).

Run `fault-drill-20261225-060606` ran the earlier provider-down and held-replies checks against the built provider
pause and bulkhead, and failed both: the record and its postmortem are in `docs/incidents/`.
