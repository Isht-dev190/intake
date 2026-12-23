# Research synthesis: the mix-and-match blueprint
Date: 2026-12-18 | Feeds: ADRs for every row in "Decisions" | Status: research synthesis (not decisions)

This note combines eight research notes from the same date. Apart from the fact-check in section 9, which carries its
own sources, it adds no new external facts: every claim is cited in the source note named in brackets, e.g. [inspect], and numbers carry the labels those notes gave them ("estimate", "unverified").
Nothing here is decided. Each row in "Decisions" becomes an ADR only after owner approval and senior review.

| Short name | Note |
|---|---|
| [inspect] | 2026-12-18-inspect-ai-fit.md |
| [sandbox] | 2026-12-18-sandbox-runtime-aws.md |
| [provider] | 2026-12-18-provider-layer.md |
| [arch] | 2026-12-18-prior-art-architecture.md |
| [ui] | 2026-12-18-prior-art-ui-ux.md |
| [eng] | 2026-12-18-prior-art-engineering-practices.md |
| [heal] | 2026-12-18-self-healing-and-multi-agent.md |
| [buy] | 2026-12-18-outsourced-services.md |

## 1. Bottom line
- The research supports a **small, mostly bought system with one hard, original part**. Inspect AI supplies the eval
  engine (sandbox driver, skill injection, repeats, statistics, logs). Managed services supply errors, dashboards,
  uptime, secrets and hosting. What we build is the product: task suites with oracles, the arm comparison, the cost
  ledger, the trace alignment and diff, and the report card.
- Two independent notes reached "build on Inspect" [inspect][arch]. The strongest alternative is Harbor, and we
  borrow its task rules either way [arch].
- Sandbox compute is cheap at this scale (estimate $0.70 to $9 per experiment) [sandbox]. One experiment is at most
  30 tasks x 3 arms x 2 models x 3 repeats = 540 runs (360 with 20 tasks; the static-analyzer arm makes no model calls).
  Model spend will likely dominate cost (unmeasured), so Experiment 0's cost measurement is the number that matters.
- The proposal to let an AI fix production bugs without any human is not supported. Rollback with no AI and drafting
  fixes automatically are supported; merging AI-written code without a human is not [heal].
- The hardest design problem: aligning two agent traces step by step for a baseline-vs-skill diff. No reference was
  found in the products reviewed [ui] (absence of evidence, not a novelty claim).
  That is where the UI work can genuinely stand out.

