# Research: Free-tier limits and a $0 CI/CD design for Intake
Date: 2026-12-19 | Feeds: CI ADR, hosting ADR, repo-visibility decision | Status: research note
Builds on `2026-12-18-zero-cost-options.md` (re-checked today; corrections in section 0).

## Bottom line
- **Make the repo public before CI work starts** (after the going-public checklist). Public repos get unlimited standard
  Actions minutes, CodeQL, secret scanning and push protection, branch protection, free GHCR and Pages [1][4][5][6].
  A private repo on GitHub Free gets $12 of compute a month [1], and the pipeline below is estimated to need about
  that much. Branch protection on a private repo appears to need GitHub Pro [6] (moderate confidence).
- **Vercel Hobby is fine for a static showcase, with one legal grey zone:** Hobby is "personal or non-commercial use"
  only [8]. A non-commercial showcase where nobody makes money is described as fine in a community answer [9]. Using
  it to sell services is less clear. Because the site is a static export, it can move to Cloudflare (GitHub Pages is ruled out: its
  terms ban running an online business [4]). That is the exit plan; how long a move takes is proven in the 0.7 dry run.
- **Hard stops, not bills:** with no payment method, GitHub blocks Actions at the quota [1], Vercel pauses a Hobby team
  for about 30 days [10], Sentry drops events over quota [13], Neon suspends compute [17], Netlify has a hard credit
  cap [21]. The risk is a feature switching off for weeks, not a surprise invoice. Never add a card "just to verify".
- **Recommended pipeline:** Option C below (path-filtered jobs, one `all-checks` gate, zizmor, Dependabot with cooldown).
  Add the labelled/nightly eval job when the harness exists, and release-please at the first tagged release. Deploy
  through the Vercel Git integration, not Actions, so deploys cost zero Actions minutes.

## 0. Corrections and additions to the 2026-12-18 note
| Item | Yesterday | Today |
|---|---|---|
| Actions, private repo | "$12 of compute", about 2,000 Linux minutes | Confirmed $12 [1]. Add: **each job is rounded up to a whole minute** [2], so many short jobs cost more than the arithmetic suggests. A 1-core Linux SKU exists at $0.002/min [2]. |
| Artifacts | 500 MB | 500 MB **shared with GitHub Packages** on private repos [1][7] |
| Sentry overage | not stated | "Events and attachments that exceed your quota will not be accepted" [13]. Payment-method requirement still unverified. |
| Gemini free models | "several Flash and Flash-Lite" | Today's free list includes `gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`, `gemini-2.5-flash-lite`; Pro-class models are not free [15]. Flash text-model RPM/RPD are still not published [16]. New: **human reviewers may read free-tier input/output** [14]. |
| GitHub Pages | 1 GB, 100 GB/month | Also a soft limit of 10 builds/hour, 10-minute deploy timeout, and a ban on running an "online business" [4] |
| Cloudflare Workers, 100k requests/day | from the billing page | Today's page no longer states the number and links to Platform Limits [20]. Static-asset requests are still "free and unlimited". Daily number not re-verified. |

