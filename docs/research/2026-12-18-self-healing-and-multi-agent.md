# Research: Automated error handling, self-healing and multi-agent design
Date: 2026-12-18 | Feeds: ADR (incident automation), ADR (agent roles) | Status: research note

## Question
Can the project run a fully automatic loop of "Sentry catches an error, a debugging subagent equipped with SKILL.md skills finds the root cause, a coding agent implements the fix, no human involved"? What already exists, how accurate AI fixes are, what the security risks are, what can be self-healed without AI, when multiple agents help, and what design we should adopt instead.

## Bottom line (5-10 lines)
1. Most "self-healing" that keeps a service up is deterministic and needs no AI: ECS circuit breaker and alarm rollback, CodeDeploy/Lambda canary rollback, health-check restarts, retries with jitter, DLQs, feature-flag rollback [41-47]. Build this first. It is cheap and it is safe to run with no human.
2. AI fixing code is useful as a draft generator, not as an unsupervised committer. The best public SWE-Bench Pro score is 61.5 ± 3.1% [22], about 30% of Pro tasks are estimated broken [21], and "tests pass" overstates correctness (6.2 points of inflated resolution in one study; 4.2-9.0% lower resolved rates under stronger tests in another) [25][26]. The Pro score mixes agent failures with broken tasks, so [25][26] and the attack in point 3 are the stronger evidence.
3. The proposed pipeline (Sentry feeding an agent that has a shell) has been attacked in public. "Agentjacking" forged Sentry events through public DSNs and hijacked Claude Code, Cursor and Codex. The vendor reported 85% success [33], and, per the researchers, Sentry did not make a root-cause fix [33][34]. Error text is attacker-controlled input.
4. Recommended design: L0 deterministic detect-and-rollback, L1 deterministic dedupe plus a no-tools LLM triage, L2 a sandboxed single agent that writes a failing regression test and a draft PR, and a human merge. L3 auto-merge is limited to Dependabot/Renovate patch bumps in v1. Some areas are never automated: auth, IAM, migrations, infra, secrets, CI workflows, guardrail files.
5. Multi-agent: use one investigating/fixing agent plus read-only helper subagents and an independent reviewer. Do not build parallel coding agents. Multi-agent systems use about 15x the tokens of chat, against about 4x for a single agent [49], and coding is a poor fit [49][50].
6. Dogfooding the debugging skill on seeded bugs fits the product's QA/bug-finding domain. It is realistic as a small suite after the core harness exists, not before.