## 2. Decisions this research supports (tentative)
| # | Decision | Tentative choice | Confidence | What would change it |
|---|---|---|---|---|
| 1 | Eval core | Inspect AI, exact version pinned, behind a thin adapter; our Postgres schema is the source of truth | Medium-high | `skill()` spike shows unrealistic skill exposure; each pinned-version upgrade costs more than about a day [inspect] |
| 2 | Provider layer | Inspect built-in providers calling Anthropic/OpenAI/Google directly; our own price table and spend ledger; no LiteLLM; OpenRouter only for unrecorded screening; Bedrock optional second route, labelled separately | Medium-high | Inspect drops a provider; Bedrock price parity verified and preferred for IAM |
| 3 | Sandbox runtime | Local: Inspect `docker` sandbox, hardened compose, gVisor for every run that loads skill content; deliberately malicious fixtures only on the EC2 host or a locked-down WSL2 distro (no drive automount, no interop, no credentials). AWS: one ephemeral EC2 Spot host with the same stack, created and destroyed by IaC per experiment, with teardown safety (section 3) | Medium | gVisor breaks gcc/sanitizers on CASTLE; Spot interruptions ruin runs |
| 4 | Queue / orchestration | **Conflict resolved below (section 3).** v1: no standing queue; one experiment = one resumable Inspect `eval_set` on the ephemeral host, triggered by a GitHub Actions workflow with AWS OIDC. The ADR must compare this simplest option with costs at 1x/10x/100x | Medium | A web "start run" button or more than one concurrent user appears |
| 5 | Demo hosting | Next.js static export on S3 + CloudFront | High | Demo needs server-side queries over many runs |
| 6 | Availability | Single-AZ everything; nothing always-on except S3/CloudFront | High | Uptime promised to someone |
| 7 | IaC | HCL on OpenTofu or Terraform. Not CDKTF (deprecated and archived) [eng] | Medium | Senior reviewer prefers CDK; HCL keeps IAM and networking explicit and reviewable in plan diffs. If OpenTofu is chosen, the `ask` guardrails must cover `tofu apply/destroy` |
| 8 | Demo policy | Recorded runs only (supported by cost and security findings) | High | none at this stage |
| 9 | License | Not researched. Constraint found: do not copy code from AGPL (Grafana, Dub), ELv2 (Phoenix) or FSL (Sentry) projects into an Apache-2.0 repo [ui] | n/a | dedicated license research |
| 10 | Record/replay | Inspect's model-output cache and offline re-scoring cover part of this [arch][inspect]; replaying *tool* outputs is unverified | Low | spike |
| new | Auth | None in v1; runs are started through IAM-authenticated CLI/CI [buy] | High | web admin UI or user accounts |
| new | Trace store | Inspect `.eval` files in S3 are the system of record; Postgres keeps one index row per sample (scores, tokens, cost, log URI) [arch] | Medium-high | UI needs cross-run queries over trace bodies |
| new | Database | Local Postgres in Docker for dev; for AWS choose between Aurora Serverless v2 at min 0 ACU and Neon Free in an ADR [buy] | Medium | measured query load |
| new | Agent under test | Two candidates: Inspect's own agent + `skill()`, or Claude Code inside the sandbox via `inspect_swe` [inspect][arch]. Decide after the spike; possibly both as separate configurations | Low | spike results |
| new | Incident automation | Autonomy levels L0 to L3 with a human merge for all AI code (section 6) [heal] | Medium-high | none for v1 |