## Part 1: Free-tier limits (all accessed 2026-12-19)
| Service | Free limit | Gotcha | When exceeded | Source |
|---|---|---|---|---|
| GitHub Actions: public repo | Standard GitHub-hosted runners free, no minute cap [1]. 20 concurrent jobs, max 5 macOS [3]. 6 h per job, 256 matrix jobs [3]. | **Larger runners are billed even in public repos** [1] | n/a for standard runners | [1][3] |
| GitHub Actions: private repo | $12/month compute [1]. Per minute: Linux 2-core $0.006, 1-core $0.002, Windows $0.010, macOS $0.062 [2] (about 1.7x and 10x Linux; my arithmetic) | Per-job round-up [2] | **Blocked** without a payment method. Billed with one. Alerts at 90% and 100% [1]. | [1][2] |
| Actions cache | 10 GB per repo [1] | Unused entries removed after 7 days; oldest evicted past 10 GB [12]. PRs can read the base branch's cache, not sibling branches' caches [12]. | Evicted. Billed only if you raise the limit above 10 GB [1]. | [1][12] |
| Artifacts and logs | 500 MB storage (Free, private) [1]. Retention 90 days by default. Adjustable 1–90 days (public) or 1–400 days (private) [11]. | Shares quota with Packages | Blocked without payment method [7] | [1][11] |
| GitHub Pages | Public repos only on Free [5]. 1 GB site, 100 GB/month soft bandwidth, 10 builds/hour soft [4]. | "Not ... allowed to be used as a free web-hosting service to run your online business" [4] | Soft limits: GitHub may contact you (behaviour not detailed) | [4][5] |
| GHCR / Packages | "Free for public packages"; Container registry storage and bandwidth "currently free" [7]. Private on Free: 500 MB storage, 1 GB transfer/month [7]. | "Currently" free, with one month's notice promised before change [7] | Private: **blocked** without payment method [7] | [7] |
| Dependabot | Dependabot alerts listed on Free [5]. Jobs on standard runners **do not count** toward Actions minutes [19]. | The CI runs that its PRs trigger do count (inference). A 3-day cooldown applies by default even if not configured [18]. | n/a | [5][18][19] |
| Code scanning (CodeQL), secret scanning, push protection | **Free on public repos**, some on by default [6]. Private repos need Code Security / Secret Protection, which can only be bought on Team or Enterprise [6]. | Personal "push protection for users" is on by default but covers **public** repos only [22]. Dependency review is "available for all public repositories" [23]. | Private Free: not available | [6][22][23] |
| Branch protection / required checks | Public repos on Free. Private repos need Pro, Team or Enterprise [6b] | Single-source-plus-search verification; see Confidence | Not available on private Free | [6b] |
| Vercel Hobby: terms | "Only use ... for your personal or non-commercial use" [8]. A community answer quotes the fair-use definition: commercial = deployment "used for the purpose of financial gain of anyone involved" [9]. | Using the site to win paid work is a grey zone; the official fair-use page's examples did not render for me [10] | Account action under the terms (not specified) | [8][9][10] |
| Vercel Hobby: usage | 100 GB Fast Data Transfer, 1M CDN requests, 1M function invocations, 4 CPU-hrs, 5,000 image transformations per month [10b]. 100 deployments/day, 1 concurrent build, 45-min build, 200 projects [10b][24]. Runtime logs kept 1 hour [24]. | Image optimisation does not work with static export unless you use a custom loader [25] | **Team paused**, usually for 30 days, and does not resume on its own [10][10b] | [10][10b][24] |
| Vercel Hobby: Git and collaboration | Previews for every push and PR; production on the production branch [26] | **Private repo: only commits by the Hobby owner deploy. Private repos in a GitHub org cannot deploy at all** [26]. No team features; password protection not available [10b][27]. | Deployment blocked, with a comment on the PR | [26][27] |
| Cloudflare Pages Free | 500 builds/month, 1 concurrent, 20-min timeout, 20,000 files, 25 MiB/file [28] | Previews older than 30 days deleted, unless among the 100 most recent [28] | Builds stop (behaviour not stated) | [28] |
| Cloudflare Workers static assets | "Requests to static assets are free and unlimited" [20] | Requests that run Worker code first get 429 when over the free limit [20] | 429 | [20] |
| Netlify Free | 300 credits/month, hard limit. Production deploy = 15 credits; 1 GB bandwidth = 20 credits; 10k requests = 2 credits. Deploy previews not metered. [21] | **At most 20 production deploys a month** even with zero traffic (arithmetic) | Hard cap (pausing behaviour not stated) | [21] |
| Sentry Developer | 1 user; 5,000 errors, 5M spans, 50 replays, 5 GB logs, 1 GB attachments, 1 uptime and 1 cron monitor; 30-day lookback; no profiling [13b] | Overage rates are listed, but the plan has no spend controls [13b] | **Dropped** ("will not be accepted") [13] | [13][13b] |
| Grafana Cloud Free | 10k active series, 50 GB each of logs, traces and profiles, 14-day retention, 3 users; "No credit card required", "No charges ever" [29] | Overage behaviour on Free not published [29] | Not published | [29] |
| Gemini API free tier | Free Flash/Flash-Lite models (see section 0) [15]. Flash text-model RPM/TPM/RPD: **not published** ("not guaranteed"; see the AI Studio dashboard). RPD resets at midnight Pacific; limits are per project, not per key. [16] | Content used "to improve" products; human review; "Do not submit sensitive, confidential, or personal information". **Only paid services may be offered to users in the EEA, Switzerland or UK.** [14] | Rate-limit error (429) [16] | [14][15][16] |
| Neon Free | 1 GB per project, 100 CU-hours per project per month, 10 branches; scale-to-zero after 5 min; **no inactivity pause**; no card [17] | Storage over the cap blocks writes [17] | **Compute suspended** until the next period; data kept [17] | [17] |
| Supabase Free | 500 MB DB, 5 GB egress, 1 GB files, 2 active projects [30] | **Paused after 1 week of inactivity** [30] | Not stated for Free [30] | [30] |
| Docker Hub | Unauthenticated: 100 pulls per 6 h per IPv4 address or IPv6 /64. Authenticated Personal: 200 per 6 h. [31] | Hosted runners may share IPs (not documented) | Pull refused with an error [31] | [31] |
| Codecov | Free Developer plan; unlimited uploads for public repos; private repos up to 250 uploads/month [32] | Third-party app plus token (token rules not verified) | Not stated | [32] |
| n8n | Self-hosted under the **Sustainable Use License**: internal business, non-commercial or personal use. Redistribution only "free of charge for non-commercial purposes". `.ee.` files need an enterprise licence. [33] Cloud: **trial only** (1,000 executions); paid from €20/month billed annually [34]. | Not OSI open source. Intake uses n8n only as an external API client and does not host or redistribute it (D23); licence FAQ read 2026-12-20 [49]. | n/a | [33][34][49] |
| Tailscale Personal | "Free tier plan for non-commercial use"; "only suitable for non-commercial use"; "for individuals who want to use Tailscale at home". Up to 6 users, unlimited user devices, 3 ACL groups, 50 tagged resources [45][46] | Tailnets on public-domain accounts (Gmail, personal GitHub) count as personal; custom domains as business [45]. "Non-commercial" is not defined. | Tailscale says it does not currently enforce the ACL-group and tag limits [45] | [45][46] |
| Ollama (local server) | Binds 127.0.0.1:11434 by default; `OLLAMA_HOST` changes the bind address. The local FAQ documents no authentication for the local server [47] | A search result reports many exposed, unauthenticated Ollama servers (not read in full) [48] | n/a | [47][48] |

