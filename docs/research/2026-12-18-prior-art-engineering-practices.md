# Research: Prior art - software engineering practices
Date: 2026-12-18 | Feeds: repo setup, CI, ADRs | Status: research note

## Question
Which open-source repos show the lifecycle practices this project needs (CI, releases, dependency updates, testing, migrations, security) on a stack close to ours: Next.js, FastAPI, Postgres, worker, AWS? Which tools remove the most repeated boilerplate? And how do we keep coding agents inside those rails?

## Bottom line (5-10 lines)
- **Borrow from `fastapi/full-stack-fastapi-template`, do not fork it.** Its backend, pre-commit and workflow patterns fit us. Its frontend is React + Vite + TanStack Router on bun, not Next.js [1][4]. It commits a root `.env` with `changethis` values [7], which our secrets policy forbids.
- **Toolchain:** uv + ruff + mypy strict (ty as an advisory second checker) + pytest; pnpm + Biome + Vitest + Playwright. Types for the API flow from FastAPI to `openapi.json` to Hey API, with a CI drift check, so no TS API type is written by hand [2][11][23][24].
- **Data:** SQLAlchemy 2 + Alembic, with `alembic check`, Squawk and a "shipped migrations are immutable" check, following Sentry and PostHog's expand/contract rules [11][13][21][22].
- **Process:** squash-merge, PR-title Conventional Commits lint, release-please, Dependabot with cooldown and grouping, one aggregate required check [8][14][15][17].
- **Security on a private repo:** GitHub push protection and CodeQL need paid licences on private repos [38][39][40]. Use gitleaks + Semgrep CE + zizmor now, and switch on GitHub-native scanning when the repo goes public.
- **IaC, bluntly:** write HCL and run OpenTofu (or Terraform). Do not use CDKTF: it was deprecated and archived [50]. CDK is the low-boilerplate choice but hides IAM and networking detail behind constructs; explicit HCL keeps that detail reviewable in a plan diff.
- **Agents:** CLAUDE.md is context, not enforcement [54]. Enforcement comes from hooks, deny rules and, above all, CI plus branch protection [55][56]. An AI reviewer in CI is advisory [58].

## Exemplary repos (criteria table, then one subsection each)
Scorecard means the OpenSSF Scorecard (an automated 0-10 supply-chain security rating) from the public API, 2026-11-30 unless noted [10]. "n/a" means the API returned 404, i.e. the repo is not in the weekly scan set.

| Repo | License | CI shape | Release | Deps bot | Tests | Migrations | Scorecard |
|---|---|---|---|---|---|---|---|
| full-stack-fastapi-template | MIT [1] | 16 workflows: pre-commit, backend, compose, Playwright, zizmor [3] | release-notes.md, draft release [3] | Dependabot, monthly [6] | pytest with 90% coverage gate, Playwright [3][4] | Alembic [5] | n/a |
| Langfuse | MIT outside `ee/` [9] | 42 workflows; one `all-ci-passed` gate [8] | cut-release / release workflows [8] | Dependabot [9] | Vitest + Playwright on Docker Compose services [8] | (Prisma; not examined) | n/a |
| Inspect AI | MIT [15] | ruff, mypy, pre-commit, pytest-xdist, PR gate [15] | release-please + PR-title lint + changelog lint [15] | Dependabot, cooldown [15] | pytest `-n logical` [15] | n/a (library) | n/a |
| Sentry | FSL-1.1-Apache-2.0 [12] | 40+ workflows incl. migrations, openapi-diff, CodeQL [12] | bump-version / release [12] | Dependabot [12] | large pytest + Jest suite [12] | documented staged deletes [11] | 7.6 |
| PostHog | MIT outside `ee/` [14] | 150+ workflows; required checks mirrored in-repo [14] | release workflows [14] | Renovate + Dependabot [14] | Playwright, flaky quarantine [14] | migration risk analyzer [13] | 3.9 |
| Cal.com | MIT [17] | `all-checks` reusable-workflow gate [17] | changesets [17] | none found at root (unverified) | unit, integration, many e2e jobs [17] | Prisma schema/migration match [17] | n/a |
| Infisical | MIT outside `ee/` [18] | API breaking-change diff, migration-edit check [18] | Helm/Docker releases [18] | not found (unverified) | backend + black-box tests [18] | edit check, schema validation [18] | n/a |
| Pydantic | MIT [16] | large matrix, codspeed benchmarks [16] | PyPI trusted publishing + attestations [16] | Dependabot [16] | pytest matrix [16] | n/a | 6.8 |

