# STATUS (loaded every session; keep under 40 lines)

Updated: 2026-12-23

- Phase: S0 Foundation. Done: 0.1–0.5. 0.6 is built and committed locally, not pushed: CI with one `all-checks` gate (filter and gate in `scripts/ci/` with tests), CodeQL, Dependabot, LICENSE (FSL-1.1-ALv2), SHA-pinned hooks, GitHub settings as code (`infra/github/`, runbook `docs/runbooks/github-bootstrap.md`). Reviewer pass done; Highs and Mediums fixed except the maintainer decisions below.
- Waiting on the maintainer: licensor name in `LICENSE`; whether to rewrite the two earlier commits to drop private-looking strings before the first push; an ask rule for `infra/github/apply.sh`; approval to create the repo `intake`, apply settings and push (runbook steps 1–4). Then 0.6 is done and S1 starts with 1.1.
- Progress: 5/46 subsections (11%), 13/179 points (7%; sizes are planning estimates).
- Build order: S0 → S1 → UI prototype → S3 (Eval 0) → S2 → S4 → S5 → S6 → S7 → S8.
- Blockers: none.
- Maintainer to-dos: `GEMINI_API_KEY` in `.env.local` before 1.5; Tailscale on both machines before Eval 0 uses Ollama; a Google OAuth client and a test IMAP mailbox before S6; Sentry before S7; Vercel and Cloudflare before S8.

## Where things are
- Spec, decision list D1–D38, roadmap, free-tier limits, results registry: `docs/PROJECT.md` (read only the section a task needs).
- Decisions in depth: `docs/adr/` (0001–0017). Deferred review findings by section: `docs/review-followups.md`.
- Running locally: `README.md`.

## Facts for coding
- Stack: Python 3.12, FastAPI, uv; SQLAlchemy 2 Core (async) with psycopg 3, Alembic; Procrastinate; Postgres 17; SeaweedFS; Next.js 16 (pnpm), Tailwind v4, shadcn/ui, Geist, Lucide.
- Windows: psycopg async needs a SelectorEventLoop (handled in `intake_api.main` and the test fixtures).
- Local Postgres: trust auth on 127.0.0.1, superuser `intake`. 1.1 adds the per-service roles with RLS (ADR 0017).
- MVP: receipts only (D35), public datasets only, $0 budget.