## Part 2: CI/CD explained, then designed for $0

### ELI5
- **CI:** on every push a robot builds and tests the code, so `main` always works. **CD:** once checks pass, the robot
  ships it (here Vercel publishes the site).
- **Workflow:** a YAML recipe in `.github/workflows/`. **Job:** a section that runs on its own fresh machine, in parallel
  unless it `needs` another. **Step:** one command inside a job. **Runner:** the rented VM (`ubuntu-latest`).
  **Action:** a reusable published step (`actions/checkout`), which is third-party code you are trusting.
- **Trigger (`on:`):** what starts a workflow: `pull_request`, `push` to `main`, `schedule` (cron), `workflow_dispatch`
  (a manual button), or a PR label.
- **Cache:** saved downloads (Python wheels, the pnpm store) restored next run so installs take seconds. It is lossy:
  it may vanish at any time. **Artifact:** a file a job deliberately saves (test report, built site) to download or pass on.
- **Branch protection + required checks:** a rule on `main`: "nobody merges unless check X is green". This turns CI
  from advice into a gate.
- **Preview deployment:** a throwaway copy of the site built from your PR, at its own URL, so you can click around before
  merging.

### Two common traps
1. **Path filters on the workflow (`on: pull_request: paths:`) break required checks.** If the workflow is skipped, its
   checks stay "Pending" and block the merge. A job skipped by an `if:` reports "Success" [36]. So filter inside the
   workflow, at job level, and gate on one job.
