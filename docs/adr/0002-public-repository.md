# 0002 Public repository from the first commit

Status: accepted (2026-12-19)

## Context
- **CI budget.** GitHub Free gives private repos $12 of Actions compute a month, and each job is rounded up to a whole minute. Without a payment method, Actions is blocked at the quota. Standard runners in public repos have no minute cap. Source: `docs/research/2026-12-19-free-tier-limits-and-ci.md`.
- **CI estimate.** The planned pipeline (path-filtered backend and frontend jobs, a workflow security scan, one gate job) is estimated at about 2,200 billed minutes a month as a private repo (an assumed ~360 runs at ~6 minutes, about $13 against the $12 allowance). It is an estimate, not a measurement, and it may exceed the allowance.
- **Free security features.** CodeQL, secret scanning, push protection and dependency review are free on public repos only on the Free plan.
- **No history yet.** The repo has no commits, so history can start clean. The staged rule files contained personal working notes that must not be public.

## Options
1. **Do nothing:** stay private and accept blocked CI mid-month.
2. Private now, public at launch. Same CI problem until launch, and no GitHub-native security scanning meanwhile (third-party scanners such as gitleaks still work).
3. **Public from the first commit**, with personal notes moved to the gitignored `docs/private/`.
4. Two repos: a private workbench plus a public product repo. History is split and needs constant syncing.
5. Private with a self-hosted runner. Unlimited minutes, but the machine must be on, and self-hosted runners are risky.

## Decision
Option 3. Sub-decision: `CLAUDE.md` stays public but impersonal. Personal notes and private agent files move to `docs/private/` and gitignored files, and `CLAUDE.md` imports them locally. Amended 2026-12-23 (CLAUDE.md v0.6): `CLAUDE.md` only points to the private notes, so nothing is imported from `docs/private/`.

## Consequences
- Easier: unlimited standard CI, free secret scanning with push protection, and branch protection with required checks.
- Harder: every commit is public. A leaked secret is exposed immediately, so the secret scan, push protection and the going-public checklist (PROJECT.md §17) are mandatory before the first push. Never use `pull_request_target`, and never expose secrets to PR jobs.
- Attribution: the public `CLAUDE.md` says an AI coding assistant is used (accepted 2026-12-20). The `Co-Authored-By` trailer marks content the assistant wrote or co-wrote (paired) (CLAUDE.md §1). Commits use the GitHub noreply email address.
- Regret risk: publishing something private by accident. Mitigation: `docs/private/` is gitignored, and the checklist runs before the push.

## Cost
$0 at 1x, 10x and 100x. Larger runners are billed even on public repos and are not used.

## Revisit when
GitHub changes its public-repo Actions terms, or a private component is needed. Such a component would go in a separate repo.
