# Runbook: rotate API keys and webhook secrets

Neither has a "rotate" command: rotation is create the new one, move the user over, retire the old one. Both
secrets are shown once, at creation, and never again. Run the CLI from `apps/api`; it connects as `migrator`, to
the dev database `intake` unless `INTAKE_MIGRATOR_DATABASE_URL` names another (`dbadmin.AdminSettings`).
Never paste a key or secret into a log, an issue, a commit or a chat.

The runbook drill script runs both procedures below as written, apart from the receiver-side steps a person does
(`scripts/runbook_drill.py`, steps `api-key-rotation` and `webhook-secret-rotation`; `runbook-drill.md`); recorded
run `runbook-drill-20261228-155604-543-f183`.

## API keys (ADR 0019; `intake_api/apikeys.py`)

1. List the tenant's keys (prefixes only, never the key):
   `uv run intake-keys list --tenant <tenant id>`
   prints `prefix  scopes  created ...  last used ...  active|revoked ...  name`.
2. Create the new key: `uv run intake-keys create --tenant <tenant id> --name <label>`. The key goes to stdout,
   once; the confirmation with its prefix goes to stderr. Store it in the client's secret store.
3. Switch the client to the new key. Upload idempotency keys are per tenant, shared by all its API keys
   (`documents.py`), so a client that switches keys in the middle of a retry still gets its first document back.
4. Check the new key is used: `last used` of the new prefix is set (stamped at most once a minute,
   `LAST_USED_RESOLUTION_S`), and the old one stops moving.
5. Revoke the old key: `uv run intake-keys revoke --tenant <tenant id> <prefix>` prints `revoked <prefix>`; exit 1
   with `no active key` if the prefix is wrong or already revoked.

Revocation applies to the next request: every request looks its key up again (`apikeys.verify_key`), with no cache.
A revoked key gets the same 401 as an unknown one. A leaked key: revoke it first (step 5), then create its
replacement.

## Webhook signing secrets (ADR 0018; `intake_api/webhooks.py`, `deliver.py`)

A secret belongs to its endpoint and cannot be changed, so a new secret means a new endpoint. Use the tenant's API
key in `$KEY`.

1. Create a second endpoint with the same URL:
   ```sh
   curl -s -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
     -d '{"url": "https://receiver.example/hooks"}' http://127.0.0.1:8000/webhooks
   ```
   The reply holds the new endpoint's `id` and its `secret`, once. A tenant has at most 10 enabled endpoints
   (409 past that; `deliver.MAX_ENDPOINTS`).
2. Configure the receiver to accept a signature made with either secret.
3. While both are enabled, every event goes to both endpoints: two requests with the same `webhook-id`, each signed
   with its own endpoint's secret. Receivers that deduplicate on `webhook-id` (ADR 0018) process it once.
4. Wait until the old endpoint has nothing left to send. A document's delivery rows are written once per
   generation, for the endpoints enabled at its deliver stage's first run (`deliver._outbox`); rows created before
   step 1 go only to the old endpoint. Check a recent document with `GET /documents/{id}/deliveries`.
5. Disable the old endpoint: `POST /webhooks/<old endpoint id>/disable` (idempotent). Its rows not yet delivered are
   skipped and marked `dead` with `EndpointDisabled`; they are not moved to the new endpoint. Sending such a document
   to the new endpoint takes a reprocess (`docs/runbooks/dead-letters.md`), which is a new generation and, in a
   model extract mode, a new model call.
6. Remove the old secret from the receiver.

A leaked secret: disable that endpoint at once (step 5) and accept the skipped deliveries, then create the new one.
Secrets are plaintext in the database until D34 (ADR 0018), so a leaked database backup leaks them too.

## Other credentials

- Database passwords of the local services: `docs/runbooks/local-db-auth.md` ("Rotating the passwords").
- Object-store keys: `uv run intake-dev credentials --rotate` rewrites every service's key pair and the SeaweedFS
  identity file (`devsetup.generate`); then `docker compose restart s3` (the command's own hint; restart `s3` only after `objects` is healthy: restarted together on 2026-12-30, the gateway waited on a filer that was not ready and never opened its port until restarted alone), `docker compose up
  -d --force-recreate parse-driver`, and restart the API and every host worker. Not exercised in this runbook's
  writing.
- People's passwords and sign-in sessions: `docs/runbooks/sign-in-accounts.md`.