Dropped: **Dub** (only 4 workflows: e2e, playwright, prettier, labels) and **Grafana** (Go-centric). Grafana's `lefthook.yml` and `renovate.json5` are still worth a look [19]. **Supabase** (Apache-2.0, pnpm + turbo, Scorecard 7.1 as of 2026-11-23) was not examined in depth [10][20].

### 1. fastapi/full-stack-fastapi-template (closest stack; examined closely)
- **Borrow:**
  - `.pre-commit-config.yaml` [2]: typos, Biome, ruff check/format, mypy *and* ty, zizmor, and a `generate-frontend-sdk` hook. That hook regenerates the TS client whenever `backend/app/**.py` or `uv.lock` changes.
  - `guard-dependencies.yml` [3]: auto-closes PRs that touch `pyproject.toml`/`uv.lock` unless the author is a member or Dependabot. This is a mechanical version of our "ask before adding a dependency" rule.
  - `test-backend.yml` [3]: Postgres via Compose, migrations through `scripts/prestart.sh`, and a 90% coverage floor.
  - Actions are pinned by SHA with `# vX.Y.Z` comments, there is an `actions.lock`, and `zizmor.yml` lints the workflows [2][3].
  - Exact pins for the codegen and e2e tools (`@hey-api/openapi-ts` 0.97.3, `@playwright/test` 1.65.1) [4].
- **Do not copy:**
  - The committed root `.env` [7].
  - The React/Vite/TanStack Router frontend and bun [4]. Our frontend decision is Next.js.
  - Monthly Dependabot [6]. CLAUDE.md asks for weekly.
  - Traefik/FastAPI Cloud deployment [1]. We deploy to AWS.
  - SQLModel (`>=0.0.46`, still pre-1.0) [5]; see the ORM section.

### 2. Langfuse (best CI for a TS monorepo with a worker)
- **Borrow:**
  - `pipeline.yml` ends in one `all-ci-passed` job running `scripts/ci/merge-gate.mjs`. It is the only job that gates merges [8].
  - `openapi-export-check.yml` re-exports the spec and fails on drift. It runs on fork PRs because it needs no token [8].
  - `validate-pr-title.yml` uses `amannn/action-semantic-pull-request` v6.1.1 pinned by SHA, and adds a `security` type [8].
  - `claude-code-security-review.yml` runs `anthropics/claude-code-security-review` (SHA-pinned) with `contents: read, pull-requests: write`, and skips drafts and fork PRs [8].
  - `REVIEW.md` holds review rules: "Review new or worsened code. Do not require unrelated legacy cleanup" [9]. Also `codeql.yml`, `semgrep.yml`, `zizmor.yml`, and the `preview-*` workflows [8].
- **Do not copy:** the scale (Rust gateway, FIPS jobs, ClickHouse, Blacksmith runners). The 42-workflow count is a cost a team of one cannot maintain.

### 3. Inspect AI (our eval core; best release hygiene seen)
- **Borrow:**
  - `release.yml`: release-please v5.0.1 with manifest config. The comments explain that `GITHUB_TOKEN`-created releases trigger no other workflows, so the release workflow publishes in the same run [15].
  - `pr-title-lint.yml`: "PRs are squash-merged, so the PR title becomes the commit on main that Release Please reads" [15].
  - `changelog-lint.yml` fails any PR that hand-edits `CHANGELOG.md` [15].
  - `pr-gate.yml` is a safe `pull_request_target` pattern. It checks out the base branch only and passes no PR text through a shell [15].
  - `dependabot.yml` sets `cooldown: default-days: 7` to match uv's `exclude-newer`, and uses `allow: dependency-type: all` so transitive deps in `uv.lock` also get updates [15].
  - `CLAUDE.md` is literally `@AGENTS.md` [15]: one instruction file serves every agent.
- **Do not copy:** its custom shared actions from `meridianlabs-ai/actions@main`. They are pinned by SHA but are an external dependency we do not need.