2. **Bot PRs made with `GITHUB_TOKEN` do not trigger CI.** Events created by `GITHUB_TOKEN` "will not create a new
   workflow run", except `workflow_dispatch` and `repository_dispatch` [37]. A release-please PR opened that way never
   gets its required check and cannot merge. Fix: a free GitHub App token or a fine-grained personal access token [37].

### Pipeline options (monorepo: `api/` Python + `web/` Next.js + `evals/`)
Minute figures are **estimates** (cached installs, small codebase, per-job round-up [2]), not measurements.

| | What it adds | Billed min/run (est.) | Teaches |
|---|---|---|---|
| **A. Minimal** | One job: `uv sync`, ruff, pytest, `pnpm install`, lint, typecheck, build | ~4–6 | Triggers, steps, caching |
| **B. Split + gate** | `changes` job (path detection), `backend` and `frontend` jobs that run only when their paths changed, an `all-checks` gate job, concurrency cancel, minimal `permissions:`, SHA-pinned actions | ~3 (one side changed) to ~7 (both) | Job graph, conditional jobs, gate pattern |
| **C. B + supply chain** *(recommended now)* | zizmor on workflow changes, Dependabot (uv, npm, github-actions) with cooldown and groups, CodeQL default setup (public only), dependency-review on PRs | +1–2 when workflows or lockfiles change | Workflow security, dependency hygiene |
| **D. C + eval regression** | `evals` job runs only on PRs labelled `run-evals` and nightly on `main`. It **re-scores committed recorded outputs** (deterministic, no model calls) and fails if scores drop beyond a threshold. Optional nightly live Gemini smoke on a few documents, behind a secret and a request cap. | Not estimated (depends on the harness) | Expensive-job gating, schedules, secrets |
| **E. D + release** | release-please (Conventional Commits, then a release PR with CHANGELOG, tag and GitHub Release) [38], with a GitHub App token so the release PR runs CI | +1 per merge to `main` | Versioning, release automation |

Building blocks, with sources:
- **Concurrency:** `group: ${{ github.workflow }}-${{ github.head_ref || github.run_id }}` with `cancel-in-progress:
  true`. At most one running and one pending run per group [39]. This cancels the run for push 1 when you push again.
- **uv:** `astral-sh/setup-uv` with `enable-cache: true`, `uv sync --locked`, and `uv cache prune --ci` to keep the cache
  small [40]. **pnpm:** pnpm's docs now show a `pnpm/setup` action with `cache: true`. pnpm switches to frozen-lockfile
  automatically in CI [41]. (`actions/setup-node` with `cache: pnpm` is the older common pattern; pick one in the ADR.)
- **Gate job:** `all-checks` has `needs: [changes, backend, frontend, ...]` and `if: always()`. It fails if any needed job
  `failure`d or was `cancelled`; skipped jobs count as fine. Make **only this job** the required check, so adding jobs
  never means editing branch protection.
- **Pin by SHA:** GitHub recommends pinning actions "to a commit SHA" and checking that the SHA is from the real repo, not
  a fork [42]. Write `uses: actions/checkout@<40-char-sha> # v6`. Dependabot's `github-actions` ecosystem keeps them current [18].
- **Permissions:** top level `permissions: {}` (or `contents: read` [42]), then grant per job only what it needs
  (`security-events: write` only for SARIF upload). Avoid `pull_request_target` [42]. Pass untrusted values such as PR
  titles through `env:`, never inline `${{ }}` in `run:` [42].
- **zizmor:** a static analyser for workflows with 43 audits, including `unpinned-uses`, `excessive-permissions`,
  `template-injection`, `dangerous-triggers`, `cache-poisoning`, `artipacked` and `dependabot-cooldown` [43]. Use
  `zizmorcore/zizmor-action`. SARIF upload works on public repos. **With SARIF, zizmor exits 0 even with findings**, so
  use `--format=github` in a blocking job, or code-scanning merge protection [44]. Online audits need `GH_TOKEN` [44].
- **Dependabot:** `cooldown: {default-days: 7, semver-major-days: 30}` delays brand-new releases, a defence against
  compromised packages. The semver keys are not supported for `github-actions` [18]. Use `groups:` to batch minor and
  patch updates into one PR [18].
