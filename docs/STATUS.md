# STATUS (loaded every session; keep under 40 lines)

Updated: 2026-12-23

- Phase: S0 Foundation done (0.1–0.6, 2026-12-23). Next: S1, starting with 1.1 (data model, migrations, per-service roles with RLS; ADR 0017; follow-ups 1, 2 and 12).
- Repo: https://github.com/Isht-dev190/intake (public). CI green on main: run 51271600787 (CI) and 51271600782 (CodeQL), commit 11e93fc. Ruleset `main` (PRs only, `all-checks` and CodeQL required) is applied right after this commit (runbook step 4).
- Progress: 6/46 subsections (13%), 16/179 points (9%; sizes are planning estimates).
- Build order: S0 → S1 → UI prototype → S3 (Eval 0) → S2 → S4 → S5 → S6 → S7 → S8.
- Blockers: none.
- Maintainer to-dos: the guardrail test in a fresh session (PROJECT.md §17); Dependabot PRs #1–#3 were opened before the typecheck fix and need `@dependabot rebase` before review (#2 and #3 are major bumps); `GEMINI_API_KEY` in `.env.local` before 1.5; Tailscale on both machines before Eval 0 uses Ollama; a Google OAuth client and a test IMAP mailbox before S6; Sentry before S7; Vercel and Cloudflare before S8.

## Where things are
- Spec, decision list D1–D38, roadmap, free-tier limits, results registry: `docs/PROJECT.md` (read only the section a task needs).
- Decisions in depth: `docs/adr/` (0001–0017). Deferred review findings by section: `docs/review-followups.md`.
- Running locally: `README.md`.

## Facts for coding
- Stack: Python 3.12, FastAPI, uv; SQLAlchemy 2 Core (async) with psycopg 3, Alembic; Procrastinate; Postgres 17; SeaweedFS; Next.js 16 (pnpm), Tailwind v4, shadcn/ui, Geist, Lucide.
- Windows: psycopg async needs a SelectorEventLoop (handled in `intake_api.main` and the test fixtures).
- Local Postgres: trust auth on 127.0.0.1, superuser `intake`. 1.1 adds the per-service roles with RLS (ADR 0017).
- Changes reach `main` only through a PR: branch, push, CI green, squash-merge. Settings changes go through `infra/github/` (runbook `docs/runbooks/github-bootstrap.md`).
- Web typecheck runs `next typegen` first; a clean checkout has no `.next/types`.
- MVP: receipts only (D35), public datasets only, $0 budget.