### 4. Sentry (migration discipline at scale)
- **Borrow:**
  - Deploy-time migrations must finish within 5 s. Large backfills go to post-deploy migrations [11].
  - Columns and tables are deleted in stages: `SafeRemoveField(... MOVE_TO_PENDING)` first, `DELETE` in a later deploy [11].
  - A bot posts the SQL each migration will run as a PR comment (`migrations.yml`, `getsentry/action-migrations` v1.4.0), and `migrations-drift.yml` catches model/migration drift [11][12].
  - `fast-revert.yml` reverts a PR from a label [12].
- **Do not copy:** Django-specific helpers or GoCD deploy stages. Note the licence: FSL is not OSI open source [12].

### 5. PostHog (process ideas, not a model to copy)
- **Borrow:**
  - The safe-migrations handbook [13]: never drop or rename while running code may still reference the object, add NOT NULL in three phases, build indexes concurrently. Its CI has a "Migration Risk Analysis" job and a lint that blocks deleting migrations.
  - `.github/required-status-checks.txt` mirrors the branch ruleset, so a change to the required set shows up as a diff [14].
  - `weekly-flaky-report.yml` and `test-quarantine.yml` [14].
- **Do not copy:** 150+ workflows. Its Scorecard is 3.9 [10], which shows workflow volume is not security posture.

### 6. Cal.com and 7. Infisical (Next.js monorepo; self-hosted security product)
- **Cal.com, borrow:** `all-checks.yml` composes reusable workflows (`check-types.yml`, `lint.yml`, `unit-tests.yml`) into one gate [17]. `check-prisma-migrations.yml` fails when the schema and migrations disagree [17]. `biome.json` and `biome-staged.json` exist at the root [17].
- **Infisical, borrow:**
  - `check-api-for-breaking-changes.yml` builds the OpenAPI spec for the base and the PR, then runs `oasdiff` [18].
  - `check-migration-file-edited.yml` enforces "never edit a shipped migration" [18].
  - `validate-upgrade-impact.yml` [18].
- **Infisical, do not copy verbatim:** the migration-edit script reads `git diff ... | grep '^M\|^R\|^C' || true | cut -f2 | xargs ... > edited_files.txt` [18]. Shell parses that as `(diff|grep) || (true|cut|xargs > file)`. When grep matches, the file is never written, so the `-s` test passes and the check never fails. This is my reading of the code; I did not run it. Use `git diff --diff-filter=MRC --name-only` instead.

### 8. Pydantic (Python release supply chain)
- **Borrow:** the `release-pydantic` job [16]. It uses a `release` environment and `id-token: write`, verifies build artifacts with `gh attestation verify`, then runs `uv publish --trusted-publishing always --attestations always`. Only relevant if we publish a package; the pattern transfers to container images.
- **Do not copy:** the Rust/pyodide/GraalPy build matrix.

## Boilerplate-reduction toolkit (per concern: options, recommendation)
- **Project template.** Options: fork full-stack-fastapi-template; `create-next-app` plus hand assembly; a cookiecutter-style generator. **Rec:** run `create-next-app` for `apps/web` (it offers `--biome` [28]), lift the template's `backend/` layout, scripts and pre-commit [1][2], and write the glue ourselves. A fork drags in the bun/Vite frontend and the committed `.env`.
- **Monorepo.** Options: pnpm workspaces + Turborepo; pnpm + uv workspaces with no Turbo; polyrepo. Langfuse, Cal.com, PostHog and Supabase all use pnpm + turbo [9][14][17][20], but they have many TS packages. **Rec:** one repo, a pnpm workspace (web plus the generated client) and a uv workspace (api, worker, shared core), all in one `uv.lock` [26]. Skip Turborepo until there are 3+ TS packages. If api and worker ever need conflicting deps, uv's docs say to switch to path dependencies [26].
- **Python.**
  - uv (lock, venv, run) and ruff (lint and format) are used by the template, Inspect and Pydantic [2][15][16].
  - Type checker: the template runs mypy strict *and* ty [2][5], Inspect runs mypy [15], and PostHog has a ty problem matcher [14]. ty claims "10x - 100x faster than mypy and Pyright" (vendor claim). Its docs and README state no stability level, and the README says minor releases can add new errors [27]. **Rec:** make mypy `strict = true` the required gate. Run ty as advisory until it declares stable. Pyright was not evaluated here.
  - Tests: pytest + pytest-xdist, as Inspect does [15].
  - Integration DB: a GitHub service container or Compose (template [3]) vs testcontainers (needs Docker; Python lacks Ryuk auto-cleanup [59]). **Rec:** Compose/service container in CI, the same as local.
