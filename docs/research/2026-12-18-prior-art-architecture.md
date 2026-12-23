# Research: Prior art - architecture
Date: 2026-12-18 | Feeds: architecture.md, ADRs | Status: research note

## Question
Which open-source projects in LLM/agent evaluation, benchmark harnesses, LLM observability and agent sandboxes are the best references for this project's architecture? For each: what to borrow, what not to copy at 1x, and what broke for them at scale. Also: is there a standard trace schema (OpenTelemetry GenAI, Inspect `.eval`, Harbor ATIF) we should adopt rather than invent?

## Bottom line (5-10 lines)
1. Do not build an agent loop, sandbox driver, log format or epoch statistics. Inspect AI already has all four: per-sample Docker sandboxes with `network_mode: none` by default, a native `skill()` tool, `epochs` with `pass_at_k` reducers, offline re-scoring and a compressed `.eval` log [3][4][6][7][8]. Its companion `inspect_swe` runs Claude Code inside the sandbox while proxying model calls back to the host, so keys never enter the sandbox. That is designed to fit our rule that keys stay out of the sandbox [9][10]. Unverified: whether the bridge works with `network_mode: none`, and whether sandboxed code can call the proxy directly to spend budget.
2. Harbor, the successor to the Terminal-Bench harness, is the closest prior art for the *task* side. Its task = instruction + sandbox + verifier, plus an oracle solution, a separate verifier sandbox and a documented anti-reward-hacking checklist [12][13][17]. Borrow the task layout and the checklist even if Inspect stays the engine.
3. SkillsBench already does "skills vs no skills" at scale (87 tasks across 8 domains in paper v4, revised 14 Jun 2026; earlier versions reported 84-86) [19] and has been publicly criticized for curated skills that overfit the tasks [19][20]. Our differentiator must be rigor and the product layer, not the comparison itself.
4. Observability platforms (Langfuse, Opik, Laminar) converged on Postgres/MySQL + ClickHouse + Redis + S3. They got there by hitting real limits at tens of thousands of events per minute [28]. We will produce thousands of traces per *month*. Copy their data split (metadata in SQL, trace bodies in blobs), not their stack.
5. The cheapest credible design: Postgres holds run/score/cost metadata. Inspect `.eval` files sit in S3 as the system of record for traces. The UI reads per-sample data lazily from `.eval`. Emit OpenTelemetry for *our own* service telemetry only. The GenAI semantic conventions are still "Development" status, so treat them as an export format, not our storage schema [40][42].

## Selection criteria and scoring table
Criteria, each scored 0-3: **(a)** domain closeness (agent eval with sandbox and deterministic checks scores 3, generic LLM tracing scores 1-2); **(b)** architecture quality and documentation (architecture pages, self-hosting docs, design write-ups); **(c)** maturity and activity (a release within 6 months of 2026-12-18 scores 3); **(d)** license (OSI permissive 3, open-core 2, source-available 1); **(e)** lessons usable by a team of one.
Stars and releases were pulled from the GitHub API and PyPI on 2026-12-18 [1][11][22][23][26][30][34][38][45].

| # | Project | Stars | Latest release (date) | License | a | b | c | d | e | Total |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | Inspect AI | 3,568 | 0.3.298 (2026-12-16) | MIT | 3 | 3 | 3 | 3 | 3 | **15** |
| 2 | Harbor | 8,186 | v0.29.0 (2026-12-17) | Apache-2.0 | 3 | 3 | 3 | 3 | 2 | **14** |
| 3 | promptfoo | 28,586 | 0.128.0 (2026-12-13) | MIT | 2 | 2 | 3 | 3 | 3 | **13** |
| 4 | OpenHands (+ Agent SDK) | 95,811 | v1.55.0 (2026-12-18) | MIT (per GitHub) | 2 | 3 | 3 | 3 | 1 | **12** |
| 5 | Arize Phoenix | 12,715 | arize-phoenix 23.0.0 (2026-12-11, PyPI) | Elastic License 2.0 (source-available) | 2 | 3 | 3 | 1 | 3 | **12** |
| 6 | Comet Opik | 23,660 | 2.5.4 (2026-12-18) | Apache-2.0 | 2 | 3 | 3 | 3 | 1 | **12** |
| 7 | SkillsBench | 1,973 | v1.1 (2026-06-14) | Apache-2.0 | 3 | 1 | 2 | 3 | 2 | **11** |
| 8 | SWE-bench harness | 6,348 | swebench 5.0.2 (2026-08-18, PyPI) | MIT | 2 | 2 | 2 | 3 | 2 | **11** |
| 9 | Langfuse | 38,796 | v4.101.0 (2026-12-17) | MIT core + `ee/` dirs (open-core) | 2 | 3 | 3 | 2 | 1 | **11** |

