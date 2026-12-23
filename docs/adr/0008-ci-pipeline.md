# 0008 CI pipeline: path-filtered jobs, one gate, supply-chain checks

Status: accepted (2026-12-21). Amended the same day after review: the path filter fails closed, a Postgres service
container, CodeQL advanced setup, Dependabot additions, and pre-commit hooks (D32).

Implemented in 0.6 (2026-12-23). Two details differ from the text below: on a PR, `changes` diffs the merge commit
against its first parent (checked out with `fetch-depth: 2`) instead of fetching the base SHA, which stays exact when the
base has moved; and CodeQL blocks merges through a `code_scanning` rule in the ruleset, because a separate workflow cannot
be a `needs` of the gate. The filter and gate logic live in `scripts/ci/` with tests (renames, quoted paths, large
diffs, failed diffs). Not built yet: the OpenAPI and schema drift checks (they arrive with the generated client in
S1); the `docker`/`docker-compose` Dependabot entries (with digest-pinned images). The ruleset does not require PR
branches to be up to date with `main`: the full run on `main` after each merge is the backstop, and rebasing every
PR is friction for a single maintainer.

## Context
- **Runners:** the repo is public, so GitHub Actions standard runners have no minute cap. Larger runners are billed
  even on public repos (`docs/research/2026-12-19-free-tier-limits-and-ci.md`).
- **Required checks:** CLAUDE.md §7 requires CI on every PR (lint, typecheck, unit and integration tests, dependency
  audit, secret scan, build), with one required "all checks" gate. Merges happen only when it is green.
- **The workflows are an attack surface too:**
  - GitHub recommends pinning actions to a full commit SHA, granting least-privilege `permissions:`, avoiding
    `pull_request_target`, and passing untrusted values through `env:`.
  - zizmor audits workflows for these issues. When it uploads SARIF it exits 0 even with findings, so a blocking job
    uses `--format=github`.
  - Dependabot's `cooldown` delays brand-new releases.
- The repo layout maps folders to jobs (ADR 0007).

## Options
1. **Do nothing:** no CI; rely on local checks. This breaks CLAUDE.md §7.
2. Minimal: one job runs everything on every change.
3. Split + gate: a `changes` job detects which folders changed; backend and frontend jobs run only when their folders
   changed; one `all-checks` gate is the only required check.
4. **Option 3 plus supply-chain checks:** zizmor, Dependabot with cooldown and grouped updates, CodeQL, dependency
   review on PRs, and a gitleaks secret scan.
5. Option 4 plus an eval regression gate now.
6. Option 5 plus release automation (release-please).

## Decision
Option 4.

**Job graph:**
- The `changes` job detects changed paths with a plain `git diff` script, so no third-party action is needed. It
  fetches the PR's base commit explicitly (a shallow checkout may not contain it) and **fails closed**: if the script
  errors or can't find the base, every job runs. Changes under `apps/api/**` or `packages/schemas/**` also trigger the
  OpenAPI and schema drift checks (ADR 0007).
- `backend`, `frontend` and `zizmor` jobs run only when their paths changed. The zizmor job is blocking, using
  `--format=github`.
- `gitleaks` runs on every PR.
- `all-checks` runs with `if: always()` and needs every job, including `changes`. It fails when `changes` did not
  succeed, or when any other needed job ended `failure` or `cancelled`. Skipped jobs count as passing.
- Pushes to `main` run every job, so a wrong path filter cannot hide a failure for long. The gate job prints which
  jobs ran.

**Hygiene:**
- top-level `permissions: {}`, with each job granted only what it needs;
- every action pinned by commit SHA;
- no `pull_request_target`;
- concurrency set to cancel superseded runs;
- secrets are never used in PR jobs.

**Database in CI (D33):** from 1.1, the backend job runs a Postgres service container at the same major version as
Compose, so the RLS and role tests (ADR 0017) run on every PR that touches the backend.

**Git hooks (D32):** the pre-commit framework, installed through uv, runs gitleaks, the staged-path check (no
`docs/private/` or `.env*` files) and the linters before each commit. Hooks can be skipped locally, so a CI job runs
the same configuration (`pre-commit run --all-files`), and the gate needs it. Hook `rev:` values are pinned by commit
SHA (`pre-commit autoupdate --freeze`), like the actions.

**Dependabot:**
- ecosystems: uv, npm and github-actions, plus `docker` and `docker-compose` once Dockerfiles and image tags land;
- `cooldown` of 7 days by default and 30 days for semver-major updates (the semver keys are unsupported for
  github-actions);
- minor and patch updates grouped into one PR per ecosystem, except Procrastinate: it is pinned exactly and updated
  alone, because its releases can ship schema migrations (ADR 0011).

**Also on:**
- CodeQL in advanced setup, as a committed workflow. Default setup is configured by hand in the repository settings,
  against the settings-as-code rule (CLAUDE.md §6).
- Dependency review on PRs.
- The branch ruleset that makes `all-checks` required is exported as JSON to `infra/github/`, with a bootstrap step in
  `docs/runbooks/` (0.6).

**Scheduled for later:**
- Integration tests against the `full` Compose profile (ADR 0006), once its images exist.
- The eval regression gate (option 5) in 3.4.
- Release automation only if releases start to matter after S8.

## Consequences
- **Easier:** fast feedback for single-area changes; adding a job never needs a branch-protection edit; risky
  workflow changes and leaked keys are caught before merge.
- **Harder:**
  - The path logic must be right.
  - Dependabot opens several PRs a week (not measured); grouping keeps most to one PR per ecosystem.
- **Regret risk in 12 months:** a skipped job counted as "passing" hides a broken area. Mitigation: full runs on
  `main`, and the gate's job list.

## Cost
- $0 at 1x, 10x and 100x on public standard runners.
- If the repo were private, the estimate is about $13 a month (ADR 0002).
- Tripwire: any larger or macOS runner.

## Revisit when
- Median CI time for a PR exceeds 10 minutes (measured from CI logs; 10 minutes is a planning threshold).
- Dependabot PRs wait more than 7 days on average before being merged or closed (measured; a planning threshold).
- A required check is skipped on a PR that changed its folder.
- The repo goes private.
