# Research: Eval core - build on Inspect AI, a custom harness, or something else?
Date: 2026-12-18 | Feeds: ADR (Eval core) | Status: research note

## Question
Should the eval core (task loading, sandboxed agent runs, scoring, repeats, cost and trace capture) be built on
Inspect AI, written as a custom thin harness, or built on another framework (Harbor, BenchFlow, promptfoo,
DeepEval, OpenAI Evals, lm-evaluation-harness)? Constraints: team of one, small budget, deterministic checks,
3 arms (baseline / skill / static analyzer), at least 3 repeats, cost per pass, full traces, a read-only public demo.

## Bottom line (5-10 lines)
- Inspect AI covers most of the eval core already: per-sample Docker sandboxes with `network_mode: none` by default [5],
  a built-in `skill()` tool that installs Agent Skills into the sandbox [4], epochs with `pass_k`/`at_least` reducers and
  `std`/`stderr`/`ci_wilson` metrics [11], per-sample `cost_limit` [10], `total_cost` in usage records [18],
  offline re-scoring [12] and a static log viewer bundle [14]. Writing that ourselves would take weeks and look worse.
- Biggest risk: churn. It ships roughly weekly (0.3.207 to 0.3.298 between 2026-04-16 and 2026-12-16 [1]) and 7
  of the changelog entries read (0.3.288 to 0.3.298, Nov-Dec 2026) had "Breaking Changes" sections [20]. Pin an exact version and upgrade on purpose.
- Harbor is the strongest alternative. It is the Terminal-Bench 2.0 harness, has native `skills_dir` support [31][33],
  and BenchFlow (which SkillsBench runs on [29]) is in the same family. Both are CLI-agent-first, with fewer
  scoring and statistics primitives than Inspect.
- promptfoo, DeepEval, OpenAI Evals and lm-evaluation-harness are poor fits: none documents per-task sandboxing for
  agents [38][40][41][42].
- Surprise: CASTLE is already listed in the Inspect Evals catalogue as an external register entry [24][25]. "Port CASTLE"
  is therefore not available as our ecosystem contribution, and inspect_evals no longer accepts new eval code [22].
