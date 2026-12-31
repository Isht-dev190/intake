# Runbooks

Short, step-by-step procedures for operating Intake locally. Each step names the command and the file it comes
from; when the code changes, the runbook changes in the same PR. Incidents and drills are recorded in
`docs/incidents/` and summarised in `docs/reliability-log.md`.

## Operating

| Runbook | For |
|---|---|
| [workers.md](workers.md) | starting, checking and stopping the stage workers and the maintenance worker |
| [dead-letters.md](dead-letters.md) | finding `dead` documents and recovering them: retry or reprocess |
| [provider-pause.md](provider-pause.md) | a paused model provider: what started it, how to inspect it, when and how to clear it |
| [parse-sandbox.md](parse-sandbox.md) | the parser and its driver: health, lockdown checks, fixes |
| [logs.md](logs.md) | reading the logs |
| [sentry.md](sentry.md) | where the Sentry DSNs live, sending one test event by hand, what is and isn't sent |

## Security and access

| Runbook | For |
|---|---|
| [key-rotation.md](key-rotation.md) | rotating API keys and webhook signing secrets |
| [sign-in-accounts.md](sign-in-accounts.md) | signing an account out everywhere, resetting a password, disabling an account |
| [local-db-auth.md](local-db-auth.md) | Postgres password logins, and rotating the database passwords |

## Data

| Runbook | For |
|---|---|
| [database-restore.md](database-restore.md) | a `pg_dump` backup, a restore into a new database, and the destructive replace (maintainer only) |

## Drills and setup

| Runbook | For |
|---|---|
| [fault-drill.md](fault-drill.md) | running the fault drill (ADR 0015 2.4) and recording it |
| [runbook-drill.md](runbook-drill.md) | the runbook drill (roadmap 7.4): key rotation, webhook secret rotation, a dead-letter retry, clearing a live provider pause and a restore, run as written on a scratch database and recorded as `docs/runs/runbook-drill-*.json`; first recorded run `runbook-drill-20261228-155604-543-f183` |
| [e2e-slice.md](e2e-slice.md) | the end-to-end slice (roadmap 1.5): CORD dev receipts through the real API and workers with one real Ollama model call each, recorded as `docs/runs/e2e-*.json`; a smoke, not an eval |
| [docker-vmm.md](docker-vmm.md) | Docker Desktop on Docker VMM, sharing only `infra/` (follow-up 29) |
| [github-bootstrap.md](github-bootstrap.md) | creating the repo and applying its settings from `infra/github/` |
| [google-drive.md](google-drive.md) | the Google OAuth client and its JSON, the poller (`intake-worker drive`, Compose profile `drive`), connecting from the Drive screen, failed polls, disconnecting and the revoke at Google |
| [imap.md](imap.md) | pointing the IMAP poller at a test mailbox (`intake-worker imap`, Compose profile `imap`), the config folder, the sender allow-list, status, dead letters and retry |
| [ollama.md](ollama.md) | the GPU machine for eval batches (ADR 0004): driver, Tailscale, Ollama bound to its Tailscale address, the firewall rule, the tailnet policy and tags (set by hand: bootstrap), the laptop's URL file, the exposure probe (`scripts/probe_ollama.py`) and the digest pin |
| [google-sheets.md](google-sheets.md) | the Sheets callback URI and the client file for the deliver service, the exporter (`intake-worker sheets`), connecting, a failed or reconnect-needed target, a new sheet, disconnecting; the Drive output (a JSON file per receipt, on the same grant) |
| [mcp.md](mcp.md) | running `intake-mcp` (the Intake MCP server) for Claude Desktop or Claude Code with its own `mcp`-scoped API key, and what `push_document` needs |