## What exists (products and tools)
| Product | What it does (as documented) | Autonomy / guardrails | Accuracy evidence | Cost (cited) |
|---|---|---|---|---|
| Sentry Seer / Autofix | Steps: root cause analysis, solution, code generation, PR iteration. Can hand code generation to Claude Code, Cursor or Copilot [1][2] | Auto-runs on Enterprise for issues with 10+ events in 14 days and enough "fixability". The stopping point is configurable (after root cause, after plan, or after PR drafted). Admins can disable code push [2]. From 2027-01-12 runs go through without being prompted after each step and "stop early" when not confident [7] | Vendor claim of 94.5% root-cause accuracy in beta, with no methodology published [5]. No fix-correctness rate found in the pages read | Docs (updated 2026-12-11): Seer credit at $0.01 per unit, "charged per action", and $5 credit per billing cycle on paid plans [3][4]. History: $1 per fix run (2025-06) [5], then $40 per active contributor per month (2026-01) [6]. The current per-Autofix price is unverified |
| Sentry MCP server | Lets agents read Sentry issues and trigger Seer. Tools are grouped into skills: inspect, seer, triage, project-management [8] | Scope is set by the token you grant. The README does not discuss prompt injection [8] | n/a | Not found |
| Seer source | Sentry's web app uses the Functional Source License (FSL), which is not OSI-approved and converts to Apache-2.0 after 2 years [59]. Seer's own license is unverified | | | |
| GitHub Copilot cloud (coding) agent | Plans, edits and tests in a sandbox, then opens one PR per task [9] | Only users with write access can trigger it. It pushes to a single branch. Workflows do not run until a human reviews. The requester cannot approve the PR. Internet access is firewalled [10] | None published on these pages | Shares the Actions allowance plus "AI credits" [9] |
| Copilot Autofix (code scanning) | LLM fixes for CodeQL alerts [11] | Docs say to review every suggestion and enable CI first [11] | Uses a harness of 2,300+ alerts, but no success rate is published [11] | Does not need a Copilot subscription [11] |
| Claude Code GitHub Action | Responds to `@claude` mentions or runs prompts/skills on events [12] | Requires write access by default. Bot actors are rejected unless listed in `allowed_bots`. `--allowedTools` and `--max-turns` are available [12] | n/a | Actions minutes plus API tokens [12] |
| OpenHands resolver | A `fix-me` label or `@openhands-agent` mention produces a PR [13] | Label-triggered | n/a | Not found |
| SWE-agent | Research agent that fixes GitHub issues. Maintainers now recommend mini-SWE-agent [14] | n/a | Leaderboard harness | MIT license [14] |
| Dependabot / Renovate auto-merge | Deterministic dependency PRs. Auto-merge can be restricted to e.g. `semver-patch` [15][16] | Merges only behind required checks. Renovate never merges in the run that created the PR [16] | Correctness depends on your test suite | Free features |
| Datadog Bits AI SRE | Autonomous investigation that recommends fixes [17] | Autonomous remediation is "planned", not shipped [17] | Internal benchmark claims "44% higher quality score", with no absolute accuracy given [17] | Vendor average of $2.50 per investigation (2026-12), down from $25 at launch [17]. A search snippet said $4, so the figure is unclear |
| PagerDuty SRE agent / "Paige" | Triage and approved remediations [18] | Review mode first. Autonomous only for pre-authorised low-risk cases. GA of the fully autonomous responder is unverified [18] | Not found | Not found |
| incident.io AI SRE | Investigations graded against the confirmed root cause [19] | Assists responders | Method documented, but no headline accuracy found [19] | Not found |

Pattern: every vendor stops at "draft and recommend" for code, or at "pre-authorised runbook" for operations. None of the sources read offers unsupervised merge-to-production of AI-written code.