## 3. Conflicts between notes, and how they were resolved
1. **Orchestration.** [buy] proposed Step Functions starting one Fargate task per run. [sandbox] found three problems:
   Inspect has no ECS/Fargate provider, Fargate cannot turn networking off per task, and security groups do not stop
   DNS exfiltration or block the metadata endpoint. Also, Fargate cannot run Docker inside a task, so the worker cannot
   host Inspect's Docker sandboxes there. Resolution: the ephemeral EC2 host runs the worker and the sandboxes. Step
   Functions is not needed for a single owner-triggered batch job. Note the tension with CLAUDE.md section 6 ("anything
   calling a model runs through a queue or durable workflow"): Inspect `eval_set` retries and resumes failed work, and
   we would document that as the durable mechanism in an ADR rather than add SQS for its own sake. Required with it:
   an instance-side self-terminate timer, a budget alarm, `log_dir` on S3 for Spot resume, and a tightly scoped OIDC role
   behind an environment approval (a forgotten on-demand m7i.xlarge is about $147/month, estimate [sandbox]).
   Unverified and load-bearing: whether Inspect offers a hook before each model call where our ledger can refuse it;
   the hard spend cap depends on it (spike 5).
2. **Public subnet.** [buy] recommends a public subnet to avoid a $32.85/month NAT gateway. That applies to the
   *worker host*, which must reach model APIs. Sandboxes keep `network_mode: none`. Open question: whether Inspect's
   agent bridge (model calls proxied from sandbox to host) works with `network_mode: none` [inspect]. That is spike 2.
3. **SkillsBench numbers and harness.** Earlier figures from search summaries and paper v1 did not match. Verified
   against paper v4 Sections 5.1.1 and 5.1.3: 87 tasks, 8 domains; curated skills +16.6 pp mean (range +4.1 to +25.7 pp);
   13 of 87 tasks negative; self-generated skills -8.1 to -11.5 pp below baseline [arch, corrected]. The harness is
   BenchFlow (paper v4 and README), not Harbor [inspect][arch, corrected].
4. **Ecosystem contribution.** "Port CASTLE to Inspect Evals" is no longer available: CASTLE is already listed, and
   inspect_evals now takes new evals only through a register [inspect]. Candidates instead: an Inspect sandbox
   provider (e.g. ECS isolated tasks or a gVisor hardening guide), a fix upstream in Inspect, or security tasks for
   Harbor/SkillsBench (their contribution policies were not checked).

## 4. Blueprint: component, choice, where the pattern comes from
| Component | Choice | Borrowed from |
|---|---|---|
| Task format | instruction + environment + verifier + oracle solution that must pass first; verifier runs in a separate sandbox; task semver (patch reuses, minor re-scores, major reruns) | Harbor, SkillsBench [arch] |
| Hold-out set | author skills and tasks separately; keep hidden tasks | critique of SkillsBench [arch] |
| Eval engine | Inspect `eval_set`, epochs >= 3, `pass_at_k`/Wilson intervals | Inspect [inspect] |
| Skill injection | Inspect `skill()` (verify exposure in spike) | Inspect [inspect] |
| Sandbox | hardened compose + gVisor; malicious-fixture checklist (egress, DNS, metadata IP, fork bomb, env vars, docker socket, fs writes) | [sandbox] |
| Provider + cost | direct vendor APIs; record *served* model ID; versioned price table per run; report cost with and without prompt caching | [provider] |
| Spend caps | our Postgres ledger (Inspect cost limit is not a hard cap); provider console limits as backstop | [provider] |
| Trace store | `.eval` in S3 + Postgres index; OpenTelemetry for our own services only | Langfuse data split, Inspect [arch] |
| API | FastAPI; backend layout, pre-commit and workflows taken from the template, not forked | full-stack-fastapi-template [eng] |
| API types | FastAPI OpenAPI -> Hey API client, CI drift check | [eng] |
| Data | SQLAlchemy 2 + Alembic; `alembic check`, Squawk, immutable-migration check; expand/contract | Sentry, PostHog [eng] |
| UI base | shadcn/ui (Radix variant) + Tailwind v4 OKLCH tokens in three tiers; 32 px rows; TanStack Table/Virtual; cmdk; Lucide; Geist | Langfuse/Opik/Laminar stack, Primer, Carbon [ui] |
| Run comparison | baseline-relative table, improved/regressed counts per column header, regression sort, "differs between arms" filter, state in URL | LangSmith, Braintrust, promptfoo [ui] |
| Trace replay/diff | transcript-first with tree/timeline toggles, pinned attribute columns, tabs per run; step alignment is ours to design | Laminar, Sentry, Inspect [ui] |
| Report card | leaderboard drilling to tasks, provenance block (model IDs, date, skill hash, run IDs), flaky rate next to pass rate | HELM, Inspect, Opik [ui] |
| Showing spread | every repeat as a dot, k/n, an interval; no box plots at n=3, no bars with error bars | [ui] |
| Design process | code-first with recorded fixture data; Figma mostly overhead for a solo builder | [ui] |
| Tooling | uv, ruff, mypy strict, pytest; pnpm, Biome, Vitest, Playwright; `just` as entry point | [eng] |
| CI | pr-title lint -> path filter -> pre-commit -> typecheck/contract/migrations -> tests, audit, Semgrep -> build -> compose + Playwright e2e -> one required `all-checks` gate | [eng] |
| Supply chain | Dependabot weekly with cooldown; release-please; gitleaks + Semgrep CE + zizmor while private; GitHub-native scanning when public | [eng] |
| Errors / dashboards / uptime | Sentry free, Grafana Cloud free, UptimeRobot free | [buy] |
| Secrets | SSM Parameter Store for config, Secrets Manager for model keys and webhook, pydantic-settings | [buy] |
| Kill switch | an SSM parameter read by the worker | [buy] |
| Notifications | Slack incoming webhook | [buy] |
| Agent roles | one lead, read-only helpers, an independent reviewer; no parallel coding agents | [heal] |

Cost caveat: the $3 to $13/month fixed-cost estimate in [buy] was computed for the Step Functions + Fargate design that
section 3 rejects, so it does not apply as is. For the chosen design the inputs are: EC2 Spot at $1.29 to $3.02 per
experiment [sandbox], plus EBS, a public IPv4 address while running and ECR storage, plus the non-compute items in [buy]
(secrets, database, free tiers). To be recomputed in the hosting ADR with inputs written out. All figures are estimates.

## 5. What we deliberately build (because it is the product)
Task suites with oracles and hold-outs; arm/model comparison with honest spread; the cost ledger and cost per pass;
trace alignment and diff; the skill report card; malicious-skill fixtures and the threat model; the results registry.

## 6. Incident automation (replaces "no human ever")
| Level | What | Who decides |
|---|---|---|
| L0 | rollback on failed deploy/alarm, health-check restarts, retries with jitter, kill switch (DLQ once a queue exists) | automatic, no AI |
| L1 | dedupe Sentry issues (server-side events only; browser-origin events never reach L2), rate limit, spend cap, sanitise error text; then a no-tools model classifies into fixed JSON | automatic |
| L2 | one sandboxed agent (debugging skill, no secrets, egress only to the model route, pushes limited to `bot/*` by repository rulesets, bot token without `workflows` permission; PR CI gets no secrets or `id-token`) reproduces, writes a failing regression test, opens a draft PR; reviewer subagent and CI check it | **human merges** |
| L3 | auto-merge Dependabot/Renovate patch bumps only (v1) | automatic behind green CI |
| Never | auth, IAM, migrations, infra, secrets, CI workflows, sandbox config, spend caps, data deletion, `.claude/` and CLAUDE.md | human only |
Why: error text is attacker-controlled (forged Sentry events have hijacked coding agents in public research), guardrail
products caught almost none of the log-borne injections tested, and passing tests overstates fix correctness (6.2 points
in one study, 4.2-9.0% in another). The SWE-Bench Pro score is weaker evidence because about 30% of its tasks are
estimated broken [heal].
The debugging skill itself can later be evaluated by this product on seeded bugs (the QA domain) [heal].

## 7. Spikes to run before writing ADRs (cheapest first)
1. **gVisor + C toolchain** (about half a day, $0): in a dedicated WSL2 distro with automount and interop off, run gcc, ASan/UBSan and gdb on 3 CASTLE programs under `runsc`.
2. **Inspect `skill()` and agent bridge** (about 1 day, model spend capped at a few dollars, needs approval): how skills are
   shown to the model; whether `inspect_swe`'s bridge works with `network_mode: none`.
3. **Malicious fixtures v0** (about half a day; on the EC2 host or the locked-down WSL2 distro): egress, DNS, metadata IP,
   fork bomb, env read, socket, fs write, `/mnt/c` probe, direct calls to the model proxy.
4. **Experiment 0 cost probe** (needs a spend cap first): 3 tasks x 2 arms x 1 model x 3 repeats to measure real cost and
   variance before the full 540-run experiment.
5. **Spend-cap hook** (about 2 hours, $0): confirm where Inspect lets our ledger refuse the next model call.

## 8. Not doing, and why
ClickHouse/Redis/Kafka (built for tens of thousands of events per minute; our estimate is hundreds to low thousands of
samples per month, i.e. a few experiments of up to 540 samples) [arch];
trace bodies in Postgres JSONB [arch]; LiteLLM in the trust path [provider]; OpenRouter for recorded runs [provider];
EKS ($73/month control plane if left on) [sandbox]; always-on ALB or NAT gateway [buy]; app auth in v1 [buy]; LLM
observability SaaS duplicating Inspect logs [buy]; parallel coding agents [heal]; Monaco (no mobile support) [ui].

## Confidence / what I could not verify
- This note inherits each source note's confidence section; read those before quoting anything.
- A separate fact-check of ten decision-critical claims was run on 2026-12-18; results are recorded in section 9.
- The orchestration resolution in section 3 is reasoning from two notes, not a researched comparison of
  Step Functions vs GitHub Actions vs a shell script.

## 9. Fact-check of decision-critical claims (second research agent, same session, 2026-12-18; all sources accessed 2026-12-18)
| # | Claim | Result | Primary source |
|---|---|---|---|
| 1 | LiteLLM compromised in 2026: 1.82.7-1.82.8 (March) and 1.107.0 (October); October payload ran via a `.pth` startup hook without import | Verified (the `.pth` detail is from Endor Labs' analysis, not LiteLLM) | https://osv.dev/vulnerability/GHSA-5mg7-485q-xm76 ; https://docs.litellm.ai/blog/tags/security ; https://www.endorlabs.com/learn/litellm-1-107-0-compromised-python-startup-hooks-steal-cloud-ai-and-proxy-credentials |
| 2 | Anthropic API version 2026-10-21 rejects `temperature`, `top_p`, `top_k` | Verified ("returns a 400 error on every model") | https://platform.claude.com/docs/en/api/versioning |
| 3 | Inspect cost limit is not a hard cap; retries unlimited; no timeout | Partly: first two verified; no default timeout is documented, "none" not confirmed | https://inspect.aisi.org.uk/setting-limits.html ; https://inspect.aisi.org.uk/reference/inspect_ai.model.html |
| 4 | Inspect has a native `skill()` tool copying SKILL.md skills into the sandbox | Verified | https://inspect.aisi.org.uk/reference/inspect_ai.tool.html |
| 5 | CASTLE listed in Inspect Evals; no new eval code accepted | Verified ("We no longer accept code submissions for new eval implementations") | https://ukgovernmentbeis.github.io/inspect_evals/ ; https://ukgovernmentbeis.github.io/inspect_evals/contributing |
| 6 | "Agentjacking": forged Sentry events hijacked Claude Code, Cursor, Codex; Sentry did not fix root cause | Verified per the researcher's own post (June 17, 2026; 85% success with no denominator). "Declined" is the researcher's framing; no Sentry statement found | https://tenetsecurity.ai/blog/agentjacking-coding-agents-with-fake-sentry-errors/ |
| 7 | App Runner closed to new customers from 2026-04-30 | Verified | https://docs.aws.amazon.com/apprunner/latest/dg/apprunner-availability-change.html |
| 8 | Google reroutes pinned `gemini-3.5-flash` to 3.6 | **Not supported.** Separate IDs and lifecycles are documented; only the `gemini-flash-latest` alias moved (forum report). [provider] corrected | https://docs.cloud.google.com/vertex-ai/generative-ai/docs/learn/model-versions |
| 9 | SWE-Bench Pro top public score 61.5 ± 3.1; OpenAI stopped reporting SWE-bench Verified (Feb 2026) | Verified (leaderboard page undated) | https://labs.scale.com/leaderboard/swe_bench_pro_public ; https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/ |
| 10 | Fargate cannot disable networking per task; EC2 nested virtualization in 2026 | Partly: `awsvpc` is required on Fargate (egress can still be restricted by security groups and subnets); nested virtualization launched Feb 2026 on C8i/M8i/R8i and extended Jun 2026 to C7i/M7i and others. AWS says "now available" | https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task_definition_parameters.html ; https://aws.amazon.com/about-aws/whats-new/2026/02/amazon-ec2-nested-virtualization-on-virtual |

Result: of ten decision-critical claims, 7 verified, 3 partly verified, 1 not supported (#8). Lesson for the rule set: Every claim that drives an ADR
gets a second check against primary sources before the ADR is accepted.

## 10. Glossary
- **ACU**: Aurora Capacity Unit, Aurora Serverless v2's billing unit; "min 0 ACU" lets the database pause when idle.
- **OIDC**: OpenID Connect; here, GitHub Actions proving its identity to AWS to get short-lived credentials, with no stored keys.
- **HCL**: HashiCorp Configuration Language, the file format of Terraform and OpenTofu.
- **Spot**: spare EC2 capacity sold at a discount that AWS can reclaim with two minutes' notice.
- **DLQ**: dead-letter queue; where messages go after repeated failed processing, for inspection instead of silent loss.
- **Wilson interval**: a confidence interval for a pass rate that behaves sensibly with few trials (e.g. 3 repeats).
- **Oracle solution**: a reference solution that must pass a task's checks before any agent is scored on it.
- **gVisor / runsc**: a user-space kernel that intercepts container system calls, so untrusted code never talks to the host kernel directly.
- **L0-L3**: autonomy levels for incident handling in section 6, from deterministic rollback (L0) to auto-merge (L3).
- **Rulesets**: GitHub repository rules that restrict who can push to which branches and what must pass before merge.