- **Docker in CI:** integration tests that pull `postgres` should `docker login` with a read-only Docker Hub token
  (200 instead of 100 pulls per 6 h [31]) or pull a mirrored image from GHCR.
- **Coverage:** start with `pytest --cov` and `vitest --coverage` written to `$GITHUB_STEP_SUMMARY`. That needs no new
  third-party service. Add Codecov only if a badge or PR diff-coverage is wanted [32].

Option C job graph: `changes` → (`backend` | `frontend` | `zizmor`, each `if:` its paths changed) → `all-checks`
(`if: always()`; exits 1 when any needed result is `failure` or `cancelled`). Whether `changes` uses a paths-filter
action or a plain `git diff` script is an ADR choice; a script avoids one more third-party dependency.

### Public versus private: recommendation
**Public**, flipped once, before the first workflow lands:
- Minutes: Option C is estimated at ~360 runs/month × ~6 billed min ≈ 2,200 min ≈ $13 at the 2-core rate. That is over
  the $12 private allowance and would be **blocked mid-month** [1]. Public: $0, no cap [1].
- Security features become free: CodeQL, secret scanning, push protection, dependency review, zizmor SARIF [6][22][23][44].
- Branch protection and required checks are available on Free [6b], which makes CI a real gate.
- Vercel: no commit-author restriction, so Dependabot and release-please PRs also get previews [26].
- Reviewers need to read the code.

Risks and mitigations:
- Everything committed becomes public **with full history**. The repo has no commits yet, so it can start clean.
  `docs/private/` is gitignored. Before flipping, run the section 17 checklist in `docs/PROJECT.md`, plus a full-history
  secret scan (gitleaks or trufflehog).
- **Review the already-staged `CLAUDE.md` and `docs/PROJECT.md`.** Both contained first-person working notes, which
  the project's own rules say must not reach public files. Resolved by ADR 0002: personal notes moved under the
  gitignored `docs/private/` before the first commit.
- Forked PRs: never use `pull_request_target`. Secrets are not used in PR jobs; the live Gemini smoke runs only on
  `schedule` on `main`.
- Keep the repo under the personal account, not an org, so the Hobby rules stay simple [26].

### Deploy pipeline (Vercel Git integration)
- Import the repo in Vercel and set **Root Directory = `web/`**. Every push to a PR branch gets a preview URL posted as a
  PR comment. A merge to `main` creates the production deployment. Pushes during a build are queued and superseded [26b].
- **Relation to Actions:** Vercel builds in parallel with Actions and does not wait for them. The gate is branch
  protection: `main` only receives commits that passed `all-checks`, so production only builds green code. Vercel also
  posts a commit status per deployment [26b], which can be made a second required check. Vercel sends
  `repository_dispatch` events such as `vercel.deployment.success` that can trigger a post-deploy Playwright smoke
  test against the preview URL [26b]. Leave that for later.
- **Skip pointless builds:** set an Ignored Build Step so backend-only commits do not use the 100/day deployment budget
  or the single build slot. Docs warn that `git diff HEAD^ HEAD` compares only the first parent [26].
- **Static export from committed JSON:** `next.config` sets `output: 'export'`, and the build writes `out/` [25].
  Recorded runs live in `web/data/runs/*.json`, produced by the local backend and committed. Server Components read them
  at build time. `/runs/[id]` uses `generateStaticParams()`, required for dynamic routes in export mode [25]. Not
  available: Server Actions, rewrites/redirects/headers, ISR, cookies, and default image optimisation [25]. Use
  `images.unoptimized` or a custom loader, which also keeps you clear of the 5,000-transformation cap [10b]. Result: zero
  functions, so function and CPU quotas are unused, and the same `out/` deploys unchanged to Cloudflare if Vercel's commercial
  clause ever matters (not GitHub Pages; see [4]).
- Keep previews public: check that Deployment Protection is not set to "All Deployments". Standard Protection protects
  every domain except production [27].