Considered and excluded. These are not padding; each has a reason.
- **lm-evaluation-harness** (14,696 stars, MIT, v0.4.13 2026-08-31) and **HELM** (2,992 stars, Apache-2.0, v0.5.16 2026-04-30, older than 6 months): single-turn model benchmarking, with no agent sandbox and no per-task tools. Low domain fit [45].
- **Terminal-Bench**: its repo is now `harbor-framework/terminal-bench-1`, last pushed 2026-07-11. The harness lives on as Harbor [45].
- **Helicone** (Apache-2.0): an LLM gateway/proxy. The last GitHub release tag is v2025.08.21-1, though commits continue (latest 2026-12-11). Wrong layer for us [45].
- **Laminar** (Apache-2.0, v0.3.6 2026-12-13): Postgres + ClickHouse, OTel-native. Same lessons as Langfuse with less documentation [44][45].
- **Agenta** (MIT core + `ee/`, open-core [43]) and **MLflow GenAI** (Apache-2.0, 3.18.2 2026-12-17): prompt management or general MLOps. MLflow tracing claims native OTel GenAI semconv support [46], but the platform is far broader than we need.
- **Braintrust autoevals** (1,101 stars, MIT) is a scorer library. The Braintrust platform itself is a hosted commercial product, not open source (not re-verified this session) [45].

## Projects (one subsection each)

### 1. Inspect AI - https://github.com/UKGovernmentBEIS/inspect_ai
- **License / release / stars:** MIT; 0.3.298 on 2026-12-16; 3,568 stars [1][2]. Companion `inspect_evals` repo: 785 stars, MIT [45].
- **Architecture:** a Python library, not a server.
  - **Task and sandbox:** a Task (dataset + solver/agent + scorer) runs in the eval process. Tools hand work to a `SandboxEnvironment` (`exec`, `read_file`, `write_file`) [4]. Each sample gets its own sandbox instance. Built-in providers are `docker` and `local`; extensions cover k8s, Daytona, Modal, Proxmox, Vagrant and others [4]. The generated compose file uses `network_mode: none`, and writable host mounts are blocked by default [4].
  - **Storage:** logs go to a directory or `s3://`. The `.eval` binary format (zstd, deduplicated attachments) is about one-eighth the size of `.json` and reads samples incrementally [3].
  - **Trace data model:** `EvalLog` holds eval spec, plan, results, stats (token usage), status, and per-sample messages, an events transcript, and scores with edit history [3].
  - **Queue:** none. Concurrency is controlled by `max_samples` / `max_sandboxes` / `max_connections` [4].
- **Borrow:**
  - Use it as the engine: the `skill()` tool copies skill directories into the sandbox and lists them in the tool description [8].
  - Use `inspect_swe.claude_code(skills=..., version="x.y.z")` for a real agent with a pinned binary. Model calls are proxied to the host, so "model API keys stay on the host" [9][10].
  - Use `epochs` with `pass_at_k` / `at_least_k` / `mean` reducers and clustered stderr for spread [6].
  - Use offline re-scoring with `inspect score` [7] and the model-output cache keyed on model + messages + epoch + config + tools [5]. That cache gives cheap deterministic replays.
- **Do not copy:** the `local` sandbox provider. It "runs as the current user with no isolation" [4]. Do not treat default Docker as a security boundary either: Inspect itself warns that an escaped agent may gain root on the host and recommends gVisor or VMs for higher-risk evals [4]. Do not use the `inspect view` viewer as our product UI; it is a developer tool.
- **What breaks at 100x:** large JSON logs. `.json` becomes slow in the viewer above about 50 MB, which is why `.eval` became the default (v0.3.46) and later gained message deduplication and compression (v0.3.206) [3]. The lesson for us: never load a whole log into the API. Use header-only reads and per-sample reads (`read_eval_log(header_only=True)`, `read_eval_log_sample`) [3].