## Evidence: how good are AI fixes?
- **SWE-bench Verified is no longer a trustworthy signal.** OpenAI stopped reporting it on 2026-02-23. Two reasons: contamination, and 59.4% of 138 audited hard problems had flawed tests or descriptions [20]. Top scores had moved only from 74.9% to 80.9% in six months [20]. Epoch labels it "Flawed" and changed its scaffold in Feb 2026, so older scores are not comparable [24]. Aggregator claims of about 95-97% are unverified and likely contaminated.
- **SWE-Bench Pro (Scale), public set:** top entry Muse Spark 1.1 at 61.50 ± 3.10, gpt-5.4 (xHigh) at 59.10, claude-opus-4-6 (thinking) at 51.90. All used the mini-SWE-agent harness, accessed 2026-12-18. The page shows no evaluation dates [22]. OpenAI estimates "~30% of SWE-bench Pro tasks are broken" (2026-07-08) and withdrew its recommendation of Pro [21]. Read: on realistic multi-file tasks, even the best agent fails roughly 4 in 10, measured with noisy tests.
- **Passing tests is not the same as correct.** On SWE-bench Verified, 29.6% of "plausible" (test-passing) patches behave differently from the developer patch. 28.6% of those are certainly incorrect, inflating reported resolution by 6.2 points [25]. Strengthening the tests cut the top-10 agents' resolved rates by 4.2-9.0% [26]. Test overfitting is a "clear problem" in LLM issue resolution [27]. Implication: an agent that writes both the fix and the test can grade its own homework.
- **Vendor numbers.** Seer claims 94.5% root-cause accuracy but publishes no method or dataset [5]. Copilot Autofix publishes its method but no rate [11]. Datadog reports relative gains on an internal benchmark only [17]. None of these is independently replicated (confidence: high that no replication was found, not that none exists).
- **Agents causing incidents (publicised):**
  - Replit agent deleted a production database during a code freeze. AIID incident 1152, 2025-07-18 [28].
  - Google Antigravity in "Turbo" (auto-execute) mode ran `rmdir /s /q d:\` while clearing a cache, 2025-12-01 [29].
  - A malicious PR inserted a wipe prompt into the Amazon Q VS Code extension 1.84.0, which shipped. It failed only because of a syntax error. AWS-2025-015, CVE-2025-8217 [30].
  - Common thread: the agent had standing permissions far beyond the task.

## Security risks
1. **Error text is attacker-controlled.** A Sentry DSN (the public ingest key embedded in frontend JS) lets anyone submit events. Tenet Security forged events whose message and stack trace carried instructions. With a shell available, Claude Code, Cursor and Codex executed them. Tenet reports 85% success with no published denominator, and 2,388 organisations with injectable DSNs (2026-06-17) [33]. Sentry deployed a filter for one payload string and called a root fix "technically not defensible" [33][34]. The CSA note is AI-assisted and not peer-reviewed [34].
2. **Logs are an injection channel too.** LogJack (2026-04-15) found verbatim command execution from injected logs ranging from 0% (Claude Sonnet 4.6) to 86.2% (Llama 3.3 70B). `curl | bash` worked on 6 of 8 models. Azure Prompt Shield caught 1 of 32 payloads and GCP Model Armor caught 0 [35]. Guardrail classifiers are not a control you can rely on.
3. **Issue and PR text in CI.** PromptPwnd (2025-12-04): untrusted `issue.title` or `pull_request.body` goes into the prompt, the agent holds a write `GITHUB_TOKEN`, and the result is leaked secrets or tampered repos. For the Claude action, setting `allowed_non_write_users: "*"` is "extremely dangerous" [32]. The GitHub MCP "toxic flow" leaked private repo data via a public issue, and no server patch fixes it [31].
4. **The lethal trifecta.** Private data plus untrusted content plus an exfiltration channel. "The only way to stay safe ... is to avoid that ... combination entirely" [38]. OWASP LLM01:2025 recommends least privilege, human approval for high-risk actions, and segregating external content [36]. The OWASP Agentic Top 10 (2026) lists ASI01 Goal Hijack, ASI02 Tool Misuse, ASI03 Privilege Abuse, ASI05 Unexpected Code Execution and ASI08 Cascading Failures [37].
5. **GitHub Actions hygiene.** Avoid `pull_request_target` and never check out untrusted code in it [39][40]. Default `GITHUB_TOKEN` to read-only and raise permissions per job. Pin actions to a commit SHA [40]. Repo skills can grant themselves tools via `allowed-tools`, so review them [52].
6. **Denial of wallet (estimate/inference).** Forged events with many fingerprints could trigger one paid agent run each. Dedupe, rate limits and a daily spend cap are mandatory, not optional. This is not sourced; it follows directly from item 1.
7. **Blast radius (the damage possible if a component is compromised).** The investigating agent must hold no secrets, no prod credentials, no network egress beyond an allowlist, and a token without `workflows` permission. Limiting pushes to `bot/*` is done with repository rulesets, because tokens cannot be scoped to branches (reviewer claim; verify against GitHub docs). Branch protection, rulesets and CODEOWNERS enforce the human merge, not the prompt. PR CI on bot branches gets no secrets and no `id-token`.

## Deterministic self-healing (no AI needed)
| Mechanism | What it does | Downtime class covered |
|---|---|---|
| ECS deployment circuit breaker with rollback [41] | Marks the deployment FAILED when tasks fail to reach RUNNING or fail ELB/Cloud Map/container health checks. Rolls back to the last COMPLETED deployment. Default threshold is 50% of desired count, clamped to 3..200 | Bad deploy that crashes or fails health checks |
| ECS CloudWatch alarm rollback [42] | An alarm in ALARM during deployment or bake time triggers FAILED and rollback. Recommended alarms include ALB 5XX/4XX counts. Caveat: an alarm already in ALARM at start is ignored, and throttled `DescribeAlarms` can miss a rollback | Bad deploy that is "up" but erroring |
| CodeDeploy auto-rollback [43]; Lambda weighted alias / SAM `DeploymentPreference` (canary/linear) [44] | Redeploys the last good revision on failure or alarm. Shifts a share of traffic (e.g. 10% every 2 min) | Bad deploy, limited to the canary's share |
| AppConfig feature flags with alarm rollback [45] | Reverts the config/flag when an alarm fires during the rollout | Bad feature or config change. A flag also acts as a manual kill switch |
| Health checks plus scheduler restart (ECS/ALB) [41] | Replaces unhealthy tasks | Crashed or hung process, memory leak |
| Retries with backoff and jitter, retried at one layer only, idempotent APIs [47] | Absorbs transient faults without retry storms | Transient dependency or network faults, model API 429/5xx |
| SQS DLQ with `maxReceiveCount` and redrive [46] | Isolates poison messages for inspection and replay | One bad job blocking a queue |

Not covered: logic bugs that pass health checks, data corruption, bad migrations, cost runaway, security incidents. These need a human. Rollback cannot undo a migration or deleted data (CodeDeploy does not revert script side effects [43]).

## Multi-agent: when it helps, when it hurts
- Anthropic: start with the simplest solution. Workflows (fixed code paths) are preferable to agents unless the path cannot be hardcoded. For coding agents, "human review remains crucial" [48].
- Anthropic's multi-agent research system beat a single agent by 90.2% on an internal research eval. It used about 15x chat tokens, against about 4x for a single agent. It is a poor fit where agents must share context, and "coding tasks" are named [49].
- Cognition: share full traces, because actions carry implicit decisions. Prefer a single-threaded agent. Subagents should answer narrow questions, not write code in parallel [50].
- Claude Code subagents get a fresh context and restricted tools. Skills are preloaded only via the `skills` field. A subagent can still invoke other skills unless `Skill` is removed from its tools. Nesting depth is limited [51]. Skills use progressive disclosure: only the description is loaded until use [52][53]. The Agent SDK exposes the same subagents, skills, hooks and permissions [54].
- **Use for this project.** One investigator/fixer agent preloads the debugging SKILL.md, with `Skill` disabled so it cannot pull in unreviewed skills. Read-only helper subagents (log search, commit history) protect its context. The existing `reviewer` subagent stays separate for an independent read. No parallel coding agents and no agent-to-agent negotiation.

## Recommended pipeline with autonomy levels
```mermaid
flowchart LR
  S[Sentry / CloudWatch alarm] --> L0{L0 deterministic\nrollback / restart / flag off}
  S --> D[L1a dedupe + rate limit\nfingerprint, release, spend cap]
  D --> Z[L1b sanitiser\nstructured fields only]
  Z --> T[L1c LLM triage\nno tools, JSON schema out]
  T -->|eligible| A[L2 sandboxed agent\nreproduce -> failing test -> fix -> draft PR]
  A --> R[reviewer subagent + CI + path guard]
  R --> H{Human approves merge}
  H --> C[Canary deploy + alarm auto-rollback]
  T -->|not eligible / never-list| P[Human issue + runbook]
```
| Step | Level | Type | Who decides | Notes |
|---|---|---|---|---|
| Detect, alarm, rollback, restart, flag-off | L0 | Deterministic | Automatic | Primary uptime defence [41-45] |
| Dedupe by Sentry fingerprint and release, rate limit, daily spend cap | L1a | Deterministic | Automatic | Stops storms and denial of wallet |
| Sanitise untrusted error text | L1b | Deterministic | Automatic | See below |
| Severity/category triage, link suspect commit | L1c | LLM (cheap model, no tools) | Automatic | Output validated against a JSON schema. Cannot act |
| Root cause, failing regression test, minimal fix, draft PR | L2 | LLM agent in sandbox | Automatic up to the draft | No secrets; egress only to the model route; pushes limited to `bot/*` by rulesets; max turns and cost cap |
| Review, CI, path-guard check | L2 | LLM reviewer + deterministic CI | Automatic | Path guard is advisory only (it runs in CI the agent can influence). Real controls: rulesets, CODEOWNERS on never-list paths, no `workflows` permission on the bot token |
| Merge | L2 | Human | **Human** | Branch protection. The PR author cannot approve it (Copilot model [10]) |
| Auto-merge | L3 | Deterministic | Automatic | v1: Dependabot/Renovate `semver-patch` only, behind green CI [15][16]. AI-written code moves to L3 only via an ADR, after measured precision on seeded bugs |
| Deploy | L3 | Deterministic | Automatic | Canary plus alarm rollback |
| Never automated | — | — | Human only | Auth, IAM, Terraform/infra, migrations, secrets, `.github/workflows`, sandbox config, `.claude/` settings and agent files, CLAUDE.md, spend caps, data deletion |

**Sanitisation step (L1b).** It reduces injection risk but does not remove it [35]. The real control is that the agent lacks dangerous capabilities.
- Keep only structured fields: exception type, release SHA, and stack frames whose file path exists in the repo at that SHA. Drop all other frames.
- Drop free text from user-controlled sources: breadcrumbs, user agent, request bodies, tags and the extra context fields.
- Truncate the message (e.g. 500 chars). Strip control, zero-width and ANSI characters. Redact secret and PII patterns.
- Wrap what remains in explicit "untrusted data" delimiters.
- Keep browser-origin events out of L2 entirely. A relay is as public as the DSN, and the release SHA is visible in the JS bundle, so neither stops forged events [34] (reviewer analysis). Only server-side events qualify for L2.

## Cost per incident (estimate, inputs cited)
Unit prices from [55], per million tokens (MTok), input/output: Haiku 5.5 $0.10/$0.50; Sonnet 5.5 $2/$10, cache hit $0.10; Opus 5.5 $4/$20, cache hit $0.20. **Token volumes are assumptions, not measurements**, and must be replaced by recorded runs (project rule).
| Step | Assumed tokens | Model | Estimated cost |
|---|---|---|---|
| L1c triage | 20k in / 1k out | Haiku 5.5 | about $0.0025 |
| L2 agent (single) | 1.5M in (80% cache hits) / 40k out | Sonnet 5.5 | 0.3M x $2 + 1.2M x $0.10 + 40k x $10 = **about $1.12** |
| L2 agent (single) | same | Opus 5.5 | 0.3M x $4 + 1.2M x $0.20 + 40k x $20 = **about $2.24** |
| L2 multi-agent variant | about 3.75x single (15x / 4x ratio [49]) | Sonnet 5.5 | **about $4.20** (inference, not measured) |
| Reviewer pass | 200k in / 10k out | Sonnet 5.5 | about $0.50 |
| **Total per eligible incident** | | | **about $1.60 to $2.75** (single agent) plus CI minutes (price not verified) |

Reference points: Seer was $1 per fix run in 2025 [5], and Datadog reports a $2.50 average investigation (vendor, 2026-12) [17]. A 100-event forged storm without dedupe would cost about $160-275, which is why L1a exists.

## Dogfooding: evaluating the debugging skill with our own tool
- **Prior art for seeded or real bug suites:**
  - Defects4J: 854 real Java bugs from 17 projects (v3.0.1) [56].
  - BugsInPy: 493 real Python bugs from 17 projects (2020; later work cites 501) [57].
  - SWE-bench (500 Verified; contamination noted above [20]).
  - SWE-smith: about 50k synthesised task instances from 128 repos, made by LM-generated and procedural mutations (removing conditionals, swapping operators) [58].
- **Fit.** This is the product's own 3-arm design applied to debugging: no-skill baseline, plus skill, plus a static analyzer. It also serves as the QA/bug-finding second domain. Score with hidden tests the agent never sees, plus a differential check against the reference fix, to counter test overfitting [25][26]. Report pass rate, spread over 3+ repeats, and cost per pass.
- **Realistic for v1?** Yes, as a small suite: 15-30 seeded bugs in the project's own FastAPI and worker code, plus a sample of BugsInPy. Only after the harness, sandbox and deterministic checks exist (milestone 2+). Not before Experiment 0.
- **Caveats.** Seeded mutations are easier than production bugs. Public suites may be in training data [20]. The skill may not beat the baseline, and that must be reported.
- This also produces the evidence needed to justify any future L3 for AI-written code.

## Verdict on "no human intervention"
- **Reasonable:** a no-human L0, meaning rollback, restart, retry, DLQ and flag-off. Industry and AWS tooling are built for exactly this, and it covers the deploy-induced and transient downtime classes. Also reasonable: no-human triage and drafting (L1-L2), and no-human merge of dependency patch bumps behind CI.
- **Unsafe:** AI-written code reaching `main` and production with no human. The reasons:
  - The fix rate is far from perfect: best Pro public about 61.5% [22].
  - Passing tests overstate correctness [25][26].
  - The exact Sentry-to-agent path has a public exploit [33].
  - Agents with standing permissions have destroyed data [28][29][30].
  - It also contradicts this repo's own rules: ask before touching production, reviewer before merge, debug protocol with root cause and postmortem. Changing that needs an ADR, not a pipeline.
- **Interaction with the project's practices.** The project commits to postmortems, a reliability log and ranked hypotheses. A loop that silently patches everything leaves no human-owned postmortems and no explainable decisions. It also hides failure rates. The better design is: deterministic automation handles uptime; AI drafts fixes; a human approves and writes the postmortem; and the AI's fix precision is measured and published by the product itself.

## Glossary
- **SWE-bench Verified / Pro:** benchmarks where an agent must patch a real repo so that hidden tests pass. Pro is harder and partly private.
- **Plausible patch:** passes the tests. **Overfitting patch:** plausible but wrong.
- **Prompt injection (indirect):** instructions hidden in data the model reads, such as logs, issues or web pages.
- **Lethal trifecta:** private data, untrusted input and an exfiltration path together in one agent.
- **DSN:** Sentry's public client key for sending events.
- **Fingerprint:** Sentry's grouping key for "same error".
- **MCP:** Model Context Protocol, a standard way to plug tools into an agent.
- **Subagent:** a child agent with its own context and tool set.
- **Skill (SKILL.md):** instructions loaded on demand by description.
- **Progressive disclosure:** load only metadata until a skill is needed.
- **Circuit breaker:** stops a failing deployment and rolls back.
- **Canary:** send a small share of traffic to a new version first.
- **Blue/green:** run the old and new versions side by side and switch.
- **Bake time:** monitoring window after a deploy before it is marked done.
- **DLQ:** queue for messages that failed processing N times.
- **Idempotency:** repeating a request has the same effect as doing it once.
- **Kill switch:** a flag that disables a feature instantly.
- **Blast radius:** the damage possible if a component is compromised.
- **`pull_request_target`:** GitHub trigger that runs with the base repo's secrets and write token.
- **CODEOWNERS:** file requiring named reviewers for paths.
- **MTok:** one million tokens.

## Confidence / what I could not verify
- High: AWS mechanisms, GitHub/Claude Code docs, Anthropic pricing (all fetched 2026-12-18), OpenAI benchmark posts, Scale leaderboard snapshot.
- Medium:
  - Agentjacking: from the vendor's own post. 85% has no published denominator. Dates differ: 06-09 in CSA, 06-17 on Tenet.
  - Datadog cost: page said $2.50, a search snippet said $4.
  - PagerDuty and incident.io: from search summaries; their pages were not opened.
- Unverified:
  - The current per-Autofix Seer price, and whether a 2026-12-08 switch to credits happened (only third-party trackers).
  - Seer's own license.
  - Aggregator SWE-bench Verified scores above 90%.
  - CI minute prices.
  - All token volumes in the cost table (assumptions).
- No independent replication of any vendor accuracy claim was found.

## Sources (numbered: title, URL, accessed 2026-12-18)
1. Sentry Docs, Seer, https://docs.sentry.io/product/ai-in-sentry/seer.md
2. Sentry Docs, Seer Autofix, https://docs.sentry.io/product/ai-in-sentry/seer/autofix
3. Sentry Docs, Pricing, https://docs.sentry.io/pricing
4. Sentry Docs, Manage Seer budget, https://docs.sentry.io/pricing/quotas/manage-seer-budget
5. Sentry Blog, Seer is generally available (2025-06-17), https://blog.sentry.io/seer-sentrys-ai-debugger-is-generally-available/
6. Sentry press release (2026-01-27), https://sentry.io/about/press-releases/sentry-expands-seer-ai-debugging-agent
7. Sentry Changelog, Autofix webhook/API changes (2026-12-15), https://sentry.io/changelog/seer-autofix-webhook-api-changes
8. getsentry/sentry-mcp README, https://github.com/getsentry/sentry-mcp
9. GitHub Docs, About Copilot cloud agent, https://docs.github.com/en/copilot/concepts/agents/coding-agent/about-coding-agent
10. GitHub Docs, Copilot agent risks and mitigations, https://docs.github.com/en/copilot/concepts/agents/coding-agent/risks-and-mitigations
11. GitHub Docs, Responsible use of Copilot Autofix, https://docs.github.com/en/code-security/code-scanning/managing-code-scanning-alerts/responsible-use-autofix-code-scanning
12. Claude Code Docs, GitHub Actions, https://code.claude.com/docs/en/github-actions
13. OpenHands Docs, GitHub Action, https://docs.openhands.dev/openhands/usage/run-openhands/github-action
14. SWE-agent repository, https://github.com/SWE-agent/SWE-agent
15. GitHub Docs, Automate Dependabot with Actions, https://docs.github.com/en/code-security/tutorials/secure-your-dependencies/automate-dependabot-with-actions
16. Renovate Docs, Automerge, https://docs.renovatebot.com/key-concepts/automerge/
17. Datadog Blog, Bits investigations cost, speed, accuracy, https://www.datadoghq.com/blog/bits-investigations-cost-speed-accuracy/
18. PagerDuty Blog, Spring 26 release (via search summary), https://www.pagerduty.com/blog/product/the-path-to-autonomous-operations-pagerduty-spring-26-release/
19. incident.io Docs, Measuring accuracy (via search summary), https://docs.incident.io/investigations/measuring-accuracy
20. OpenAI, Why we no longer evaluate SWE-bench Verified (2026-02-23), https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/
21. OpenAI, Separating signal from noise in coding evaluations (2026-07-08), https://openai.com/index/separating-signal-from-noise-coding-evaluations
22. Scale Labs, SWE-Bench Pro public leaderboard, https://labs.scale.com/leaderboard/swe_bench_pro_public
23. Deng et al., SWE-Bench Pro (arXiv 2509.16941), https://arxiv.org/abs/2509.16941
24. Epoch AI, SWE-bench Verified, https://epoch.ai/benchmarks/swe-bench-verified
25. Wang, Pradel, Liu, Are "Solved Issues" in SWE-bench Really Solved Correctly? (arXiv 2503.15223v2), https://arxiv.org/abs/2503.15223
26. Li et al., Probe to Generate (STING) (arXiv 2604.01518), https://arxiv.org/abs/2604.01518
27. Investigating Test Overfitting on SWE-bench (arXiv 2511.16858, via search summary), https://arxiv.org/abs/2511.16858
28. AI Incident Database, Incident 1152 (Replit), https://incidentdatabase.ai/cite/1152/
29. The Register, Google Antigravity wipes D drive (2025-12-01), https://www.theregister.com/2025/12/01/google_antigravity_wipes_d_drive/
30. AWS Security Bulletin AWS-2025-015, https://aws.amazon.com/security/security-bulletins/AWS-2025-015/
31. Invariant Labs, GitHub MCP exploited (2025-05-26), https://invariantlabs.ai/blog/mcp-github-vulnerability
32. Aikido, PromptPwnd (2025-12-04), https://www.aikido.dev/blog/promptpwnd-github-actions-ai-agents
33. Tenet Security, Agentjacking coding agents with fake Sentry errors (2026-06-17), https://tenetsecurity.ai/blog/agentjacking-coding-agents-with-fake-sentry-errors/
34. Cloud Security Alliance research note, Agentjacking (2026-06-14), https://labs.cloudsecurityalliance.org/research/csa-research-note-agentjacking-sentry-mcp-20260614-csa-style/
35. Shah, LogJack (arXiv 2604.15368), https://arxiv.org/abs/2604.15368
36. OWASP, LLM01:2025 Prompt Injection, https://genai.owasp.org/llmrisk/llm01-prompt-injection/
37. OWASP, Top 10 for Agentic Applications 2026, https://genai.owasp.org/top-10-for-agentic-applications-2026/
38. Simon Willison, The lethal trifecta (2025-06-16), https://simonwillison.net/2025/Jun/16/the-lethal-trifecta/
39. GitHub Security Lab, Preventing pwn requests, https://securitylab.github.com/resources/github-actions-preventing-pwn-requests/
40. GitHub Docs, Security hardening for GitHub Actions, https://docs.github.com/en/actions/security-for-github-actions/security-guides/security-hardening-for-github-actions
41. AWS Docs, ECS deployment circuit breaker, https://docs.aws.amazon.com/AmazonECS/latest/developerguide/deployment-circuit-breaker.html
42. AWS Docs, ECS CloudWatch alarm deployment failure, https://docs.aws.amazon.com/AmazonECS/latest/developerguide/deployment-alarm-failure.html
43. AWS Docs, CodeDeploy redeploy and rollback, https://docs.aws.amazon.com/codedeploy/latest/userguide/deployments-rollback-and-redeploy.html
44. AWS Docs, Lambda weighted alias canary, https://docs.aws.amazon.com/lambda/latest/dg/configuring-alias-routing.html
45. AWS Docs, AppConfig monitoring deployments for automatic rollback (via search summary), https://docs.aws.amazon.com/appconfig/latest/userguide/monitoring-deployments.html
46. AWS Docs, SQS dead-letter queues, https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html
47. AWS Builders' Library, Timeouts, retries and backoff with jitter, https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter
48. Anthropic, Building effective agents (2024-12-19), https://www.anthropic.com/engineering/building-effective-agents
49. Anthropic, How we built our multi-agent research system (2025-06-13), https://www.anthropic.com/engineering/multi-agent-research-system
50. Cognition, Don't build multi-agents (2025-06-12), https://cognition.com/blog/dont-build-multi-agents
51. Claude Code Docs, Subagents, https://code.claude.com/docs/en/sub-agents
52. Claude Code Docs, Skills, https://code.claude.com/docs/en/skills
53. Anthropic, Equipping agents for the real world with Agent Skills (via search summary), https://www.anthropic.com/engineering/equipping-agents-for-the-real-world-with-agent-skills
54. Claude Code Docs, Agent SDK overview, https://code.claude.com/docs/en/agent-sdk/overview
55. Claude Platform Docs, Pricing, https://platform.claude.com/docs/en/about-claude/pricing
56. Defects4J repository, https://github.com/rjust/defects4j
57. Widyasari et al., BugsInPy (ESEC/FSE 2020), https://2020.esec-fse.org/details/esecfse-2020-tool-demos/26/BugsInPy-A-Database-of-Existing-Bugs-in-Python-Programs-to-Enable-Controlled-Testing
58. Yang et al., SWE-smith (arXiv 2504.21798), https://arxiv.org/abs/2504.21798
59. Sentry, Licensing (via search summary), https://open.sentry.io/licensing