- **TypeScript.**
  - Linter: Biome vs ESLint + Prettier vs Oxlint. `next lint` was removed in Next.js 16 (per Next.js docs, seen via search) [28]. Biome auto-enables a Next.js rule domain (`noImgElement`, `useInlineScriptId` and others) when `next >= 14` is a dependency, and also has Playwright and TanStack Query domains [29]. Oxlint claims 50-100x ESLint speed, but its JS plugin support is alpha [30]. **Rec:** Biome (template and Cal.com use it [2][17]). Revisit if a needed a11y or React rule is missing.
  - Tests: Vitest for units, Playwright for e2e (template, Langfuse [4][8]).
- **API contract.**
  - Options: Hey API `@hey-api/openapi-ts`; openapi-typescript + openapi-fetch; Orval (not evaluated).
  - FastAPI's own docs use Hey API [23]. Hey API is pre-1.0 and asks you to pin an exact version [24].
  - openapi-fetch is a 6 kB wrapper. Its docs say openapi-typescript is in maintenance mode [25].
  - **Rec:** Hey API pinned exact (`-E`). Set `generate_unique_id_function` for clean method names [23]. Commit the generated client. Add three checks:
    1. A pre-commit regeneration hook [2].
    2. A CI drift check, `export spec && generate && git diff --exit-code`, after Langfuse [8].
    3. `oasdiff` breaking-change detection, after Infisical [18].
- **ORM and migrations.** Options: SQLModel (one class for API schema and table, pre-1.0 [5]) vs SQLAlchemy 2 + Alembic. **Rec:** SQLAlchemy 2 with Alembic. Separate Pydantic API schemas cost some boilerplate but keep API contract changes apart from schema changes, which matters for backward-compatible migrations. This is a judgement, not a measured result.
  - CI must run: `alembic check`, which fails if models have unmigrated changes (Alembic >= 1.9; current 1.20.1) [22].
  - Then `upgrade head` on an empty database, then Squawk on the offline SQL (`alembic upgrade --sql`). Squawk flags non-concurrent indexes, missing lock timeouts, drops and renames [21].
  - Last, an immutability check for shipped migrations [18].
  - Rules: expand/contract and staged deletes [11][13].
- **Env validation.** pydantic-settings (`env_prefix`, `env_nested_delimiter`, `SecretStr`, and an AWS Secrets Manager source [31]) and t3-env for Next.js (server/client split, build fails on invalid vars when imported in `next.config` [32]). **Rec:** both. Commit a `.env.example` with names only.
- **Git hooks.** Options: pre-commit (template, Inspect, Sentry [2][12][15]); lefthook (one `lefthook.yml`, parallel jobs; Grafana uses it [19][33]); husky. **Rec:** pre-commit. Start from the template's config (typos, ruff, Biome, mypy, codegen, zizmor) [2] and add gitleaks [41].
- **Commit linting.** Options: commitlint in a git hook vs PR-title lint. **Rec:** with squash-merge, only the PR title reaches `main`, so lint the title with `amannn/action-semantic-pull-request` [8][15].
- **Releases.** Options:
  - release-please: a release PR built from Conventional Commits, with manifest mode for monorepos [34].
  - changesets: contributors write intent files; monorepo/npm-package focus [35].
  - semantic-release: publishes on every release-branch build, with no release PR [36].
  - **Rec:** release-please plus Inspect's changelog-lint [15]. The release PR is a human checkpoint before each version.
- **Dependency updates.** Dependabot is built into GitHub; Renovate adds preset grouping, a Dependency Dashboard and finer scheduling [37]. **Rec:** Dependabot, weekly, grouped per ecosystem, with `cooldown: default-days: 7` [6][15] and uv `exclude-newer` as a second guard [15]. Move to Renovate (it has `minimumReleaseAge` [37]) if PR noise gets too high.
- **Secret scanning.**
  - Repo-level push protection needs GitHub Secret Protection on private repos [38]: $19 per active committer per month as of March 2025 [39]. Push protection for users is on by default but covers *public* repos only [38].
  - gitleaks (MIT) is now "feature complete" and gets security patches only; its author moved to Betterleaks [41][42]. gitleaks-action needs a licence key for organisations, not personal accounts [41].
  - TruffleHog (AGPL-3.0) verifies whether a secret is live with `--results=verified` [43].
  - **Rec:** gitleaks CLI in pre-commit and CI, plus a weekly full-history scan. Evaluate Betterleaks (claims `.gitleaks.toml` compatibility; unverified). Enable GitHub push protection on going public (PROJECT.md section 17).
