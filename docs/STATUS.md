# STATUS (loaded every session; keep under 40 lines)

Updated: 2026-12-24

- Phase: S1 Vertical slice, branch `s1-vertical-slice` (one draft PR). Done: 1.1–1.4 and 1.6 (2026-12-23/24). 1.5 extract is built and tested with a scripted provider and a rules baseline; not done until a first real model call (Ollama over Tailscale or the Gemini key). 1.7 result page is built; it needs a browser check and a real extraction. S3 groundwork built ahead (2026-12-24): eval package `evals/` (metric `metric-v1`, ADR 0014 winner rule, run records, offline re-score), CORD v2 loader and fetch script (not fetched: needs the maintainer's download approval), rules baseline (`extract_mode=rules`), importer into `public-samples`. No eval number exists yet.
- Repo: https://github.com/Isht-dev190/intake (public). main is green; changes reach it only through a PR.
- Built ahead (2026-12-24, no model call needed): 4.5 review queue, API (fetch-next, audited edits, approve/reject guarded by generation; migration 0006) and `/review` screen (needs a browser check); S2 crash and idempotency tests (2.4's fault drill still open, follow-up 84); 6.1 outbox, Standard Webhooks signing, SSRF-checked sender, delivery log, deliver stage (0007; ADR 0018 proposed); 5.4 API keys with the tenant inside, `intake-keys` CLI (0008; ADR 0019 proposed); 5.3 RLS matrix over every table × role × privilege, and 0009 keeping `api` out of `public-samples`.
- Progress: 12/46 subsections (26%), 45/179 points (25%; sizes are planning estimates).
- Build order: S0 → S1 → UI prototype → S3 (Eval 0) → S2 → S4 → S5 → S6 → S7 → S8.
- 1.2 decisions taken overnight on the maintainer's go-ahead (both were the recorded proposals; review them in the PR): a fixed `local-dev` tenant from config, allowed only on a loopback host, until API keys (S5.4); SeaweedFS 4.59 with aiobotocore as the S3 client (ADR 0013 outcome section).
- Maintainer decisions of 2026-12-24 are built (ADRs 0010, 0013, 0015 amended; CLAUDE.md §8 reworded). Waiting on the maintainer: the Docker VMM switch (runbook `docker-vmm.md`, follow-up 29); the CORD v2 download (dev+test, about 476 MB); ADRs 0018 (webhooks) and 0019 (API keys), both proposed and live on this branch (accept before merge); upload dedupe or an `Idempotency-Key` header (follow-up 83). Metric-v1, the importer's uploads access and the interim eval reader were accepted on 2026-12-24.
- Maintainer to-dos: the guardrail test in a fresh session (PROJECT.md §17); Dependabot PRs #1–#3 were opened before the typecheck fix and need `@dependabot rebase` before review (#2 and #3 are major bumps); `GEMINI_API_KEY` in `.env.local` before 1.5; Tailscale on both machines before Eval 0 uses Ollama; a Google OAuth client and a test IMAP mailbox before S6; Sentry before S7; Vercel and Cloudflare before S8.

## Where things are
- Spec, decision list D1–D38, roadmap, free-tier limits, results registry: `docs/PROJECT.md` (read only the section a task needs).
- Decisions in depth: `docs/adr/` (0001–0017). Deferred review findings by section: `docs/review-followups.md`.
- Running locally: `README.md` (run `uv run intake-dev credentials` once before `docker compose up`).

## Facts for coding
- Stack: Python 3.12, FastAPI, uv; SQLAlchemy 2 Core (async) with psycopg 3, Alembic; Procrastinate; Postgres 17; SeaweedFS 4.59 via aiobotocore; Next.js 16 (pnpm), Tailwind v4, shadcn/ui, Geist, Lucide.
- Extract: `intake_api.extract.ExtractStage`; providers in `intake_api.providers` with their own `ProviderSettings` (loaded only by the extract worker); model calls recorded in `extraction_runs`; receipt schema in `intake_schemas.receipt` (regenerate the JSON with `uv run python -m intake_schemas` from apps/api).
- Queue: `intake_api.queue` is the only module importing Procrastinate; `enqueue(session, stage, doc, generation)` runs in the caller's transaction. Stages: `intake_api.stages.StageRunner(stage, work, sessions)`, transition table in `stages.TRANSITIONS`; workers `uv run intake-worker <stage|maintenance>`.
- Object store: `intake_api.blobstore` (`BlobStore`; keys `{tenant}/{sha256}`; buckets `uploads`, `artefacts`). Each service loads its own keys with `load_settings("<service>")`; tests use `service_settings`/`store_for`.
- Windows: psycopg async needs a SelectorEventLoop (handled in `intake_api.main` and the test fixtures).
- Database: `uv run intake-db setup` (admin bootstrap of `migrator`, then Alembic as `migrator`). Services connect as their own roles (`api`, `parse_driver`, `extract`, `validate`, `deliver`, `importer`, `maintenance`); no role bypasses RLS. Tenant is set per transaction by `intake_api.tenancy` (`tenant_session`). New tables: add RLS, grants in the migration, and the grants list in `tests/test_catalog.py`.
- Changes reach `main` only through a PR: branch, push, CI green, squash-merge. Settings changes go through `infra/github/` (runbook `docs/runbooks/github-bootstrap.md`).
- Web typecheck runs `next typegen` first; a clean checkout has no `.next/types`.
- MVP: receipts only (D35), public datasets only, $0 budget.