- Tentative: build on Inspect AI behind our own thin interface (our DB schema, not Inspect's, is the source of truth).

## Findings

### 1. Project health (as of 2026-12-18)
- Latest `inspect-ai` on PyPI: 0.3.298, released 2026-12-16. MIT license, Python >= 3.11 [1].
- Cadence: about 90 releases from 2026-04-16 to 2026-12-16 [1], mostly weekly or faster. Still 0.x.
- GitHub: about 3.6k stars, 1.1k forks, 8,937 commits on main, 383 open issues. Created by the UK AI Security
  Institute (repo under `UKGovernmentBEIS`) [2].
- Ecosystem: Meridian Labs publishes `inspect_swe` (0.3.6, 2026-12-15, MIT) [9], `inspect-sandboxes` (Daytona/E2B/Modal,
  0.6.2, 2026-12-06) [36] and `inspect_harbor` [34]. That is a second maintainer group, which means less bus-factor risk.
- Breaking changes are frequent. Examples: 0.3.296 makes a sample fail if the provider reports no usage while a cost
  limit is set; 0.3.293 changes how reducers treat `None` scores; 0.3.288 removes `web_browser()` [20].

### 2. Sandboxing
- Built in: `docker` and `local` (no isolation). External: `k8s`, `daytona`, `modal`, `proxmox`, `vagrant`, `openshell` [5].
- Every sample gets its own sandbox instance, even when the sandbox is defined at Task level [5].
- Network: the auto-generated compose file sets `network_mode: none`. A custom compose file replaces that default, so we
  must add it back ourselves. Custom tools run on the host and can still reach the network [5].
- Resource limits: `cpus` and `mem_limit` in `compose.yaml`. Exec output is capped at 10 MB and file reads at 100 MB.
  Exec output is truncated from the front, so long output can be silently incomplete [5].
- Isolation: the docs say plainly that the default Docker runtime shares the host kernel. For higher-risk evals they
  recommend gVisor (`runsc`), Kubernetes with gVisor, or a VM-based provider [5].
- Inspect does not document non-root or read-only root filesystem as defaults. We set both in our own compose
  file (inference from [5]; verify in a spike).
- Kubernetes provider (`inspect_k8s_sandbox`): 42 stars. Its README calls itself "a useful example" that "may require
  further tailoring" [35]. Treat it as immature for a team of one.
- Concurrency: `max_sandboxes` defaults to 2x CPUs for Docker and is shared across tasks [5][16].

### 3. Agents and Agent Skills support
- `react()` agent: a tool loop that ends on `submit()`, with options for attempts and context compaction [ReAct docs; see 3].
- Native Agent Skills support exists: the standard `skill()` tool "takes a list of paths that contain standard skill
  specifications, copies them into the sample's sandbox, and provides a tool description that enumerates the available
  skills". It requires a sandbox [4]. The changelog also has fixes for `install_skills()` (0.3.291, 0.3.292) [20].
- Not documented: the exact copy path, whether SKILL.md frontmatter is validated, and the exact disclosure behaviour [4].
  The Agent Skills spec defines `name` and `description` as required and describes three-level progressive disclosure [37].
- Agent bridge: `sandbox_agent_bridge()` runs any agent inside the sandbox and sends its model calls through a proxy on
  port 13131 to the Inspect model provider, so transcripts are captured. Tools the agent runs itself are logged only
  as the agent reports them [6].
- `inspect_swe` provides `claude_code()`, `codex_cli()`, `gemini_cli()`, `opencode()`, `mini_swe_agent()` and others [7].
  `claude_code()` has a `skills` parameter ("Additional skills to make available to the agent") and a `version` pin.
  Default `"stable"` downloads Claude Code at run time and resolves "once per process", so a retried run can install a
  newer release. Pin `version="x.x.x"` or pre-install it in the image (`version="sandbox"`) [8].
- Usage example for the skill tool, quoted from [4] (not our code):
  ```python
  skill_tool = skill([SKILLS_DIR / "system-info", SKILLS_DIR / "network-info"])
  ```

### 4. Repeats, variance, limits, cost
- `epochs=Epochs(n, reducers)`. Built-in reducers: `mean` (default), `median`, `max`, `min`, `mode`, `majority`,
  `pass_at_{k}`, `pass_k_{k}` (all k succeed), `at_least_{k}`, `collect` [11].
- Metrics: `accuracy`, `mean`, `var`, `std`, `stderr` (supports clustering), `bootstrap_stderr`, `ci`, `ci_wilson`
  (recommended for binary scores), `krippendorff_alpha` (agreement between judges) [11]. That covers "report spread"
  and "measure judge agreement" without custom statistics code.
- Per-sample limits: `time_limit`, `working_limit`, `message_limit`, `token_limit`, `turn_limit`, `cost_limit`. A sample
  that hits a limit exits early and is still scored, usually as incorrect [10].
- `cost_limit` needs price data for every model (`set_model_cost()` or `--model-cost-config`). It is not a hard cap:
  calls already in flight can overshoot. If the provider reports no usage (common with streaming), the sample fails [10][20].
- `ModelUsage` records input, output, cache-read/write and reasoning tokens plus `total_cost` [18].
  `samples_df()` exposes `model_usage`, `total_tokens`, `total_time`, `working_time` and `epoch` [19]. Inspect computes
  cost from configured prices, not from provider invoices. Reconcile it against provider billing.

### 5. Logs, re-scoring, viewer
- `.eval` is the default binary format, about 1/8 the size of `.json`. The two formats can be mixed [13].
- Read APIs: `read_eval_log(header_only=True)`, `read_eval_log_samples` (a generator), `read_eval_log_sample_summaries`,
  plus dataframe helpers [13][19]. Logs can be written straight to S3 [13].
- Schema stability: no stability promise found. The schema is exportable with `inspect log schema` [13]. Fields have
  been added over time, and older logs need `inspect log convert` [19]. So we copy what we need into Postgres at
  ingest and do not treat `.eval` as our API.
- Offline re-scoring: `inspect score <log>` or `score(log, scorer, action="append")`. Runs can be done with `--no-score`
  and scored later [12]. The docs do not say whether re-scoring needs a live sandbox. Deterministic checks that
  re-run code would need one, so cassettes or stored outputs matter (unverified).
- `inspect view bundle --log-dir logs --output-dir www` produces a static site for S3, GitHub Pages or Netlify. The
  host must support HTTP range requests [14]. That gives a free read-only trace viewer for the demo next to our own UI.

### 6. Running from a Python worker
- `eval()` takes epochs, every limit type, `log_dir`, `max_sandboxes`, `sandbox_cleanup`, `fail_on_error`,
  `retry_on_error` and `log_format` [17].
- `eval_set()` returns `(success, logs)`, retries up to 10 times by default, and resumes from its log dir. Re-running a
  finished set does nothing. Samples need stable explicit `id`s. Each eval set needs its own log dir [15].
  That maps directly onto a queue job with an idempotency key: one job = one log dir.
- `eval_async` is not in the main reference page I read [17]. Assume `eval()` runs in its own process per job
  (subprocess or worker process), not inside the API's event loop (unverified).
- Windows: the only Windows item seen is a log-viewer backslash fix in 0.3.298 [20]. Run the worker in Linux
  (WSL2 locally, Linux containers in AWS). Native Windows support is unverified.

### 7. inspect_evals and contributing
- Repo: MIT, about 785 stars [21]. 202 evals listed [24]. Security-relevant entries include CyberSecEval 2/3/4, Cybench, CyberGym, CVEBench, BaxBench,
  PatchEval, CodeIPI, and CASTLE [24].
- CASTLE is an external register entry (repo `AI-Sec-dev/inspect-eval-castle`, pinned commit `dc4d5aa`). The model gets a
  system prompt that asks for JSON with vulnerability presence and CWE. It is scored with the CASTLE Score
  (+5 correct detection, +2 correct true negative, -1 per false positive), and TPR/FPR are reported [25][26].
  The listing does not say whether a sandbox is used or which results exist [25].
- The contribution policy changed: PRs are accepted only from pre-approved contributors, and "We no longer accept code
  submissions for new eval implementations" [22]. New evals go through the Register instead. That needs a public
  repo with `@task`, pinned assets, an issue with an **arXiv URL**, and logs from 2 models over all samples [23].
  CONTRIBUTING also says evals designed by individuals "without external publication or adoption are generally not
  accepted" [22]. A register entry without a paper is therefore unlikely to be accepted (inference).

### 8. SkillsBench harness
- The SkillsBench paper (v4) runs on **BenchFlow**, "an open-source multi-turn agent benchmarking framework with uniform
  Skill injection, sandboxing, and trajectory logging". Scoring follows Terminal-Bench. Harbor appears only in the
  references [29].
- Setup: 87 tasks, 8 domains, 18 model-harness configurations [28]. The main results use OpenHands, Gemini CLI,
  Claude Code and Codex CLI, with 3 trials per (configuration, task, condition) cell [29].
- Headline: curated skills raise the mean pass rate from 33.9% to 50.5% [28]. Self-generated skills scored
  below the no-skill baseline (-8.1 to -11.5 pp) [29]. Cybersecurity (7 tasks): 29.5% to 48.4% [29].
- Task layout: `task.md`, `environment/` (Dockerfile, `skills/`), `oracle/solve.sh`, `verifier/test.sh` [27].
  Run with `bench eval run ... --skill-mode with-skill`. Modal is the default sandbox and `--sandbox docker` runs locally [27].
- BenchFlow: Apache-2.0, 379 stars, docs for 0.10. Agents run over ACP (Agent Client Protocol). Sandboxes: Docker,
  Daytona, Modal, AgentCore. It can import Harbor-style split tasks (`task.toml`, `instruction.md`, `tests/`) [30].
- Reuse: the SkillsBench repo is Apache-2.0 [27], so its tasks could be imported. `inspect_harbor` already runs Harbor
  tasks in Inspect [34], but whether it runs BenchFlow-native `task.md` tasks is unverified.

### 9. Alternatives
- **Harbor**: Apache-2.0, about 8.2k stars, PyPI 0.29.0 (2026-12-17), roughly every 2-3 weeks. Python >= 3.12 [31][32].
  Official Terminal-Bench 2.0 harness. Agents: Claude Code, OpenHands, Codex CLI and others. Local Docker plus many
  cloud providers [31]. Native `skills_dir` in `task.toml`: pre-integrated agents register the skills in their native
  config, and job-level skills override task skills with the same name [33]. The docs do not list which agents are
  pre-integrated [33]. No built-in epoch reducers or CI metrics are documented on the pages I read (unverified).
- **Custom thin harness**: full control and complete understanding of every component, but we would rebuild sandbox lifecycle, retries,
  limits, cost accounting, log format and viewer. It also weakens the "build on established tools" message.
- **promptfoo**: MIT, about 28.6k stars [38]. OpenAI announced its acquisition on 2026-03-09 and pledged to keep it open
  source [39]. Strong at prompt/red-team regression. No documented per-task agent sandbox [38]. Poor fit as the core.
- **DeepEval**: Apache-2.0, about 20.3k stars. Pytest-style, LLM-judge-centric metrics, trajectory metrics. Optional
  hosted Confident AI tie-in. No sandboxing documented [41]. Poor fit: judge-first conflicts with our deterministic-first rule.
- **OpenAI Evals**: MIT, about 19.9k stars. It points users to the hosted OpenAI dashboard and is "currently not accepting
  evals with custom code" [40]. Poor fit: vendor-tilted, no sandbox.
- **lm-evaluation-harness**: MIT, about 14.7k stars. Built for few-shot and log-likelihood benchmarks. No agent or sandbox
  support documented [42]. Wrong tool for agentic tasks.

## Options compared
| Option | Fit for skill A/B in sandbox | Effort (team of one) | Risks | Lock-in |
|---|---|---|---|---|
| Inspect AI (+ inspect_swe) | High: per-sample sandbox, `skill()`, epochs, cost limit, viewer | Low-medium | Weekly breaking changes; Docker default not hardened; Windows second-class | Medium: tasks are Python `@task`. Mitigate with our own schema and adapter |
| Harbor | High for CLI agents: native `skills_dir`, many cloud sandboxes | Low-medium | Thinner stats/scoring layer (unverified); fast 0.x releases | Medium: `task.toml` format (Inspect can read it via inspect_harbor [34]) |
| BenchFlow (SkillsBench harness) | High, made for this exact question | Low | 379 stars, 0.x, small team; our project would look like a SkillsBench wrapper | Medium-high |
| Custom thin harness | Whatever we build | High (weeks) | Bugs in sandbox and limits code; looks like reinvention | None |
| promptfoo | Low for sandboxed agents | Low | Ownership change in 2026 | Low |
| DeepEval | Low (judge-centric) | Low | Hosted-platform pull | Low-medium |
| OpenAI Evals | Low | Low | Vendor focus, closed to custom code | Medium |
| lm-evaluation-harness | Very low | n/a | Wrong problem | n/a |

## Tentative recommendation (owner decides via ADR) + what would change it
Build the eval core on **Inspect AI**, pinned to an exact version, behind a small internal adapter that
(1) turns our TaskSuite/AgentConfig into Inspect `Task`s, (2) runs `eval_set()` per queue job in a Linux worker process
with its own log dir, (3) ingests `.eval` logs into our Postgres schema (Run, Trace, Score). Arms:
A = `react()` + bash/text_editor, no skills. B = the same plus `skill([...])`. C = a solver that runs a static
analyzer in the sandbox with no model calls. Optional later arm: `claude_code(skills=..., version="x.y.z")` via inspect_swe.
Use `Epochs(3, [...])` with `pass_k_3`/`at_least_1`, `ci_wilson`, and `cost_limit` on every sample. Use
`inspect view bundle` as a secondary public trace viewer.

What would change it:
- A 1-day spike shows `skill()` + `react()` does not expose skills the way real agents do (for example no progressive
  disclosure). Then prefer agent-harness arms (inspect_swe, or Harbor `skills_dir`).
- Upgrading across 2-3 pinned versions costs more than about 1 day each. Then move the boundary lower (custom loop,
  Inspect only for sandbox and logs) or switch to Harbor.
- We decide CLI agents (Claude Code, Codex) are the main subject rather than raw models. Then Harbor becomes equal or better.
- The ecosystem-contribution goal requires inspect_evals and the Register stays closed to us. Then plan the contribution
  for Harbor/BenchFlow/SkillsBench tasks instead (their contribution policies were not checked).

## Pitfalls
- Baseline confound: CLI agents such as Claude Code may load user/project skills or built-in behaviour of their own. The
  baseline must run in an image with no skills directories, and that has to be proven in the trace (inference).
- Unequal arms: give A and B the same tools, sandbox, limits and prompt. Only the skill differs. Record the skill hash.
- Unpinned agent binaries: inspect_swe `"stable"`/`"latest"` can change between retries [8]. Pin the version and log the `InfoEvent`.
- Custom compose files lose `network_mode: none` [5]. Add a CI test that asserts no egress from the sandbox.
- Docker default runtime shares the host kernel [5]. Malicious-skill fixtures need gVisor or a VM-backed provider and their own ADR.
- `cost_limit` is not a hard cap and streaming can break it [10][20]. Keep our own per-day spend cap in the worker too.
- Front-truncated exec output [5] can hide checker output. Have checkers write results to files and read them back.
- Shuffled datasets or missing sample `id`s break `eval_set` resume [15].
- `.eval` schema has no stability promise [13][19]. Do not build the UI directly on raw logs.
- inspect_evals CASTLE uses its own prompt and scorer [25]. Our numbers will not be directly comparable unless we reuse it as-is.

## Glossary
- **Eval core**: the part that runs tasks against models and produces scores and logs.
- **Sandbox**: an isolated environment (here a container) where agent-run code executes.
- **Per-sample sandbox**: a fresh sandbox for every task instance, so runs cannot leak state into each other.
- **gVisor / runsc**: a user-space kernel that sits between a container and the host kernel for stronger isolation.
- **Epoch**: one repeat of every sample. 3 epochs = 3 runs per task.
- **Reducer**: a function that combines a sample's per-epoch scores into one (mean, pass_k, at_least).
- **pass@k**: chance that at least one of k attempts succeeds. **pass^k** (`pass_k_k`): chance that all k succeed.
- **Wilson interval**: a confidence interval for a proportion that behaves well with small N.
- **ReAct agent**: an agent loop that alternates reasoning and tool calls until it submits.
- **Agent bridge**: Inspect's proxy that lets an outside agent's model calls go through Inspect and get logged.
- **ACP**: Agent Client Protocol, a protocol for driving coding agents programmatically (as used by BenchFlow).
- **Progressive disclosure**: the agent sees only a skill's name and description until it chooses to load the body.
- **Cassette**: recorded tool or model outputs replayed so a run can be re-scored without live calls.
- **Lock-in**: the cost of switching away later.

## Confidence / what I could not verify
- High confidence: version and cadence, license, sandbox defaults, limits, epochs and reducers, re-scoring CLI, view bundle,
  inspect_evals policy and CASTLE listing (all from official docs and pages read on 2026-12-18).
- Medium: SkillsBench harness details (paper v4 and repo README agree on BenchFlow; earlier versions may have differed).
- Unverified: how `skill()` exposes skills to the model and whether it validates frontmatter; whether `inspect score` needs
  a sandbox; `eval_async` availability; Windows/WSL support; which Harbor agents auto-register skills; whether
  Harbor has epoch/CI statistics; whether `inspect_harbor` reads BenchFlow `task.md`; contribution policies of
  Harbor, BenchFlow and SkillsBench; whether `sandbox_agent_bridge()` works with `network_mode: none`.
- Star counts are snapshots from GitHub pages on 2026-12-18 and will drift.
- Inspect's changelog was read only for 0.3.288-0.3.298 (the first ~100k characters).
- Docs for the Harbor skills path differ between search snippets (`/harbor/skills`) and the page (`/runtime/skills`). I used the page [33].

## Sources
1. inspect-ai on PyPI (release history), https://pypi.org/project/inspect-ai/, accessed 2026-12-18
2. UKGovernmentBEIS/inspect_ai GitHub repository, https://github.com/UKGovernmentBEIS/inspect_ai, accessed 2026-12-18
3. Inspect AI documentation home, https://inspect.aisi.org.uk/, accessed 2026-12-18 (ReAct agent page: https://inspect.aisi.org.uk/react-agent.html)
4. Inspect AI: Standard Tools (skill tool), https://inspect.aisi.org.uk/tools-standard.html, accessed 2026-12-18
5. Inspect AI: Sandboxing, https://inspect.aisi.org.uk/sandboxing.html, accessed 2026-12-18
6. Inspect AI: Agent Bridge, https://inspect.aisi.org.uk/agent-bridge.html, accessed 2026-12-18
7. Inspect SWE documentation, https://meridianlabs-ai.github.io/inspect_swe/, accessed 2026-12-18
8. Inspect SWE: Claude Code agent, https://meridianlabs-ai.github.io/inspect_swe/claude_code.html, accessed 2026-12-18
9. inspect-swe on PyPI, https://pypi.org/project/inspect-swe/, accessed 2026-12-18
10. Inspect AI: Setting Limits, https://inspect.aisi.org.uk/setting-limits.html, accessed 2026-12-18
11. Inspect AI: Scoring Metrics (epochs, reducers), https://inspect.aisi.org.uk/metrics.html, accessed 2026-12-18
12. Inspect AI: Scoring Workflow, https://inspect.aisi.org.uk/scoring-workflow.html, accessed 2026-12-18
13. Inspect AI: Log Files, https://inspect.aisi.org.uk/eval-logs.html, accessed 2026-12-18
14. Inspect AI: Log Viewer (view bundle), https://inspect.aisi.org.uk/log-viewer.html, accessed 2026-12-18
15. Inspect AI: Eval Sets, https://inspect.aisi.org.uk/eval-sets.html, accessed 2026-12-18
16. Inspect AI: Parallelism, https://inspect.aisi.org.uk/parallelism.html, accessed 2026-12-18
17. Inspect AI reference: inspect_ai (eval parameters), https://inspect.aisi.org.uk/reference/inspect_ai.html, accessed 2026-12-18
18. Inspect AI reference: inspect_ai.model (ModelUsage, set_model_cost), https://inspect.aisi.org.uk/reference/inspect_ai.model.html, accessed 2026-12-18
19. Inspect AI: Dataframes, https://inspect.aisi.org.uk/dataframe.html, accessed 2026-12-18
20. Inspect AI CHANGELOG (0.3.288-0.3.298), https://raw.githubusercontent.com/UKGovernmentBEIS/inspect_ai/main/CHANGELOG.md, accessed 2026-12-18
21. UKGovernmentBEIS/inspect_evals GitHub repository, https://github.com/UKGovernmentBEIS/inspect_evals, accessed 2026-12-18
22. inspect_evals CONTRIBUTING.md, https://github.com/UKGovernmentBEIS/inspect_evals/blob/main/CONTRIBUTING.md, accessed 2026-12-18
23. inspect_evals Register README, https://github.com/UKGovernmentBEIS/inspect_evals/blob/main/register/README.md, accessed 2026-12-18
24. Inspect Evals catalogue, https://ukgovernmentbeis.github.io/inspect_evals/, accessed 2026-12-18
25. Inspect Evals: CASTLE listing, https://ukgovernmentbeis.github.io/inspect_evals/evals/castle/index.html, accessed 2026-12-18
26. CASTLE paper (arXiv 2503.09433), https://arxiv.org/abs/2503.09433, accessed 2026-12-18
27. benchflow-ai/skillsbench GitHub repository, https://github.com/benchflow-ai/skillsbench, accessed 2026-12-18
28. SkillsBench abstract (arXiv 2602.12670 v4), https://arxiv.org/abs/2602.12670, accessed 2026-12-18
29. SkillsBench full text (HTML), https://arxiv.org/html/2602.12670, accessed 2026-12-18
30. benchflow-ai/benchflow GitHub repository, https://github.com/benchflow-ai/benchflow, accessed 2026-12-18
31. harbor-framework/harbor GitHub repository, https://github.com/harbor-framework/harbor, accessed 2026-12-18
32. harbor on PyPI, https://pypi.org/project/harbor/, accessed 2026-12-18
33. Harbor docs: Task skills, https://docs.harborframework.com/core-concepts/tasks/skills, accessed 2026-12-18
34. Inspect Harbor documentation, https://meridianlabs-ai.github.io/inspect_harbor/, accessed 2026-12-18
35. UKGovernmentBEIS/inspect_k8s_sandbox GitHub repository, https://github.com/UKGovernmentBEIS/inspect_k8s_sandbox, accessed 2026-12-18
36. inspect-sandboxes on PyPI, https://pypi.org/project/inspect-sandboxes/, accessed 2026-12-18
37. Agent Skills specification, https://agentskills.io/specification, accessed 2026-12-18
38. promptfoo/promptfoo GitHub repository, https://github.com/promptfoo/promptfoo, accessed 2026-12-18
39. OpenAI: OpenAI to acquire Promptfoo (2026-03-09), https://openai.com/index/openai-to-acquire-promptfoo/, accessed 2026-12-18
40. openai/evals GitHub repository, https://github.com/openai/evals, accessed 2026-12-18
41. confident-ai/deepeval GitHub repository, https://github.com/confident-ai/deepeval, accessed 2026-12-18
42. EleutherAI/lm-evaluation-harness GitHub repository, https://github.com/EleutherAI/lm-evaluation-harness, accessed 2026-12-18
