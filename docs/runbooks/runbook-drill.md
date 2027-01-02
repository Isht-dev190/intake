# Runbook: the runbook drill (roadmap 7.4)

`scripts/runbook_drill.py` runs, as written, the steps of four runbooks that need no third party, against a scratch
database, and records the outcome as `docs/runs/runbook-drill-<ts>-<ms>-<hex>.json`:

| Step | Runbook | What it shows |
|---|---|---|
| `api-key-rotation` | [key-rotation.md](key-rotation.md#api-keys) | `intake-keys create`, `list`, `revoke`; both keys work during the switch, an upload retried with the new key and the same `Idempotency-Key` gets the first document back, the revoked key gets the same 401 as an unknown one, a second revoke exits 1 |
| `webhook-secret-rotation` | [key-rotation.md](key-rotation.md#webhook-signing-secrets) | a second endpoint on the same URL; one event to both, same `webhook-id`, each signed with its own secret; an old-endpoint row still failing at the disable is skipped `dead` (`EndpointDisabled`); then only the new secret signs |
| `dead-letter-retry` | [dead-letters.md](dead-letters.md) | a receiver's 410 sends deliver `dead` (`PermanentError`); found through `/runs/stages?outcome=dead`; retried after the fix, same `webhook-id`; a second retry is a 409 |
| `provider-pause-clear` | [provider-pause.md](provider-pause.md#clear) | a live pause (a fake Ollama refusing connections), seen in `/healthz/ready`; the runbook's UPDATE clears it; a new document extracts at once; the deferred one keeps its schedule |
| `database-restore` | [database-restore.md](database-restore.md) | dump, `createdb`, `pg_restore`, the database-ACL step, the runbook's checks, a catalog and row-count comparison, a service role's tenant read on the copy, the clean-up |
| `secret-hygiene` | key-rotation.md | no key or webhook secret of the run in any process log |

Recorded runs: `runbook-drill-20261228-155604-543-f183` (2026-12-28, clean `6c55695`, 6 of 6 passed). What it does not cover is listed in each record's
`not_covered` (follow-up 550).

## Run it

Needs the Compose `db`, `objects`/`s3` and `parser` services running and the local credentials
(`uv run intake-dev credentials`). On a clean commit, for the record:

```sh
cd apps/api
uv run --no-sync python ../../scripts/runbook_drill.py
```

It takes several minutes (the provider pause step waits out a deferred document's schedule). Options:
`--database intake_drill_<name>` (the name must start with `intake_drill`; the restore copy is `<name>_restore`),
`--out-dir` (default `docs/runs`; use a temp folder for a trial run), `--log-dir`, `--keep-db`. Exit 0 only when
every step passed and the teardown left nothing.

## What it touches

- A scratch database it creates and drops, and its restore copy, dropped too. Never the dev database.
- The shared object store, only under a fresh tenant's prefix, deleted at the end with the maintenance keys.
- One one-off `parse-driver` container (`docker compose run`, removed at the end) and `docker compose exec` into
  the `db` container for `psql`, `pg_dump`, `pg_restore`, `createdb`, `dropdb` and `rm` of its own dump under
  `/tmp`. It never restarts a Compose service.
- No real model call (a fake Ollama on loopback), no maintenance worker, `INTAKE_ORPHAN_SWEEP=off` in every process.

## Secrets

The API keys and webhook secrets the drill creates live in its memory only. The record and the console carry labels
(`<old-key>`, `<new-prefix>`, `<old-secret>`); a record that held one before redaction is flagged and fails
(`withheld_values_redacted`), and the `secret-hygiene` step fails if any process log holds one. The dump holds the
webhook secrets in plaintext (ADR 0018): it stays inside the container and is removed in the step and again in the
teardown (`dump_removed` in the record).

## After a run

Add an entry to `docs/reliability-log.md` and a row to the results registry (`docs/PROJECT.md` §12) for a
committed record; a failed step stays in, written plainly. A step that fails because the runbook is wrong is fixed
in the runbook, not in the drill's expectation.
