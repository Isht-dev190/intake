# Intake

Documents in, validated data out. Upload a receipt; it is parsed in a sandbox, an LLM extracts the fields,
deterministic rules check them, and anything uncertain goes to a review queue. Every accuracy number is backed
by a recorded eval run. Status: early development (see `docs/STATUS.md`).

## Run it locally

Needs Docker, [uv](https://docs.astral.sh/uv/) and pnpm.

```sh
(cd apps/api && uv run intake-dev credentials)   # random object-store keys and database passwords in the
                                          # gitignored infra/local/ (existing ones are kept)
docker compose up -d --build              # Postgres 17 on 127.0.0.1:5432, SeaweedFS S3 on 127.0.0.1:8333, and the
                                          # parse sandbox (the first build downloads the layout model, ~330 MB)
cd apps/api && uv run intake-db setup     # roles and their passwords, tables, RLS and the local-dev tenant
uv run intake-api                         # API on http://127.0.0.1:8000 (docs at /docs)
curl -F file=@receipt.jpg http://127.0.0.1:8000/documents   # upload one document
curl -H "Idempotency-Key: $UPLOAD_ID" -F file=@receipt.jpg http://127.0.0.1:8000/documents  # UPLOAD_ID: a UUID made once per file; a retry with the same key and file returns the first document (200), never a second. Keys are unique per tenant, shared by all its API keys
uv run intake-worker maintenance          # sweeper, stalled jobs, cleanup
uv run intake-worker validate             # also: extract (needs a provider; INTAKE_EXTRACT_MODE=rules needs none)
uv run intake-worker deliver              # signed webhooks to the tenant's endpoints (ADR 0018)
cd apps/web && pnpm install && pnpm dev   # UI on http://localhost:3000
```

Postgres accepts password logins only (SCRAM; `infra/postgres/pg_hba.conf`): each service connects as its own role with the password from its credentials folder. A database volume created before passwords existed needs a one-time switch, in `docs/runbooks/local-db-auth.md`.

Clients authenticate with an API key (`Authorization: Bearer intk_...`; ADR 0019): `uv run intake-keys create --tenant <id>` prints a new key once, `list` and `revoke` manage them. With no key sent, the API acts for one local tenant: it refuses that setting with a non-loopback `INTAKE_HOST`, and serves it only to loopback clients that send an allowed `Host` and, if any, an allowed `Origin` (so another web page can't post to it). A key that is sent and wrong is a 401, never the local tenant.

Webhook endpoints are managed at `/webhooks`; the secret is shown once, at creation. Endpoints must be `https` and resolve to public addresses; plain `http` to loopback is allowed only with `INTAKE_WEBHOOK_ALLOW_LOOPBACK=true` plus the receiver's port in `INTAKE_WEBHOOK_LOOPBACK_PORTS` (for example `9000`), for local testing.

Tests: `cd apps/api && uv run pytest` (needs the Compose services; builds a fresh `intake_test` database from the migrations and connects as the service roles, with each service's own object-store keys). Hooks: `uvx pre-commit install`.

Design decisions are in `docs/adr/`. Licence: FSL-1.1-ALv2, source-available (see `LICENSE`); each release becomes Apache-2.0 two years after it is published. Eval run records (`docs/runs/eval-*.json`) also contain CORD v2 labels and outputs derived from them, which stay under CC BY 4.0 (`docs/runs/README.md`).