- **SAST.** SAST means static application security testing. CodeQL on a private repo needs a GitHub Code Security licence [40] ($30 per active committer per month, March 2025 [39]). Semgrep CE is LGPL-2.1, single-function analysis only; cross-file dataflow is in the paid Semgrep Code [44]. **Rec:** Semgrep CE now, CodeQL when public. Add zizmor for workflow security everywhere; the template, Langfuse, Sentry, Grafana and Pydantic all ship it [2][8][12][16][19][45].
- **SBOM and provenance.** An SBOM is a software bill of materials, a list of every component in a build. syft (Apache-2.0) produces SPDX or CycloneDX for images and filesystems [47]. `actions/attest@v4` signs provenance and SBOM attestations, needs `id-token: write` and `attestations: write`, and gives SLSA v1.0 Build L2 (L3 via a reusable workflow) [46]. Private repos use GitHub's own Sigstore instance, with no public transparency log [46]. Plan requirements for private repos: unverified. **Rec:** add this once images are pushed to ECR. It costs about 10 lines of YAML.
- **Dev containers.** An open spec for a container as the full dev environment [48]; Langfuse ships `.devcontainer` [9]. **Rec:** skip for now. `docker compose` is already the dev environment, and a devcontainer is a second thing to keep working.
- **Task runner.** Options: Make, just, Task. just needs no `.PHONY`, takes recipe arguments, runs on Windows, loads `.env`, and is CC0 [49]. Task uses YAML and can skip up-to-date tasks [49]. **Rec:** a `justfile` as the single entry point (`just check`, `just test`, `just gen`), used by humans, agents and CI alike. One caveat: just's `.env` loading must not be pointed at real secrets.
- **IaC (blunt).**
  - CDKTF: dead, deprecated and archived by HashiCorp [50].
  - CDK: least boilerplate (L2/L3 constructs, compiles to CloudFormation), but it hides IAM and VPC detail and produces verbose synthesized templates to review.
  - Terraform/OpenTofu: explicit resources and a readable `plan` diff to paste into PRs. The cost is state management (remote state and locking).
  - OpenTofu is Linux Foundation-stewarded, claims drop-in Terraform compatibility, adds client-side state encryption (v1.7+), and is at 1.13.0 [51].
  - **Rec:** HCL on OpenTofu (or Terraform; the HCL skill transfers). This needs ADR 7.
- **CI to AWS.** Use OIDC (OpenID Connect: GitHub issues a short-lived signed token and AWS STS exchanges it for temporary credentials) [53]:
  - Provider `token.actions.githubusercontent.com`, audience `sts.amazonaws.com`.
  - Trust policy pinned on `sub`, e.g. `repo:ORG/REPO:environment:prod`. `repo:ORG/REPO:*` is too broad.
  - Workflow permission `id-token: write`; action `aws-actions/configure-aws-credentials`.
  - No long-lived keys anywhere.
- **Preview environments.** Langfuse runs per-PR previews with stale cleanup [8]. **Rec:** no per-PR AWS previews; they are an always-on cost this project's budget cannot justify. Run the full stack in CI with Compose + Playwright (template `test-docker-compose.yml`, `playwright.yml` [3]) and keep one staging environment. Revisit if reviewers need clickable PR builds.

## Recommended CI pipeline
Jobs run in parallel within a stage. The `needs:` arrows only enforce the cheap-first order.

