# STATUS (loaded every session; keep under 40 lines)

Updated: 2026-12-23

- Phase: S1 Vertical slice, on branch `s1-vertical-slice` (local, not pushed; one PR for the section). Done: 1.1 data model and migrations (2026-12-23). Next: 1.2 upload API and storage (SeaweedFS, ADR 0013).
- Repo: https://github.com/Isht-dev190/intake (public). main is green; changes reach it only through a PR.
- Progress: 7/46 subsections (15%), 19/179 points (11%; sizes are planning estimates).
- Build order: S0 → S1 → UI prototype → S3 (Eval 0) → S2 → S4 → S5 → S6 → S7 → S8.
- Blockers for 1.2 (maintainer decisions): (1) how the upload API picks the tenant before API keys exist (S5.4). Proposal: a fixed local dev tenant from config, API bound to 127.0.0.1, removed when keys land. (2) Object store server: SeaweedFS (Apache-2.0) against ADR 0013's criteria, with an S3 client dependency to name. Proposal: SeaweedFS plus the minimal S3 client that supports presigning.
- Maintainer to-dos: the guardrail test in a fresh session (PROJECT.md §17); Dependabot PRs #1–#3 were opened before the typecheck fix and need `@dependabot rebase` before review (#2 and #3 are major bumps); `GEMINI_API_KEY` in `.env.local` before 1.5; Tailscale on both machines before Eval 0 uses Ollama; a Google OAuth client and a test IMAP mailbox before S6; Sentry before S7; Vercel and Cloudflare before S8.

## Where things are
- Spec, decision list D1–D38, roadmap, free-tier limits, results registry: `docs/PROJECT.md` (read only the section a task needs).
- Decisions in depth: `docs/adr/` (0001–0017). Deferred review findings by section: `docs/review-followups.md`.
- Running locally: `README.md`.

## Facts for coding
- Stack: Python 3.12, FastAPI, uv; SQLAlchemy 2 Core (async) with psycopg 3, Alembic; Procrastinate; Postgres 17; SeaweedFS; Next.js 16 (pnpm), Tailwind v4, shadcn/ui, Geist, Lucide.
- Windows: psycopg async needs a SelectorEventLoop (handled in `intake_api.main` and the test fixtures).
- Database: `uv run intake-db setup` (admin bootstrap of `migrator`, then Alembic as `migrator`). Services connect as their own roles (`api`, `parse_driver`, `extract`, `validate`, `deliver`, `importer`, `maintenance`); no role bypasses RLS. Tenant is set per transaction by `intake_api.tenancy` (`tenant_session`). New tables: add RLS, grants in the migration, and the grants list in `tests/test_catalog.py`.
- Changes reach `main` only through a PR: branch, push, CI green, squash-merge. Settings changes go through `infra/github/` (runbook `docs/runbooks/github-bootstrap.md`).
- Web typecheck runs `next typegen` first; a clean checkout has no `.next/types`.
- MVP: receipts only (D35), public datasets only, $0 budget.
