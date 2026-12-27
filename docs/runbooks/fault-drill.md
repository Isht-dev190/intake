# Fault drill (ADR 0015, 2.4)

`scripts/fault_drill.py` runs the real API and `intake-worker` processes against a scratch database and injects the
faults ADR 0015 names that need no paid service. It makes no model call and spends nothing: extract talks to a fake
Ollama served by the script on loopback. Run it after a change to retries, timeouts, the stage runner, the
maintenance worker or delivery, and record each run in `docs/incidents/`.

## Before you start

- Compose `db`, `objects`, `s3` and `parser` running and healthy (`docker compose ps`). The `parse-driver` image must
  carry the current `intake_api` (`docker compose build parse-driver` after a change to it); the drill starts its
  own one-off container of that service, so the running one keeps serving the dev database.
- Local credentials present (`uv run intake-dev credentials`, run once).
- About 1 GB of free memory: the API, four host workers and one parse-driver container (512 MB cap), plus the
  parser's own use.
- Nothing else needed: no Ollama, no Gemini key, no network beyond loopback and the Compose services.

## Run

```sh
cd apps/api
uv run --no-sync python ../../scripts/fault_drill.py
```

It took about 8 to 10 minutes before the webhook-500 fault became a 5-minute outage (2026-12-27); it now takes at least 5 minutes longer, and the fault alone can wait up to 300 s plus deliver's 2555 s bound plus 120 s (an estimate from the bounds; the new form has not been run). Options: `--database intake_drill_x` (the name must start with `intake_drill`; the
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
   receipts (hand-built PDFs; 9 documents in all):

| Fault | Injected | Passes when |
|---|---|---|
| baseline | nothing | the receipt is delivered once, signature valid |
| worker-killed | the extract worker hard-killed while its model call is held open | the job is left `doing`, the maintenance worker's stalled check retries it, the lost run closes as `WorkerLost`, the document is delivered once |
| provider-down | the fake Ollama's listener closed until the provider pause has started and the document is waiting, then restored | 3 attempts, all `ProviderUnavailableError`, start the pause; the document defers (`waiting`, `ProviderPaused`) instead of going `dead`; after the restore the probe succeeds, the pause is cleared and the document is delivered with no operator retry, within 5 attempts |
| webhook-500 | the receiver answering 500 for 300 s (`WEBHOOK_OUTAGE_S`) from the document's first delivery attempt, then 200 | deliver retries on its own schedule (`queue.retry_policy("deliver")`: 10 attempts, 5 s base, 30 min cap), at least 2 attempts with one event ID during the outage, the stage never goes `dead`, and the document is delivered once with no operator retry (follow-ups 93, 265). Up to about 50 min in the worst case (300 s + 2555 s + 120 s, from the bounds). Drills before 2026-12-27 ran the older form (500 until `dead` after 5 attempts, then an operator retry) |
| held-replies | every model reply held 90 s, 5 extract jobs in flight (`INTAKE_OLLAMA_MAX_CONCURRENCY` raised to the worker's 5; the default is 1) | 5 calls held at once, no extract session idle in a transaction, every API read answered, all 5 delivered |

Throughout, a sampler reads `/healthz/ready`, `/documents` and the current document every 0.25 s; a read counts as
answered if it returns 2xx within 2 s (a first value for the drill, not a service level). The record keeps the
spread per phase.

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

The drill record lists these on every run: a real Ollama (none runs on this machine), Gemini rate limits and 429
deferral, the provider pause only with connections refused (no 429, no `INTAKE_EXTRACT_PAUSE_ON_QUOTA`, no pause
long enough to use up a document's attempts), the queue-age alert, the per-provider bulkhead at its default of one
call, readiness reporting Ollama as `degraded` (the API does not check Ollama), and killing the parse driver
mid-parse (covered by `tests/test_crash_recovery.py` with a test worker, not by the drill).

Run `fault-drill-20261225-060606` ran the earlier provider-down and held-replies checks against the built provider
pause and bulkhead, and failed both: the record and its postmortem are in `docs/incidents/`.