### 2. Harbor (Terminal-Bench harness) - https://github.com/harbor-framework/harbor
- **License / release / stars:** Apache-2.0; v0.29.0 on 2026-12-17; 8,186 stars. The repo moved from `laude-institute/harbor` [11].
- **Architecture:** "a framework for running any agent with any model on any task in any sandbox in parallel" [12].
  - **Concepts:** Task (instructions + sandbox + verifier), Dataset, Agent, Sandbox, Verifier (produces the reward), Trial (one attempt), Job (a collection of trials) [13].
  - **Skills:** each skill is a directory with a `SKILL.md` under `environment/skills/`, baked into the image. Job-provided skills can override bundled ones per trial [14].
  - **Trajectories:** stored as ATIF JSON (steps, tool calls, observations, metrics) [15].
  - **Replay:** optional record/replay of workspace file changes, with per-step diffs viewable after the sandbox is deleted [16].
- **Borrow:**
  - The Trial/Job vocabulary maps directly to our Run/Report.
  - The oracle-solution requirement: a task is invalid until its reference solution passes. SkillsBench also enforces "Oracle must pass before agent runs" [18].
  - Separate verifier sandbox: "the agent never touches the tests or the reward output" [17].
  - Delete stale reward files, drop symlinks out of artifacts, and run the agent as a non-root user that cannot modify root-owned grading files [17].
  - Semver for tasks: a patch bump reuses trials, a minor bump regrades, a major bump reruns [17]. This is a good model for our hold-out and task-change policy.
  - Workspace-diff replay is a direct model for our trace-diff UI [16].
