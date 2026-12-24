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
uv run intake-worker maintenance          # sweeper, stalled jobs, cleanup (stage workers join as stages land)
cd apps/web && pnpm install && pnpm dev   # UI on http://localhost:3000
```

Postgres accepts password logins only (SCRAM; `infra/postgres/pg_hba.conf`): each service connects as its own role with the password from its credentials folder. A database volume created before passwords existed needs a one-time switch, in `docs/runbooks/local-db-auth.md`.

Until API keys exist (S5.4), the API acts for one local tenant: it refuses that setting with a non-loopback `INTAKE_HOST`, and serves it only to loopback clients that send an allowed `Host` and, if any, an allowed `Origin` (so another web page can't post to it).

Tests: `cd apps/api && uv run pytest` (needs the Compose services; builds a fresh `intake_test` database from the migrations and connects as the service roles, with each service's own object-store keys). Hooks: `uvx pre-commit install`.

Design decisions are in `docs/adr/`. Licence: FSL-1.1-ALv2, source-available (see `LICENSE`); each release becomes Apache-2.0 two years after it is published. Eval run records (`docs/runs/eval-*.json`) also contain CORD v2 labels and outputs derived from them, which stay under CC BY 4.0 (`docs/runs/README.md`).