| # | Job | What runs | Required? | Pattern source |
|---|---|---|---|---|
| 0 | `pr-title` | semantic PR title | yes (own check) | [8][15] |
| 0 | `changes` | path filter (`dorny/paths-filter`) to skip unaffected suites | via gate | [12][15] |
| 1 | `pre-commit` | all hooks on all files: typos, ruff, Biome, gitleaks, zizmor | via gate | [2][15] |
| 1 | `typecheck` | `mypy` strict; `tsc --noEmit`; ty advisory | via gate | [2][15] |
| 1 | `contract` | export openapi.json, regenerate client, `git diff --exit-code`; `oasdiff` vs base | via gate | [8][18] |
| 1 | `migrations` | `alembic check`; upgrade head on empty PG; Squawk; immutability of shipped files | via gate | [11][18][21][22] |
| 2 | `test-api` | pytest unit + integration against Postgres service; coverage floor | via gate | [3][15] |
| 2 | `test-web` | Vitest | via gate | [8] |
| 2 | `audit` | `pnpm audit` / Python audit tool; licence check (Langfuse `licencecheck.yml`) | via gate | [8] |
| 2 | `sast` | Semgrep CE now; CodeQL when public | via gate | [8][44] |
| 3 | `build` | `next build`; Docker images for api, worker, web | via gate | [8] |
| 3 | `e2e` | `docker compose up` + Playwright; sandbox negative fixtures | via gate | [3][8] |
| 4 | `all-checks` | aggregate gate; fails if any needed job failed or was cancelled | **the one required check** | [8][17] |
| - | `ai-review` | Claude review / security review, posts comments | advisory, never required | [8][57][58] |

- **Post-merge on `main`:** release-please, then image build + syft + attest, then deploy to staging via OIDC, a smoke test, and a manual-approval `prod` environment [15][16][46][53].
- **Scheduled:** weekly Dependabot and a weekly full-history secret scan; a flaky-test report once tests exist [14].
- **Required-check list:** mirror it in-repo, as PostHog does [14], so changes to it are reviewed.
- **Why one gate:** required checks can then stay stable while path filters skip jobs. That is my inference about why Langfuse and Cal.com use gates, not a documented claim.

## Recommended repo layout
```
apps/web/            Next.js App Router (create-next-app --biome)          [28][29]
apps/api/            FastAPI + Alembic (layout from template backend/)     [1][5]
apps/worker/         queue consumer, Inspect AI runner                      [8] (web/worker split)
packages/core/       shared Python domain (uv workspace member)             [26]
packages/api-client/ generated TS client, committed, drift-checked          [2][8]
infra/               OpenTofu modules + envs/{staging,prod}                 [51]
evals/  docs/{adr,research,incidents,runbooks}/                             (CLAUDE.md)
.github/workflows/ dependabot.yml CODEOWNERS required-status-checks.txt     [6][14][15]
justfile pyproject.toml(uv workspace) uv.lock pnpm-workspace.yaml compose.yml .pre-commit-config.yaml
AGENTS.md (CLAUDE.md -> @AGENTS.md)  REVIEW.md  .env.example                [9][15]
```

## Keeping coding agents inside the rails
- **Instructions are not enforcement.** The docs say: "Claude treats CLAUDE.md files and auto memory as context. They aren't enforced configuration". They target under 200 lines per file and note that `@imports` do not reduce context cost [54].
  - Our `CLAUDE.md` (161 lines) imports `docs/PROJECT.md` (171 lines), so each session loads about 330 lines. Consider path-scoped `.claude/rules/` [54].
- **Hooks are deterministic** [55]:
  - `PreToolUse` can deny a call (exit 2 or `permissionDecision: "deny"`), e.g. to block edits to `migrations/versions/*` that already exist on `main`.
  - `PostToolUse` on `Write|Edit` runs ruff/Biome on the touched file.
  - A `Stop` hook that exits 2 sends Claude back to work. Use it to require `just check` to pass before Claude reports done.
- **Deny rules have limits** [56]:
  - Rules are evaluated deny, then ask, then allow.
  - Bash rules match command text and "isn't a security boundary".
  - Read and Edit denies can be bypassed by `grep -r` or a script that opens files itself. Only the sandbox gives OS-level limits.
  - Bare `Read(.env)` matches at any depth. Check whether our anchored `Read(./.env)` covers future `apps/api/.env`; I did not verify how the `./` anchor behaves.
- **CI is the real enforcement layer:**
  - Protect `main` so only `all-checks` + `pr-title` green and one human approval allow a merge.
  - Add `CODEOWNERS` on `.github/`, `infra/`, `apps/api/alembic/` and lockfiles.
  - Adapt the template's `guard-dependencies.yml` so a dependency change needs an explicit label from the owner [3].
  - Agents cannot argue with a red check.