- **Do not copy:** Hub, hosted jobs, relay servers and plugin registry [12]. That is platform surface we do not need. We are not a training-rollout engine.
- **What breaks at 100x:** reward hacking, not throughput. Agents tampered with graders, symlinked to reference solutions and hard-coded tested outputs. In one case, a local mount let the agent write the reward file (issue #3741) [17]. At our scale a single hacked verifier invalidates a published number. Treat these fixes as v1 requirements.

### 3. promptfoo - https://github.com/promptfoo/promptfoo
- **License / release / stars:** MIT; 0.128.0 on 2026-12-13; 28,586 stars [34]. OpenAI announced an agreement to acquire it on 2026-03-09 and stated the open-source project continues [37].
- **Architecture:**
  - CLI-first and local-first. Results live in a SQLite `promptfoo.db`, with large binaries in a `blobs/` directory [35].
  - The optional self-hosted Express server serves UI and API from one process [35].
  - The response cache is on disk, keyed by provider + prompt digest + config. It has a 14-day TTL, and each `--repeat` index uses a separate cache namespace [36].
- **Borrow:** make repeat-aware caching the default. "Each repeat index uses a separate cache namespace" [36] is exactly what we need so cached repeats do not fake low variance. Also borrow the CLI-first workflow with a single-file results store for local mode.
- **Do not copy:** in-memory job state. Self-hosted promptfoo "cannot be shared across replicas", jobs live in server memory (multiple replicas give "Job not found"), and the docs say self-hosting "is not recommended for production" [35].
- **What breaks at 100x:** horizontal scale. SQLite + in-process jobs pins you to `replicaCount: 1` [35]. Our equivalent: keep job state in Postgres (or the queue), never in API memory, from day one.

### 4. OpenHands + Software Agent SDK - https://github.com/OpenHands/OpenHands
- **License / release / stars:** MIT per the GitHub API (enterprise directories, if any, not checked); v1.55.0 on 2026-12-18; 95,811 stars [23]. SDK and benchmarks repos are MIT [25].
- **Architecture:**
  - Legacy V0 runtime: a Docker container runs an action-execution server, and the backend sends actions over REST and gets observations back [24]. Runtime images are built on a user base image with hash-based tags, so "Identical source code and Dockerfile always produce the same image" [24].
  - V1 SDK: event-sourced state with deterministic replay, immutable agent config, and separate sdk/tools/workspace/agent_server packages [25].
- **Borrow:**
  - Make traces an append-only event log. They measured a 0.20 ms median per-event persist, 4.1 ms full replay and 380 KB median per conversation on SWE-bench Verified traces, "negligible relative to LLM round-trip times" [25].
  - Use content-hash image tags for reproducibility [24].
  - Freeze agent config per run.
- **Do not copy:** the full app (web IDE, multi-user conversations, remote agent server). It is a product, not a harness.
- **What breaks at 100x:** two processes that must agree on state. In V0 the sandbox could crash while the agent continued, "leading to corrupted sessions". In a 15-day parallel rollout, V1 cut system-attributable errors from 78.0 to 30.0 per 1k conversations, and infrastructure errors from 69.8 to 0.0 per 1k [25]. Lesson: the worker owns run state, and sandbox death is a recorded, retryable outcome, never a silent corruption. Note that the paper has a minor internal inconsistency on max crash-recovery time (text says under 20 ms, a table shows 32.1 ms) [25].

### 5. Arize Phoenix - https://github.com/Arize-ai/phoenix
- **License / release / stars:** **Elastic License 2.0, source-available, not OSI** [30]; arize-phoenix 23.0.0 on 2026-12-11 (PyPI); 12,715 stars [30].
- **Architecture:**
  - One container serves the UI plus REST, GraphQL, MCP and OTLP ingestion (HTTP `/v1/traces` on 6006, gRPC on 4317) [31].
  - Spans are queued in-process and written in batches to SQLite (default) or Postgres 14+ via SQLAlchemy [31].
  - Scaling is horizontal: multiple instances share one Postgres; schema-per-team is possible [31].
- **Borrow:** the shape proves one process + one Postgres is a legitimate production deployment for trace volumes like ours. Also borrow in-process batching of writes and time- or count-based retention policies [33].
- **Do not copy:** the license, which is incompatible with our Apache-2.0 intent if we vendor code. Do not store large span payloads as JSONB rows either.
- **What breaks at 100x:** Postgres bloat from JSONB. A community thread reports a 291 GB database. The suggested cause is span attributes stored as JSONB being moved to TOAST tables, and retention deletes not reclaiming space until VACUUM [32]. Arize's own docs point to a different OLAP store for workloads beyond SQLite/Postgres [31]. Lesson: keep trace bodies out of Postgres (S3 `.eval`), and keep Postgres rows small and indexed.

### 6. Comet Opik - https://github.com/comet-ml/opik
- **License / release / stars:** Apache-2.0; 2.5.4 on 2026-12-18; 23,660 stars [38].
- **Architecture:**
  - Java/Dropwizard API, React SPA behind Nginx, and a Python (Flask) backend for evaluator code with Redis Queue [39].
  - Stores: ClickHouse (traces, spans, scores, experiment items), MySQL (workspaces, prompts, datasets), Redis (cache, locks, rate limits, streams, RQ), MinIO/S3 (attachments, artifacts), plus Zookeeper for ClickHouse replication on Kubernetes [39].
- **Borrow:** the clean "what stores what" table in their docs is a format worth copying into our `architecture.md`. Their two evaluator-execution strategies also make a good ADR template [39].
- **Do not copy:** six stateful services. That is about six things to patch, back up and monitor for a team of one.
- **What breaks at 100x:** running user code in the API's process. Their default `process` strategy "is not a security boundary". The `docker` strategy (non-root, no network, memory limit) exists for when users must not reach backend credentials [39]. Lesson: our skill code and any custom checks always run in the sandbox, never in the worker process, even at 1x.

### 7. SkillsBench - https://github.com/benchflow-ai/skillsbench
- **License / release / stars:** Apache-2.0; v1.1 on 2026-06-14; 1,973 stars [18]. Paper: arXiv 2602.12670 (NeurIPS 2026 poster) [19].
- **Architecture:**
  - Each task is a package: `task.md`, `environment/` (Dockerfile + `skills/`), `oracle/solve.sh` and `verifier/` (`test.sh`, `test_outputs.py`), run by the BenchFlow CLI with a `--skill-mode with-skill` flag [18].
  - The paper describes three conditions (no skills, curated, self-generated) Paper v4 runs on BenchFlow; Harbor appears only in its references [19]. The current README also names BenchFlow [18].
- **Borrow:** the three-condition design (our baseline/skill arms plus a "self-generated" control) and per-domain deltas. Paper v4 (Sections 5.1.1 and 5.1.3 checked verbatim on 2026-12-18; appendices not checked) reports curated skills at +16.6 pp on average (33.9% to 50.5%; per-configuration range +4.1 to +25.7 pp), "13 of 87 tasks show negative Skills deltas", and self-generated skills below the no-skill baseline on all three configurations tested (-8.1 to -11.5 pp) [19]. An earlier search-summary figure of "16 of 84" did not match v4 and was replaced. Negative deltas are exactly what our reports must show.
- **Do not copy:** curated skills written against the same tasks they are scored on. A later paper (arXiv 2604.04323) argues SkillsBench's curated skills overfit their tasks and that gains shrink in more realistic settings [20]. Lesson: author skills and tasks separately and keep a hold-out set.
- **What breaks at 100x:** credibility, not infrastructure. Task and trajectory counts differ between versions (86 tasks / 7,308 trajectories vs 84 / 7,326) [19]. Every published number must therefore carry a dataset version. That is our run-registry rule.

### 8. SWE-bench harness - https://github.com/SWE-bench/SWE-bench
- **License / release / stars:** MIT; swebench 5.0.2 on 2026-08-18; 6,348 stars [22].
- **Architecture:**
  - A three-layer Docker image hierarchy: base (language) -> environment (repo deps) -> instance (task) [21].
  - Results are cached per `run_id` + `instance_id` under `logs/evaluation/<run_id>/` [21].
  - Cloud options: Modal, or `sb-cli` on AWS [21].
- **Borrow:** layered images, so the hundreds of CASTLE-style tasks share one base and per-task layers stay small. Also borrow the `run_id` directory convention for logs.
- **Do not copy:** its cache key. "The cache does not consider the prediction diff content", so the same `run_id` with a changed patch returns a stale result [21]. Our cache keys must include the content hashes of skill, task, config and harness.
- **What breaks at 100x:** disk. Per their docs, a run needs about 100-120 GB at the default `env` cache level and about 2,000 GB at `instance` level, plus 16 GB RAM and 8+ cores recommended. Workers above `min(0.75 * cpu_count, 24)` cause contention [21]. Expect image storage, not compute, to be our first sandbox bottleneck.

### 9. Langfuse - https://github.com/langfuse/langfuse
- **License / release / stars:** MIT outside `ee/` directories (open-core). The license copyright line now reads ClickHouse, Inc., consistent with its "Langfuse joins ClickHouse" announcement. v4.101.0 on 2026-12-17; 38,796 stars [26][29].
- **Architecture:**
  - Web (UI + API) and Worker containers [27].
  - Postgres for transactional data; ClickHouse for traces, observations and scores; Redis/Valkey for queue and cache; S3 for raw events and attachments [27].
  - Ingestion writes events to S3, puts only a reference on Redis, and the worker writes to ClickHouse. "High spikes in request load do not lead to timeouts" [27].
- **Borrow:**
  - The *pattern* of accepting fast and processing later. Persist the raw artifact first (for us, the `.eval` file in S3), then index asynchronously. This also gives replay after errors [28].
  - The ordering-key lesson: pick the partition key (for us `suite_id, created_at`) carefully, because changing it later means a full rewrite [28].
- **Do not copy:** ClickHouse + Redis + S3 + worker at 1x. Langfuse adopted it at "tens of thousands of events per minute" [28]. We expect orders of magnitude less.
- **What breaks at 100x:** a single Postgres doing both ingestion and analytics. In v2, spiky batch traffic pushed ingestion latency "up to 50 seconds". Prompt-retrieval p95 hit "7 seconds" under ingestion load, and events were lost with HTTP 500s [28]. Redis then hit "network capacity limitations on AWS ElastiCache, even with a very large instance", which is why raw events moved to S3 [28]. ClickHouse brought its own problems: updates had to become inserts with `ReplacingMergeTree`, and eventual deduplication caused visible duplicates on short-window dashboards [28]. The revisit trigger for us is when Postgres analytical queries on run/score tables exceed a measured p95 budget, not before.

## Trace schema standards
- **OpenTelemetry GenAI semantic conventions.**
  - Status: Development, not Stable [42]. The conventions moved out of the core semconv repo into `open-telemetry/semantic-conventions-genai`, and the old pages say "no longer maintained in this repository" [40][41].
  - Coverage: client inference, embeddings, execute-tool, invoke-agent, plan and retrieval operations, MCP, and a GenAI evaluation-result event [42].
  - Content capture (prompts/outputs) must be opt-in via `OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT`, default `NO_CONTENT` [42].
  - Verdict: use it for *service telemetry* (worker spans for model calls, token counts, latency) exported to Grafana/Sentry, and pin the semconv version in code. Do not make it our storage schema while names can still change.
- **Inspect `.eval` log.**
  - Format version 2, with status, eval spec, plan, results, stats, per-sample messages/events/scores with edit history. It is compressed, stored on S3, readable per sample, and re-scorable offline [3][7].
  - Caveat: logs can contain `NaN`/`Inf`, so a browser or Node reader needs a JSON5 parser [3].
  - Verdict: **adopt as the system of record for traces**. It is produced for free if Inspect is the engine and satisfies "recorded traces re-scorable offline".
- **Harbor ATIF.** A JSON trajectory schema (agent, ordered steps, tool calls with `tool_call_id`, observations, per-step and final metrics). Harbor accepts v1.0-v1.8, and its docs say ATIF v2.0 launched 2026-12-18 with a phased migration [15]. Verdict: a candidate *export* format for interop with Harbor-based benchmarks. Not a primary store: it is moving fast this month.
- **Recommendation for the ADR:** `.eval` in S3 is canonical. Postgres holds a small denormalized index (run, sample, arm, model, score, tokens, cost, log URI). OTel GenAI is used for live ops telemetry. Optionally export ATIF later.

## Mix and match: component -> borrowed pattern -> source
| Our component | Borrowed pattern | Source |
|---|---|---|
| Skill import/parse | Skill = directory with `SKILL.md`; copy into sandbox and enumerate in the tool description | Inspect `skill()` [8], Harbor skills [14] |
| Task definition | instruction + environment + verifier + **oracle solution that must pass first**; task semver (patch/minor/major) | Harbor [13][17], SkillsBench [18] |
| Agent loop | Inspect solver; real agents via `inspect_swe` with a pinned binary version | Inspect [4], inspect_swe [9][10] |
| Provider layer / keys | Model calls proxied out of the sandbox to the host; keys never inside | inspect_swe [9] |
| Sandbox | Per-sample container, `network_mode: none`, no writable host mounts, CPU/mem limits; gVisor/VM for hostile skills | Inspect [4] |
| Sandbox images | base -> env -> task layers; content-hash tags | SWE-bench [21], OpenHands [24] |
| Scorer | Deterministic verifier in a **separate sandbox**; non-root agent user; delete stale reward files | Harbor [17] |
| Repeats and spread | `epochs` + `pass_at_k`/`mean` reducers + clustered stderr | Inspect [6] |
| Cache / cassettes | Cache key = model + messages + epoch + config + tools; repeat-scoped namespaces | Inspect [5], promptfoo [36] |
| Trace store | `.eval` files in S3 as system of record; header-only and per-sample reads | Inspect [3] |
| Run state | Append-only event log; worker owns state; sandbox death = recorded outcome | OpenHands SDK [25] |
| Ingestion | Persist the artifact first, index async | Langfuse [27][28] |
| Results DB | One Postgres, small rows, retention policy; no JSONB blobs | Phoenix [31][32][33] |
| Trace replay / diff UI | Per-step workspace snapshots and diffs | Harbor record & replay [16] |
| Ops telemetry | OTel GenAI spans, content capture off by default, pinned semconv version | OTel GenAI [42] |
| Docs | "What stores what" table in `architecture.md` | Opik [39] |

## Anti-patterns to avoid
1. **Observability-platform stack at 1x.** ClickHouse + Redis + S3 + Kafka/RabbitMQ + Zookeeper (Langfuse/Opik/Laminar) solves tens of thousands of events per minute [28][39]. Revisit only on a measured Postgres p95 breach.
2. **Trace bodies in Postgres JSONB.** This leads to TOAST bloat and VACUUM pain (291 GB report) [32].
3. **Job state in API memory.** It blocks a second replica (promptfoo) [35].
4. **Running untrusted code in the worker process** "for speed" [39], or using a no-isolation local sandbox [4].
5. **Agent-visible tests or reward files.** This invites tampering, symlink tricks and hard-coded outputs [17].
6. **Cache keys that ignore content.** SWE-bench `run_id` returns stale results for a changed patch [21]. Include skill, task, config and harness hashes.
7. **Skills tuned on the evaluation tasks.** This is the critique leveled at SkillsBench [20]. Keep authoring and scoring sets separate, and keep a hold-out set.
8. **Adopting a Development-status schema as storage** (OTel GenAI) or a format mid-migration (ATIF v1 to v2) [15][42].
9. **Two processes owning one run's state** without a single source of truth (OpenHands V0) [25].
10. **Vendoring source-available code** (Phoenix ELv2) into an Apache-2.0 project [30].

## Glossary
- **Harness:** code that runs a model or agent on tasks and records results.
- **Sandbox:** an isolated environment (container or VM) where agent tool calls execute.
- **Verifier / scorer:** code that turns the agent's output into a score or reward.
- **Oracle solution:** a reference solution used to prove a task is solvable and its verifier correct.
- **Epoch / repeat:** running the same sample multiple times to measure variance.
- **pass@k:** the probability that at least one of k attempts passes.
- **Reward hacking:** getting a high score without doing the intended task.
- **OLAP:** analytical, column-oriented databases optimized for scans and aggregates (for example ClickHouse).
- **TOAST:** Postgres's out-of-line storage for large column values.
- **Event sourcing:** storing state as an append-only list of events and rebuilding views from it.
- **Semantic conventions:** OpenTelemetry's standard attribute names for a domain.
- **ATIF:** Harbor's Agent Trajectory Interchange Format.
- **Open-core / source-available:** OSI core plus proprietary directories / a license that allows reading but restricts use (not OSI).

## Confidence / what I could not verify
- **High:** stars, licenses and release dates (GitHub API and PyPI, 2026-12-18), Inspect, Harbor and Langfuse architecture (official docs, fetched today).
- **Medium:** SkillsBench headline numbers were later checked against paper v4 Sections 5.1.1 and 5.1.3; the overfitting critique [20] comes from a search summary only. The harness is BenchFlow per both the paper and the README [18][19]. The Phoenix 291 GB bloat case is a single community thread with an unconfirmed root cause [32].
- **Not verified:** whether the OpenHands repo has non-MIT enterprise directories; the exact OTel GenAI attribute list and the date of the repo split (the GitHub API rate-limited me); the Braintrust platform license; the Langfuse acquisition terms (only the LICENSE copyright and announcement title were seen); promptfoo's license post-acquisition beyond the current GitHub `MIT` label [34][37].
- Harbor's ATIF page says v2.0 "launched on December 18, 2026", the same day as this note. Treat it as very fresh and re-check before any ADR.
- Star counts drift daily. Re-pull before publishing any comparison.

## Sources (numbered: title, URL, accessed 2026-12-18)
1. GitHub API, UKGovernmentBEIS/inspect_ai, https://api.github.com/repos/UKGovernmentBEIS/inspect_ai
2. Inspect AI releases (0.3.298) and PyPI inspect-ai, https://github.com/UKGovernmentBEIS/inspect_ai/releases ; https://pypi.org/pypi/inspect-ai/json
3. Inspect, Eval Logs, https://inspect.aisi.org.uk/eval-logs.html
4. Inspect, Sandboxing, https://inspect.aisi.org.uk/sandboxing.html
5. Inspect, Caching, https://inspect.aisi.org.uk/caching.html
6. Inspect, Metrics (Reducing Epochs, Clustered Stderr), https://inspect.aisi.org.uk/metrics.html
7. Inspect, Scorers, https://inspect.aisi.org.uk/scorers.html
8. Inspect, Standard Tools (skill), https://inspect.aisi.org.uk/tools-standard.html
9. inspect_swe docs, https://meridianlabs-ai.github.io/inspect_swe/
10. inspect_swe, Claude Code agent, https://meridianlabs-ai.github.io/inspect_swe/claude_code.html
11. GitHub API, harbor-framework/harbor (repo and releases), https://api.github.com/repos/harbor-framework/harbor
12. Harbor docs home, https://docs.harborframework.com/
13. Harbor, Core concepts, https://docs.harborframework.com/core-concepts/index.md
14. Harbor, Skills (tasks), https://docs.harborframework.com/tasks/skills.md
15. Harbor, ATIF, https://docs.harborframework.com/agents/atif.md
16. Harbor, Record & Replay, https://docs.harborframework.com/jobs/record-and-replay.md
17. Harbor, Cracking down on reward hacking, https://docs.harborframework.com/news/reward-hacking.md
18. SkillsBench repository README, https://github.com/benchflow-ai/skillsbench
19. SkillsBench: Benchmarking How Well Agent Skills Work Across Diverse Tasks, arXiv 2602.12670, https://arxiv.org/abs/2602.12670 ; NeurIPS poster https://neurips.cc/virtual/2026/poster/139353
20. arXiv 2604.04323 (critique of SkillsBench curated skills; seen via search summary), https://arxiv.org/abs/2604.04323
21. SWE-bench, Harness reference, https://www.swebench.com/SWE-bench/reference/harness/
22. GitHub API SWE-bench/SWE-bench and PyPI swebench, https://api.github.com/repos/SWE-bench/SWE-bench ; https://pypi.org/pypi/swebench/json
23. GitHub API, OpenHands/OpenHands (repo and releases), https://api.github.com/repos/OpenHands/OpenHands
24. OpenHands, Runtime architecture (legacy docs), https://docs.openhands.dev/openhands/usage/architecture/runtime
25. The OpenHands Software Agent SDK, arXiv 2511.03690v2, https://arxiv.org/html/2511.03690v2
26. Langfuse LICENSE and GitHub API, https://raw.githubusercontent.com/langfuse/langfuse/main/LICENSE ; https://api.github.com/repos/langfuse/langfuse
27. Langfuse, Self-hosting overview, https://langfuse.com/self-hosting
28. Langfuse, From Zero to Scale: Langfuse's Infrastructure Evolution (2024-12-17), https://langfuse.com/blog/2024-12-langfuse-v3-infrastructure-evolution
29. Langfuse joins ClickHouse (title seen in search, not read), https://langfuse.com/blog/announcing-acquisition
30. Phoenix LICENSE (ELv2), GitHub API and PyPI arize-phoenix, https://raw.githubusercontent.com/Arize-ai/phoenix/main/LICENSE ; https://pypi.org/pypi/arize-phoenix/json
31. Phoenix, Self-hosting architecture, https://arize.com/docs/phoenix/self-hosting/architecture
32. Arize community, Phoenix self-hosted PostgreSQL storage bloat and VACUUM issues, https://community.arize.com/x/phoenix-support/331ckuzpop3o/phoenix-self-hosted-postgresql-storage-bloat-and-v
33. Phoenix, Data retention, https://arize.com/docs/phoenix/settings/data-retention
34. GitHub API, promptfoo/promptfoo (repo and releases), https://api.github.com/repos/promptfoo/promptfoo
35. promptfoo, Self-hosting, https://www.promptfoo.dev/docs/usage/self-hosting/
36. promptfoo, Caching, https://www.promptfoo.dev/docs/configuration/caching/
37. OpenAI to acquire Promptfoo (2026-03-09), https://openai.com/index/openai-to-acquire-promptfoo/
38. GitHub API, comet-ml/opik (repo, releases, LICENSE), https://api.github.com/repos/comet-ml/opik
39. Opik, Self-hosted architecture, https://www.comet.com/docs/opik/self-host/architecture
40. OpenTelemetry, Moved: Generative AI semantic conventions, https://opentelemetry.io/docs/specs/semconv/gen-ai/
41. open-telemetry/semantic-conventions-genai repository, https://github.com/open-telemetry/semantic-conventions-genai
42. semantic-conventions-genai docs README (Status: Development; content capture opt-in), https://raw.githubusercontent.com/open-telemetry/semantic-conventions-genai/main/docs/README.md
43. Agenta LICENSE (MIT outside ee/ and web/website/), https://raw.githubusercontent.com/Agenta-AI/agenta/main/LICENSE
44. Laminar repository README, https://github.com/lmnr-ai/lmnr
45. GitHub API for excluded/companion repos (EleutherAI/lm-evaluation-harness, stanford-crfm/helm, Helicone/helicone, Agenta-AI/agenta, lmnr-ai/lmnr, braintrustdata/autoevals, UKGovernmentBEIS/inspect_evals, laude-institute/terminal-bench), https://api.github.com/repos/{owner}/{repo}
46. MLflow, Tracing docs, https://mlflow.org/docs/latest/genai/tracing/ ; PyPI mlflow https://pypi.org/pypi/mlflow/json