### Limits budget (solo developer, ~3 PRs/day, ~3 pushes each; **all estimates**)
| Resource | Free limit | Estimated monthly use | Tripwire |
|---|---|---|---|
| Actions minutes (public) | unlimited standard [1] | ~2,200 billed-equivalent min | Any job on a larger runner, or any macOS job |
| Actions minutes (if private) | $12 [1] | ~$13 | 90% email from GitHub [1]; drop to Option A |
| Actions cache | 10 GB [1] | <1 GB (uv + pnpm, estimate) | Cache page over 5 GB |
| Artifacts | 500 MB private [1]; retention up to 90 d public [11] | Small if `retention-days: 7` | Any artifact over 50 MB (eval traces belong in git LFS or a release, not artifacts) |
| Vercel deployments | 100/day, 1 concurrent [24] | ~10–15/day | Builds queuing; more than 50 in a day |
| Vercel transfer | 100 GB/month [10b] | <5 GB (showcase traffic, estimate) | Usage page over 50 GB means a bot or a viral post; consider moving to Cloudflare (unlimited static) |
| Sentry errors | 5,000/month [13b] | Low; static site plus local backend | Any day with more than 200 errors. Enable spike protection [13]; replays sample 0% (errors only) |
| Sentry replays | 50 [13b] | Up to 50 | Set `replaysSessionSampleRate: 0` |
| Gemini free | RPD not published [16] | Nightly smoke plus dev runs | Any 429; per-day request cap enforced in code; model ID pinned |
| Docker Hub pulls | 100 or 200 per 6 h [31] | ~1 per backend CI run | `toomanyrequests` in logs, then log in or mirror to GHCR |
| Dependabot PRs | n/a | ~4–8/week with groups and cooldown | More than 3 open at once: tighten groups |

## Confidence / what I could not verify
- **Private-repo branch protection on Free:** the plans page lists branch protection only for public repos on Free; the
  "Pro required for private" statement comes from a search summary of GitHub docs, not a page I read directly [6][6b].
  Test it in the GitHub UI before relying on it.
- Vercel's official fair-use **examples** (fair versus never fair) did not render. The commercial-use definition is quoted
  from a community answer whose author's staff status is not shown on the page [9]. Whether a showcase used to sell services is
  "commercial" is **not settled**. Resolved by ADR 0003, which defines a project-specific trigger.
- Gemini Flash text-model RPM/RPD: not published; read them from your own AI Studio dashboard.
- Sentry: whether sign-up needs a card. Grafana and Supabase: Free-tier overage behaviour. Cloudflare Workers' daily
  request number (not re-verified).
- Whether hosted runners share egress IPs for Docker Hub limits. Codecov tokenless uploads for public repos.
- Whether Dependabot updates SHA-pinned `uses:` lines in place. Widely done, but not read in docs today.
- All minute and usage figures in Part 2 are estimates, not measurements. Replace them with real numbers from the
  Actions usage page after two weeks.
- Added 2026-12-20: Tailscale's Terms of Service were not read, and its pricing pages do not define "non-commercial".
  Tailscale's relay (DERP) fallback was not re-verified. n8n: the FAQ was read, the licence text was not re-read.
  Ollama: "no authentication" rests on the local FAQ documenting none. The Cisco scan was seen as a search result only.