- **Reviewer agents in CI** [57][58]:
  - `anthropics/claude-code-action@v1` can run the `code-review` plugin on each PR with `--comment` [57]. It refuses bot actors unless listed, and triggering users need write access [57].
  - Bedrock via OIDC avoids a stored key [57]. Cap cost with `--max-turns` and job timeouts [57].
  - The managed Code Review product needs a Team or Enterprise plan. It reads `REVIEW.md` from the base branch, never from the PR, which resists injection. It "doesn't approve or block" a PR [58].
  - Treat every AI review as advisory input to the local `reviewer` subagent and the human, never as a required check. Its findings are model output (untrusted data under CLAUDE.md section 9).
- **Workflow security for agent-written YAML:** run zizmor [45], pin actions by SHA [2][15], keep default `permissions: contents: read`, and use `pull_request_target` only in the Inspect base-checkout form [15].

## Glossary
- **Aggregate gate:** one CI job that depends on all others and is the only required status check.
- **Expand/contract:** ship additive schema first, migrate code, remove old schema in a later deploy.
- **Cooldown / minimum release age:** wait N days after a release before proposing it, to dodge compromised or broken releases.
- **Trusted publishing:** a registry accepts uploads authenticated by a CI OIDC token instead of a stored API token.
- **SLSA Build L2:** signed provenance generated by a hosted build platform.
- **Drift check:** regenerate an artefact in CI and fail if it differs from the committed copy.

## Confidence / what I could not verify
- **Fetch method:** most repo facts come from GitHub API file listings and file reads on 2026-12-18. Workflow summaries were produced by a summarising fetch tool and could be imprecise; quoted file paths and versions were read directly.
- **Unchecked practices:** Langfuse's migration practice, Cal.com and Infisical dependency bots, and Supabase's CI were not examined.
- **Infisical bug:** the claim comes from reading the shell code; it was not executed.
- **Scorecard:** numbers are point-in-time (2026-11-30/23). 404 means not scanned, not a low score.
- **Pricing:** the $19 and $30 per-committer prices are from a March 2025 changelog and may have changed. Plan requirements for attestations and dependency review on private repos: unverified.
- **Next.js:** the `next lint` removal and `--biome` flag come from search-result snippets of nextjs.org, not a full page read.
- **Not evaluated:** Orval, pyright, Pulumi, prek.
- **Unverified claims:** Betterleaks' compatibility claims, and the date of the CDKTF deprecation (reported as 2025-12-10 by secondary sources).
- **Opinion:** the ORM, IaC and preview-environment recommendations are judgement calls for ADRs, not measured results.

