# Intake

Documents in, validated data out. Upload a receipt; it is parsed in a sandbox, an LLM extracts the fields,
deterministic rules check them, and anything uncertain goes to a review queue. Every accuracy number is backed
by a recorded eval run. Status: early development (see `docs/STATUS.md`).

## Run it locally

Needs Docker, [uv](https://docs.astral.sh/uv/) and pnpm.

```sh
docker compose up -d                      # Postgres 17 on 127.0.0.1:5432
cd apps/api && uv run intake-db setup     # roles, tables and RLS (migrations run as `migrator`)
uv run intake-api                         # API on http://127.0.0.1:8000 (/healthz/live, /healthz/ready)
cd apps/web && pnpm install && pnpm dev   # UI on http://localhost:3000
```

Tests: `cd apps/api && uv run pytest` (needs the Compose Postgres; builds a fresh `intake_test` database from the migrations and connects as the service roles). Hooks: `uvx pre-commit install`.

Design decisions are in `docs/adr/`. Licence: FSL-1.1-ALv2, source-available (see `LICENSE`); each release becomes Apache-2.0 two years after it is published.