## Sources (all accessed 2026-12-19)
1. GitHub Actions billing, https://docs.github.com/en/billing/concepts/product-billing/github-actions
2. Actions runner pricing, https://docs.github.com/en/billing/reference/actions-runner-pricing
3. Actions limits, https://docs.github.com/en/actions/reference/limits
4. GitHub Pages limits, https://docs.github.com/en/pages/getting-started-with-github-pages/github-pages-limits
5. GitHub plans, https://docs.github.com/en/get-started/learning-about-github/githubs-plans
6. About GitHub Advanced Security, https://docs.github.com/en/get-started/learning-about-github/about-github-advanced-security
6b. Protected branches availability (search summary of), https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches and https://docs.github.com/en/enterprise-cloud@latest/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches
7. GitHub Packages billing, https://docs.github.com/en/billing/concepts/product-billing/github-packages
8. Vercel Terms of Service, section 4, https://vercel.com/legal/terms
9. Vercel Community, Hobby plan fair use for demo sites, https://community.vercel.com/t/question-on-fair-use-and-hobby-plan-suitability-for-demo-commercial-websites-in-portfolio/1769
10. Vercel fair use guidelines, https://vercel.com/docs/limits/fair-use-guidelines
10b. Vercel Hobby plan, https://vercel.com/docs/plans/hobby
11. Artifact and log retention, https://docs.github.com/en/organizations/managing-organization-settings/configuring-the-retention-period-for-github-actions-artifacts-and-logs-in-your-organization
12. Dependency caching, https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching
13. Sentry quotas, https://docs.sentry.io/pricing/quotas/
13b. Sentry pricing, https://sentry.io/pricing/
14. Gemini API terms, https://aistudio.google.com/docs/terms
15. Gemini API pricing, https://aistudio.google.com/docs/pricing
16. Gemini API rate limits, https://aistudio.google.com/docs/rate-limits
17. Neon pricing, https://neon.com/pricing
18. Dependabot options reference, https://docs.github.com/en/code-security/dependabot/working-with-dependabot/dependabot-options-reference
19. Dependabot on Actions runners, https://docs.github.com/en/code-security/dependabot/working-with-dependabot/about-dependabot-on-github-actions-runners
20. Cloudflare Workers static assets billing, https://developers.cloudflare.com/workers/static-assets/billing-and-limitations/
21. Netlify credit-based plans, https://docs.netlify.com/manage/accounts-and-billing/billing/billing-for-credit-based-plans/credit-based-pricing-plans/
22. About push protection, https://docs.github.com/en/code-security/secret-scanning/introduction/about-push-protection
23. About dependency review, https://docs.github.com/en/code-security/supply-chain-security/understanding-your-software-supply-chain/about-dependency-review
24. Vercel limits, https://vercel.com/docs/limits
25. Next.js static exports, https://nextjs.org/docs/app/guides/static-exports
26. Vercel Git deployments, https://vercel.com/docs/git
26b. Vercel for GitHub, https://vercel.com/docs/git/vercel-for-github
27. Vercel Deployment Protection, https://vercel.com/docs/deployment-protection
28. Cloudflare Pages limits, https://developers.cloudflare.com/pages/platform/limits/
29. Grafana Cloud pricing, https://grafana.com/pricing/
30. Supabase pricing, https://supabase.com/pricing
31. Docker Hub usage and limits, https://docs.docker.com/docker-hub/usage/
32. Codecov pricing, https://about.codecov.io/pricing/
33. n8n licence, https://github.com/n8n-io/n8n/blob/master/LICENSE.md
34. n8n pricing, https://n8n.io/pricing/
35. (removed: out of scope for this note)
36. Troubleshooting required status checks, https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/collaborating-on-repositories-with-code-quality-features/troubleshooting-required-status-checks
37. Triggering a workflow, https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow
38. release-please, https://github.com/googleapis/release-please
39. Control workflow concurrency, https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency
40. uv GitHub integration, https://docs.astral.sh/uv/guides/integration/github/
41. pnpm continuous integration, https://pnpm.io/continuous-integration
42. Secure use of Actions, https://docs.github.com/en/actions/reference/security/secure-use
43. zizmor audits, https://docs.zizmor.sh/audits/
44. zizmor integrations, https://docs.zizmor.sh/integrations/
45. Tailscale pricing FAQ, https://tailscale.com/kb/1251/pricing-faq (accessed 2026-12-20)
46. Tailscale pricing, Personal plan, https://tailscale.com/pricing?plan=personal (accessed 2026-12-20)
47. Ollama local FAQ, https://docs.ollama.com/faq (accessed 2026-12-20)
48. Cisco, Detecting exposed LLM servers: a Shodan case study on Ollama, https://blogs.cisco.com/security/detecting-exposed-llm-servers-shodan-case-study-on-ollama (search result only, accessed 2026-12-20)
49. n8n Community license FAQ, https://docs.n8n.io/n8n-community-license/community-license/license-faq (accessed 2026-12-20)