## Sources (numbered: title, URL, accessed 2026-12-18)
1. full-stack-fastapi-template README, https://github.com/fastapi/full-stack-fastapi-template
2. Template `.pre-commit-config.yaml`, https://github.com/fastapi/full-stack-fastapi-template/blob/master/.pre-commit-config.yaml
3. Template workflows (guard-dependencies, test-backend, playwright, zizmor, test-docker-compose), https://github.com/fastapi/full-stack-fastapi-template/tree/master/.github/workflows
4. Template `frontend/package.json`, https://github.com/fastapi/full-stack-fastapi-template/blob/master/frontend/package.json
5. Template `backend/pyproject.toml`, https://github.com/fastapi/full-stack-fastapi-template/blob/master/backend/pyproject.toml
6. Template `.github/dependabot.yml`, https://github.com/fastapi/full-stack-fastapi-template/blob/master/.github/dependabot.yml
7. Template root `.env`, https://github.com/fastapi/full-stack-fastapi-template/blob/master/.env
8. Langfuse workflows (pipeline, openapi-export-check, claude-code-security-review, validate-pr-title, preview-*), https://github.com/langfuse/langfuse/tree/main/.github/workflows
9. Langfuse repo root, LICENSE, REVIEW.md, AGENTS.md, https://github.com/langfuse/langfuse
10. OpenSSF Scorecard API, https://api.securityscorecards.dev/projects/github.com/pydantic/pydantic (also getsentry/sentry, grafana/grafana, PostHog/posthog, supabase/supabase)
11. Sentry: Database migrations, https://develop.sentry.dev/backend/application-domains/database-migrations/
12. Sentry workflows and LICENSE.md, https://github.com/getsentry/sentry/tree/master/.github/workflows
13. PostHog handbook: Safe Django migrations, https://posthog.com/handbook/engineering/safe-django-migrations
14. PostHog `.github` (required-status-checks.txt, renovate.json5, weekly-flaky-report.yml), https://github.com/PostHog/posthog/tree/master/.github
15. Inspect AI `.github` (release, pr-title-lint, changelog-lint, build, pr-gate, dependabot) and CLAUDE.md, https://github.com/UKGovernmentBEIS/inspect_ai/tree/main/.github
16. Pydantic `ci.yml`, https://github.com/pydantic/pydantic/blob/main/.github/workflows/ci.yml
17. Cal.com workflows (all-checks, check-prisma-migrations), https://github.com/calcom/cal.com/tree/main/.github/workflows
18. Infisical workflows (check-migration-file-edited, check-api-for-breaking-changes), https://github.com/Infisical/infisical/tree/main/.github/workflows
19. Grafana repo root (lefthook.yml, renovate.json5, zizmor.yml), https://github.com/grafana/grafana
20. Supabase repo, https://github.com/supabase/supabase
21. Squawk, https://squawkhq.com/
22. Alembic autogenerate (`alembic check`), https://alembic.sqlalchemy.org/en/latest/autogenerate.html
23. FastAPI: Generating SDKs, https://fastapi.tiangolo.com/advanced/generate-clients/
24. Hey API: Get started, https://heyapi.dev/openapi-ts/get-started
25. openapi-fetch, https://openapi-ts.dev/openapi-fetch/
26. uv: Workspaces, https://docs.astral.sh/uv/concepts/projects/workspaces/
27. ty docs and README, https://docs.astral.sh/ty/ and https://github.com/astral-sh/ty
28. Next.js ESLint config and create-next-app (via search), https://nextjs.org/docs/app/api-reference/config/eslint
29. Biome: Linter domains, https://biomejs.dev/linter/domains/
30. Oxlint, https://oxc.rs/docs/guide/usage/linter.html
31. pydantic-settings, https://pydantic.dev/docs/validation/latest/concepts/pydantic_settings/
32. t3-env for Next.js, https://env.t3.gg/docs/nextjs
33. Lefthook, https://lefthook.dev/
34. release-please, https://github.com/googleapis/release-please
35. Changesets, https://github.com/changesets/changesets
36. semantic-release, https://semantic-release.gitbook.io/semantic-release
37. Renovate: bot comparison, https://docs.renovatebot.com/bot-comparison/ and https://docs.renovatebot.com/configuration-options/#minimumreleaseage
38. GitHub: About push protection, https://docs.github.com/en/code-security/secret-scanning/introduction/about-push-protection
39. GitHub changelog: Secret Protection and Code Security (2025-03-04), https://github.blog/changelog/2025-03-04-introducing-github-secret-protection-and-github-code-security/
40. GitHub: About code scanning, https://docs.github.com/en/code-security/code-scanning/introduction-to-code-scanning/about-code-scanning
41. gitleaks and gitleaks-action, https://github.com/gitleaks/gitleaks and https://github.com/gitleaks/gitleaks-action
42. Help Net Security: Betterleaks (2026-03-19), https://www.helpnetsecurity.com/2026/03/19/betterleaks-open-source-secrets-scanner/
43. TruffleHog, https://github.com/trufflesecurity/trufflehog
44. Semgrep CE vs Semgrep Code, https://docs.semgrep.dev/semgrep-ce-languages
45. zizmor, https://docs.zizmor.sh/
46. GitHub artifact attestations (how-to, concepts), https://docs.github.com/en/actions/how-tos/secure-your-work/use-artifact-attestations/use-artifact-attestations and https://docs.github.com/en/actions/concepts/security/artifact-attestations
47. Syft, https://github.com/anchore/syft
48. Development Containers, https://containers.dev/
49. just manual and Task, https://just.systems/man/en/ and https://taskfile.dev/
50. HashiCorp terraform-cdk (deprecated), https://github.com/hashicorp/terraform-cdk
51. OpenTofu, https://opentofu.org/
52. (removed in review; no longer cited)
53. GitHub: OIDC in AWS, https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws
54. Claude Code: memory (CLAUDE.md), https://code.claude.com/docs/en/memory
55. Claude Code: hooks, https://code.claude.com/docs/en/hooks
56. Claude Code: permissions, https://code.claude.com/docs/en/permissions
57. Claude Code GitHub Actions, https://code.claude.com/docs/en/github-actions
58. Claude Code: Code Review, https://code.claude.com/docs/en/code-review
59. Testcontainers for Python guide, https://testcontainers.com/guides/getting-started-with-testcontainers-for-python/
