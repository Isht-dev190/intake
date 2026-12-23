# Research: Buy vs build - managed services and building blocks
Date: 2026-12-18 | Feeds: ADRs (queue, hosting, DB, auth, observability) | Status: research note

All prices are USD, list prices as shown on vendor pages on 2026-12-18, US East (N. Virginia) unless stated. Prices change; re-check before any ADR is accepted. Every computed cost is labelled **estimate** and shows its inputs. 730 hours/month is used throughout.

## Question

For each supporting concern (auth, queues/workflows, secrets, monitoring, LLM observability, notifications, flags, analytics, demo hosting, database): which established service should a one-person, tens-of-dollars-per-month project buy, what does it cost at 1x, what is the exit path, and what changes at 100x? Which parts must we build ourselves because they are the product?

Assumed 1x workload (assumption, not measured): one admin; ~300 eval jobs/month of ~10 minutes each; public demo ~10k page views/month, read-only, serving recorded runs. 100x = ~30,000 jobs/month and ~1M page views/month.

## Bottom line (5-10 lines)

1. **Do not build app auth in v1.** The demo is read-only and static; the only "admin action" is starting a run, which can be a CLI or GitHub Actions call authenticated by AWS IAM. Adding Cognito/Clerk now is over-scoping. Revisit when a web admin UI or user accounts appear.
2. **Durable workflow: AWS Step Functions (Standard) + ECS Fargate `runTask.sync`**, one execution per run, execution name = run ID (names are unique per account/Region, which gives idempotency for free) [15][16]. ~$0 at 1x (4,000 free transitions/month [14]). SQS + DLQ is the runner-up. Temporal is the industry heavyweight but overkill here.
3. **Demo hosting: Next.js static export on S3 + CloudFront Free flat-rate plan ($0, 1M requests, 100 GB) [60].** Anything with an always-on ALB costs ~$37/month (estimate below) before doing any work. App Runner is closed to new customers since 2026-04-30 [64].
4. **Database: Aurora Serverless v2 with min 0 ACU** (pays $0 compute while idle, ~15 s resume [77]) or **Neon Free** ($0, scale to zero [78]). RDS db.t4g.micro is ~$12/month + storage, always on. Caution: a Postgres-polling queue keeps Aurora/Neon awake, so the queue choice and DB choice are coupled.
5. **Observability: Sentry Developer (free) + Grafana Cloud Free + UptimeRobot Free.** All $0 at 1x [31][32][36].
6. **LLM observability: buy nothing in v1.** Inspect eval logs already record model calls, token usage, scores and an event transcript [46]. Langfuse/Phoenix would duplicate them, and the trace viewer is our product, not a side tool.
7. **Secrets: SSM Parameter Store standard (free) for config, Secrets Manager ($0.40/secret/month) only for model keys and the Slack webhook [26][27]; validate with pydantic-settings, which reads both natively [30].**
8. Estimated fixed total at 1x: **~$3-15/month** excluding model-API spend and a domain (breakdown in the stack table). Biggest hidden-cost traps: ALB, NAT gateway ($32.85/month), and public IPv4 ($3.65/address/month) [70][71].

## Per concern (1-10): options table, recommendation at 1x, what changes at 100x

### 1. Auth (admin only in v1)

| Option | Free tier / price | Lock-in | Notes |
|---|---|---|---|
| Amazon Cognito (Essentials/Lite) | 10,000 MAU/month free, does not expire; Essentials $0.015/MAU after; Plus has no free tier [1] | Medium (user pool export is limited; unverified) | AWS-native; pairs with ALB `authenticate-cognito` [7] and API Gateway JWT authorizers |
| Clerk | 50,000 monthly *retained* users per app free; Pro $25/month [2] | Medium-high (hosted UI and SDKs) | Best Next.js developer experience; Python side only verifies JWTs |
| Auth0 | 25,000 MAU free; B2C Essentials from $35/month [3] | Medium | Long-established enterprise name |
| WorkOS AuthKit | Free up to 1M MAU; $2,500 per extra 1M [4] | Medium | Generous free tier; B2B-oriented (SSO/SCIM) |
| Better Auth / Auth.js | Self-hosted library, $0. Auth.js maintenance moved to the Better Auth team (Sept 2025) [9]; Better Auth announced joining Vercel [8] | Low (your DB) | TypeScript only [8]; you own sessions, password storage and bugs. License not stated on fetched page (unverified) |
| Supabase Auth | 50,000 MAU on Free; projects pause after 1 week inactivity [10] | High if you also adopt Supabase DB | Only sensible if Supabase is the DB |
| No app auth: Cloudflare Access | Free up to 50 users; $7/user/month after [5] | Low | Puts an SSO gate in front of a URL; DNS/tunnel setup details unverified |
| No app auth: ALB OIDC | ALB itself ~$16.43/month + LCU [70]; HTTPS listener required; passes signed `x-amzn-oidc-data` JWT to targets [7] | Low | Paying for an ALB just to gate one admin is poor value |
| No app auth: Tailscale | Personal plan free, up to 6 users, described as non-commercial [6] | Low | Admin UI only reachable on the tailnet |

**Recommendation at 1x (blunt):** adding a user-auth provider in v1 is over-scoping. There is one admin and no admin web UI is required. Trigger runs with a CLI (`aws stepfunctions start-execution`) using IAM Identity Center short-lived credentials, or a GitHub Actions `workflow_dispatch` job that assumes an IAM role via GitHub OIDC (GitHub OIDC pattern: see the engineering-practices note, source 53). That *is* auth, done with IAM, and it keeps a single identity system. If a web admin page is wanted before accounts exist, put it behind Cloudflare Access (free) rather than writing login code.
**At 100x / with user accounts:** Cognito Essentials if staying AWS-native (100 users or 10,000 users are both free [1]); Clerk or WorkOS if the Next.js experience matters more. Never write password handling ourselves.

### 2. Durable workflows / queues (minutes-long LLM eval jobs)

Requirements: jobs of minutes to tens of minutes; retries with backoff; idempotency key; dead-letter handling; per-run spend cap; no always-on cost.

| Option | Price | Fit for long jobs | Ops burden | Lock-in |
|---|---|---|---|---|
| **Step Functions Standard** | $0.000025/transition; 4,000 free/month, does not expire [14] | Up to 1 year per execution; `ecs:runTask.sync` waits for a Fargate task to finish [15][16]; history kept 90 days; 25,000-event history cap [15] | None (serverless) | High (ASL JSON), but small surface |
| SQS standard + DLQ | 1M requests/month free [11]; $0.40/M after (2016 base rate, now tiered) [12] | Visibility timeout max 12 h from first receive; must heartbeat with `ChangeMessageVisibility`; at-least-once delivery, so duplicates are possible [13] | Needs a consumer process (always-on poller or trigger) | Low (simple API) |
| Lambda (incl. new durable functions) | 1M requests + 400,000 GB-s free [67] | 30-minute max timeout; durable functions quota table exists [68]; pricing of durable functions not researched (unverified) | None | Medium |
| Temporal Cloud / self-host | Cloud: $0 base pay-as-you-go, $50/M actions, $150 credits for 90 days then $5/month credit [17]; self-host free [17] | Excellent (designed for this) | Cloud: low; self-host: high (server + DB) | Medium (SDK model) |
| Inngest | Free 50k executions/month, 5 concurrent steps; Pro $99/month [18] | Good | Low (SaaS) or self-host [18] | Medium |
| Hatchet | Free with card: 1M task runs/month; no card: 2,000 runs/day [19]; MIT, Postgres required, RabbitMQ optional [19][20] | Good | Lite single image for low-throughput prod [20] | Low-medium |
| DBOS Transact | Library MIT, free; checkpoints workflows in Postgres; queues with dedup, rate limits; `SetWorkflowID` idempotency [22]. Hosted Conductor Pro $99/month [21] | Good | Low (just Postgres) | Low |
| procrastinate / PgQueuer | MIT, Postgres-only [23][24]; PgQueuer uses LISTEN/NOTIFY + `FOR UPDATE SKIP LOCKED` [24] | OK; retries are DIY-ish [24] | Low | Low |
| Celery/RQ + Redis | Redis cost (ElastiCache not priced here) | Redis broker redelivers tasks not acked within visibility timeout (default 1 h); long ETA/retry tasks can loop [25] | Medium | Low |

**Recommendation at 1x:** Step Functions Standard orchestrating one ECS Fargate task per run (`runTask.sync`), with `Retry` (exponential backoff) and `Catch` → mark run failed in Postgres + Slack alert. Idempotency: execution name = run ID (unique per account/Region [15]) plus a unique constraint on `run_id` in Postgres. Spend caps stay in worker code.
- **Estimate (1x):** 300 runs × ~10 transitions = 3,000 transitions < 4,000 free → **$0**. Fargate per job (ARM, 1 vCPU, 2 GB, 10 min): (0.0324 + 2 × 0.00356) / 6 = **$0.0066/job** [66] → 300 jobs ≈ **$1.98/month**.
- Why not SQS first: it needs a consumer that is always running (cost) or extra glue (EventBridge Pipes, not researched), and the 12-hour visibility cap plus heartbeat logic is code we would own. Why not a Postgres queue: it polls the DB and would keep a scale-to-zero DB awake (see section 10).
- Strong alternative if code-first is preferred: **DBOS** (MIT, decorators on Python functions, Postgres only). Smaller ecosystem than Step Functions or Temporal (unverified; no adoption data gathered).
**At 100x:** 30,000 runs × 10 transitions = 300,000 − 4,000 free = 296,000 × $0.000025 = **$7.40/month (estimate)**; Fargate ≈ 30,000 × $0.0066 = **$198/month (estimate)**. Add SQS in front as a buffer to rate-limit calls to model APIs, and Distributed Map (up to 10,000 parallel child executions [15]) for fan-out. Temporal Cloud becomes worth evaluating if workflows become complex multi-step agent loops.

### 3. Secrets and config

| Option | Price | Notes |
|---|---|---|
| SSM Parameter Store (standard) | Storage free; standard-throughput API calls free; advanced params $0.05/month; higher throughput $0.05/10k calls [26] | Good for non-secret config and low-value secrets (SecureString) |
| AWS Secrets Manager | $0.40/secret/month + $0.05 per 10,000 API calls [27] | Rotation and audit; use for model provider keys, Slack webhook URL |
| Doppler | Developer free: 3 users, 10 projects, 4 environments; Team $21/user/month [28] (page also shows a conflicting 25-user figure) | Extra vendor holding production secrets |
| Infisical | Free: 5 identities, 3 environments; Pro $23/identity/month; core MIT, self-hostable [29] | Same objection; good if multi-cloud |
| pydantic-settings | Library, free. Validates env vars and `.env`; has native `AWSSecretsManagerSettingsSource` and Parameter Store source [30] | The validation layer regardless of store |

**Recommendation at 1x:** SSM standard parameters for config (free); Secrets Manager for ~3 secrets (model key A, model key B, Slack webhook) = 3 × $0.40 = **$1.20/month (estimate)**; pydantic-settings for startup validation. Doppler/Infisical add a third party for no gain on a single cloud.
**At 100x:** unchanged; add rotation and per-environment secrets. Cost scales with secret count, not traffic.

### 4. Error tracking and monitoring

| Option | Free tier | Paid | Notes |
|---|---|---|---|
| Sentry | Developer: 1 user, 5,000 errors, 5M spans, 50 replays, 1 cron monitor, 1 uptime monitor, 5 GB logs, 30-day lookback [31] | Team $29/month (50k errors, unlimited users, 90-day lookback) [31] | Python and Next.js SDKs; Seer AI fixes not on Developer [31] |
| Grafana Cloud | Free: 10k active metric series, 50 GB logs, 50 GB traces, 50 GB profiles, 14-day retention, 3 users, 100k synthetic API checks [32] | Pro $19/month platform fee + usage [32] | OTLP-native; dashboards as code |
| Amazon Managed Grafana | 90-day trial, 5 users | $9/editor/month, $5/viewer/month; workspace needs at least one editor licence [33] | Only Grafana UI; data stores billed separately |
| Self-hosted Grafana (+Prometheus/Loki) | $0 software | Compute + storage + your time | Another always-on box to patch; poor fit for a team of one |
| CloudWatch | 10 custom metrics, 10 alarms, 5 GB logs, 3 dashboards free; logs $0.50/GB; custom metric $0.30/month [34] | | Already there; good for AWS-service alarms |
| ADOT / OTel Collector | Software free; AWS now recommends CloudWatch agent or any OTel Collector exporting to CloudWatch OTLP endpoints [39] | | Use upstream OTel SDK + Grafana Cloud OTLP; ADOT optional |

Uptime and status page:

| Option | Free tier | Paid |
|---|---|---|
| UptimeRobot | 50 monitors, 5-minute interval, commercial use allowed, 1 basic status page [36] | Solo $9-10/month [36] |
| Better Stack | 10 monitors+heartbeats, 1 status page, 3 GB logs/3 days [37] | Add-ons from $4/member/month [37] |
| Checkly | 10,000 API runs, 1,000 browser runs, 10 uptime monitors, 1 status page; hard cap [38] | Starter $24/month [38] |
| CloudWatch Synthetics | 100 canary runs/month free [34]; $0.0012/run at 2020 launch (current rate unverified) [35] | 1 canary every 5 min = 8,640 runs ≈ $10.25/month at the 2020 rate (estimate) |
| Sentry uptime | 1 monitor on Developer [31] | $1/extra monitor [31] |

**Recommendation at 1x:** Sentry Developer (errors + traces, both apps), Grafana Cloud Free (metrics/logs/traces via OTel, dashboards as code), CloudWatch alarms for AWS-native signals (Step Functions failures, budget), UptimeRobot Free for uptime + public status page. **$0.** Sentry Developer allows only 1 user; fine for a team of one.
**At 100x:** Sentry Team ($29) once error volume or a second reviewer needs access; Grafana Pro ($19 + usage) for 13-month metric retention [32]. Avoid Amazon Managed Grafana unless keeping everything inside AWS IAM becomes a requirement.

### 5. LLM-specific observability

| Option | Free tier / cost | What it adds over Inspect logs |
|---|---|---|
| Inspect AI eval logs (already in the stack) | Free; `.eval` format default, ~1/8 the size of JSON; can write to S3; `inspect view` viewer [46] | Baseline: per-sample input/output/target/score, token stats, events transcript, model API details (first calls by default, all with `--log-model-api`), provider request IDs [46] |
| Langfuse | Cloud Hobby: 50k units/month, 30 days, 2 users; Core $29/month [40]. Self-host needs Postgres + ClickHouse + Redis/Valkey + S3 + 2 app containers [41] | Prompt management, live production tracing, cost dashboards. Duplicates what Inspect records for evals |
| Sentry AI agent monitoring | Agent runs, tool calls, token usage, costs, conversation replay [42]; Anthropic integration records prompts/outputs by default, configurable [43]. Plan availability not stated on page (unverified) | Ties LLM errors to app errors; useful for the worker's own failures |
| Arize Phoenix | Self-host single container, SQLite or Postgres [44]; Elastic License 2.0 (not OSI open source) [45] | OTel/OpenInference tracing, evaluators, experiments; overlaps heavily with Inspect |
| Grafana Cloud Agent Observability | 30k generations/month in Free tier [32] | Not evaluated in depth (unverified what it captures) |

**Recommendation at 1x (blunt):** none. Inspect logs *are* the traces, and turning them into a comparison and trace-diff UI is the product (see "Build ourselves"). Adding Langfuse means a second, divergent copy of the same data and, if self-hosted, a ClickHouse cluster bigger than the app. Use Sentry only for worker exceptions; if the Anthropic integration is enabled, turn prompt capture **off**, because prompts contain untrusted skill content and audited code that we do not want in a third-party error tool.
**At 100x:** if a live, multi-user product appears (not v1 scope), Langfuse Cloud for production traffic tracing becomes reasonable. For evals, still Inspect.

### 6. Notifications

| Option | Cost | Notes |
|---|---|---|
| Slack incoming webhook | Free (Slack app required to create it) | One URL per channel; cannot delete messages; no thread replies by default [47]. The URL is a secret |
| Slack app + `chat.postMessage` | Free | Needed for threads, edits, interactivity [47] |
| Teams Workflows (Power Automate) webhook | Included with Microsoft 365 (plan cost not researched) | Office 365 connectors (old incoming webhooks) were scheduled to be disabled 18-22 May 2026 [48][49]; final status after May not confirmed (unverified) |
| Amazon SES | $0.10 per 1,000 emails [50] | Domain verification and deliverability setup |
| Resend | Free 3,000 emails/month, 100/day; Pro $20/month [51] | Simpler developer experience |

**Recommendation at 1x:** Slack incoming webhook to one `#runs` channel, posted from the Step Functions `Catch`/success path via a tiny Lambda or from the worker. **$0.** Choose Slack over Teams: the Teams webhook mechanism was just migrated by Microsoft, which is churn we do not need. No email in v1.
**At 100x:** Slack app with threads per run; SES for user-facing email if accounts exist.

### 7. Feature flags and kill switches

| Option | Cost | Notes |
|---|---|---|
| SSM parameter / Postgres row read at job start | $0 [26] | Simplest real kill switch: `runs_enabled=false` stops new runs |
| AWS AppConfig | $0.0000002 per config request + $0.0008 per config received [26] | Validators, staged rollout, auto-rollback on alarm; ~$0.01/month at 1x (estimate: 300 job starts × both charges) |
| OpenFeature + flagd | Free, self-run; no UI; flags from files/HTTP/K8s CRDs [54]; license not stated on page (unverified) | Vendor-neutral API; nice to show, no need yet |
| Unleash | OSS self-host: 1 project, 2 environments [52]; Cloud $75/seat/month, no free cloud plan [52] | Too expensive for one person on cloud |
| GrowthBook | Cloud Starter free: 3 users, unlimited flags [53] | Strong for experiments; overkill |
| PostHog flags | 1M flag requests/month free [55] | Only if PostHog is also the analytics tool |

**Recommendation at 1x:** a kill switch and spend caps as SSM parameters, read and validated by pydantic-settings at job start; enforce caps in code. Optionally use AppConfig instead, at ~$0.01/month (estimate), if staged rollout with alarm rollback is needed. No flag SaaS.
**At 100x:** AppConfig (AWS-native) or OpenFeature SDK + a provider, so the vendor can change later.

### 8. Product analytics for the public demo (privacy-friendly)

| Option | Free tier / price | Notes |
|---|---|---|
| CloudFront standard logs (v2) to S3 | Logging free; pay S3 storage only [59] | Field selection lets you drop `c-ip` (client IP) for privacy [59]; query with Athena (not priced) |
| Umami | Cloud Hobby: 100k events/month, 1 site, 6-month retention; Pro $20/month; MIT self-host [58] | Cookieless-style, simple |
| Plausible | Cloud Starter $9/month, 10k pageviews; claims no cookies, no consent banner [56]; CE self-host is AGPLv3 with fewer features [57] | The paid standard for privacy-first analytics |
| PostHog | 1M events/month free; MIT self-host; US or EU hosting [55] | Full product analytics + replay; heavy for a read-only demo |

**Recommendation at 1x:** Umami Cloud Hobby ($0) plus CloudFront logs to S3 with `c-ip` excluded. Plausible ($9) if the free Umami limits are hit.
**At 100x:** ~1M page views exceed Umami Hobby (100k events) → Umami Pro ($20, 1M events) or Plausible at a higher tier (price not captured; unverified).

### 9. Hosting the read-only demo

| Option | 1x monthly cost | Notes |
|---|---|---|
| **S3 + CloudFront static export** | **$0** on CloudFront Free flat-rate plan: 1M requests, 100 GB, basic WAF, Route 53 DNS, 5 GB S3 credit [60] | Recorded runs baked into JSON at build time; nothing to patch; cannot be "hacked" into running code |
| Amplify Hosting | Basic plan $0: 5 vCPU-hours, 400 GB-hours memory, 100 GB transfer, 1M requests; delivery pauses when exhausted; Pro $20 [61] | Plans were restructured into Basic/Pro/Pro Plus (2026); supports SSR |
| Vercel | Hobby $0: 1M CDN requests, 100 GB transfer, 4 CPU-hours; hard caps, team paused if exceeded [62][63]; Pro $20/seat [62] | Best Next.js fit; "non-commercial only" restriction not found on fetched pages (unverified); off-AWS |
| Lambda + API Gateway HTTP API (dynamic results API) | 100k requests × $1.00/M = **$0.10 (estimate)** after 12-month free tier; Lambda within always-free 1M requests [67][69] | Only needed if results must be queried live from Postgres |
| App Runner | Not available: closed to new customers from 2026-04-30; AWS recommends ECS Express Mode [64] | Do not use |
| ECS Express Mode / Fargate + ALB (always-on) | **~$36.78 (estimate)**: Fargate ARM 0.25 vCPU + 0.5 GB × 730 h = $5.91 + $1.30 [66]; ALB $0.0225 × 730 = $16.43 + 1 LCU-h/hour assumed $5.84 [70]; 2 public IPv4 × $0.005 × 730 = $7.30 [71] (assumes 1 public IP per AZ, unverified) | Express Mode itself is free; you pay ALB + Fargate [65] |

**Recommendation at 1x:** S3 + CloudFront static export. It is $0, has nothing to patch, and fits "public demo = recorded runs only". Add Lambda + HTTP API only if a live query is truly needed.
**At 100x:** ~1M page views is likely >1M requests → CloudFront Pro flat-rate $15/month (10M requests, 50 TB) [60]. Still no servers.

### 10. Database

| Option | 1x monthly cost | Notes |
|---|---|---|
| RDS PostgreSQL db.t4g.micro, Single-AZ | **~$11.68 + storage (estimate)**: $0.016/h × 730 [73] (third-party rate, AWS table did not render [72]); gp3 rate unverified | Always on. Can be stopped, but auto-restarts after 7 consecutive days; storage still billed while stopped [74]. Most conventional choice |
| **Aurora Serverless v2, min 0 ACU** | **~$9.80 (estimate)**: assume 40 active hours × 2 ACU × $0.12 = $9.60 + 2 GB × $0.10 = $0.20 [75]; $0 compute while paused [77] | Needs Aurora PostgreSQL ≥ 16.3/15.7/14.12/13.15 [77]; ~15 s resume, 30 s+ after >24 h paused [77]; RDS Proxy or any open connection prevents pause [77]; 1 ACU ≈ 2 GiB [76] |
| Neon | **$0** Free: 100 CU-hours/project, 1 GB storage/project (20 GB total), scale to zero after 5 min [78]. Launch: $0.106/CU-h + $0.35/GB-month, no minimum [78] | Off-AWS; plain Postgres, easy `pg_dump` exit |
| Supabase | Free: 500 MB, pauses after 1 week inactive, 2 projects; Pro $25/month [10] | Bundles auth/storage; more lock-in than plain Postgres |

**Recommendation at 1x:** **Aurora Serverless v2 with min 0 ACU**, single instance, single-AZ, private subnet, if staying AWS-native; **Neon Free** if every dollar counts during Experiment 0. Because the demo is static, the DB is used only by the worker and admin, so a 15-30 s cold resume is acceptable. Design constraints this creates: (a) no RDS Proxy; (b) do not use a Postgres-polling queue (procrastinate/PgQueuer/DBOS) with it, or the DB never pauses, which is another reason for Step Functions; (c) run Fargate tasks in a public subnet with a public IP (billed only while running) instead of a NAT gateway at $0.045/h = $32.85/month [71].
**At 100x:** 30,000 jobs/month means the DB is busy most of the day; scale-to-zero stops paying off. Move to a provisioned instance (RDS db.t4g.small or Aurora provisioned), still single-AZ until uptime is promised; multi-AZ roughly doubles instance cost (not priced here; unverified).

## Recommended default stack (table)

| Concern | Choice | Monthly cost at 1x (estimate) | Free-tier dependency | Exit path |
|---|---|---|---|---|
| Auth | None in app; IAM (SSO locally, GitHub OIDC in CI) to start runs | $0 | No | Add Cognito or Clerk when a web admin or accounts appear |
| Workflow/queue | Step Functions Standard + ECS Fargate `runTask.sync` | $0 orchestration + ~$1.98 compute | Yes (4,000 transitions, non-expiring) | Worker is a plain container; can move to SQS consumer, DBOS or Temporal |
| Secrets/config | SSM standard + Secrets Manager (3 secrets) + pydantic-settings | ~$1.20 | No | pydantic-settings sources can switch to env vars or another store |
| Errors/APM | Sentry Developer | $0 | Yes (1 user, 5k errors) | OTel traces; Sentry SDK swap is code-local |
| Metrics/logs/dashboards | Grafana Cloud Free via OTel + CloudWatch alarms | $0 | Yes (10k series, 50 GB logs) | OTLP to any backend; dashboards in git |
| Uptime/status | UptimeRobot Free | $0 | Yes (50 monitors) | Trivial to recreate elsewhere |
| LLM traces | Inspect logs to S3 (no extra tool) | <$0.10 S3 storage (estimate, few GB; S3 rate not captured) | No | Files are portable (`.eval`/JSON) |
| Notifications | Slack incoming webhook | $0 | Slack free workspace | Webhook call is one function |
| Kill switch/flags | SSM parameters (or AppConfig) | $0 (~$0.01) | No | OpenFeature later |
| Analytics | Umami Cloud Hobby + CloudFront logs (no `c-ip`) | $0 | Yes (100k events) | Umami is MIT, self-hostable |
| Demo hosting | S3 + CloudFront Free flat-rate | $0 | Yes (1M requests, 100 GB) | Static files host anywhere |
| Database | Aurora Serverless v2 (0 ACU min) or Neon Free | ~$9.80 or $0 | Neon: yes | Plain Postgres `pg_dump` |
| **Total** | | **~$3 (Neon) to ~$13 (Aurora)** excl. model spend, domain, ECR | | |

Note on AWS free tier: accounts created on or after 2025-07-15 get $100 credits (+ up to $100 more), and the free plan closes after 6 months or when credits run out [79]. Do not design around credits; the estimates above assume none.

## Build ourselves (because it is the product)

1. **Scoring and checks** (deterministic checks, judge agreement): this is the claim being verified; outsourcing it removes the evidence.
2. **Run comparison and statistics** (baseline vs skill vs static arm, spread, cost per pass): the core report; no vendor computes "cost per passed task across arms".
3. **Trace replay and side-by-side diff** over Inspect logs: a signature UI screen; Langfuse/Phoenix viewers are generic and would hide our design work.
4. **Results registry and provenance** (run ID → model ID, skill hash, harness version, cost): integrity rules require this to be ours and in git/DB.
5. **Spend caps and kill switch logic**: the store is bought (SSM), the enforcement must be our code, because it is where runaway cost is prevented.
6. **Sandbox policy and malicious-skill fixtures**: the runtime is bought (Fargate/Docker), the threat model and tests are ours.
7. **Skill report card** and public results pages: presentation is one of the four skills the project must demonstrate.
Everything else (login, queues, secrets, error tracking, dashboards, uptime, email, analytics, CDN) is commodity: buying it is the realistic industry choice and frees time for the list above.

## Glossary

- **MAU / MRU**: monthly active users / monthly retained users (Clerk counts a user only after they return 24 h after signup [2]).
- **OIDC**: OpenID Connect, a login standard on top of OAuth 2.0; also how GitHub Actions gets short-lived AWS credentials.
- **Durable workflow**: a workflow whose progress is persisted, so it resumes after crashes instead of restarting.
- **State transition**: one step in a Step Functions execution; the billing unit for Standard workflows.
- **DLQ (dead-letter queue)**: where messages go after N failed attempts, for inspection instead of infinite retry.
- **Visibility timeout**: time an SQS message stays hidden from other consumers after being received.
- **Idempotency key**: an ID that makes repeating the same request harmless (second attempt is a no-op).
- **ACU**: Aurora capacity unit, ~2 GiB memory plus matching CPU [76].
- **LCU**: load balancer capacity unit, ALB's usage meter.
- **Flat-rate plan (CloudFront)**: fixed monthly price bundling requests, transfer, WAF and DNS [60].
- **OTel / OTLP**: OpenTelemetry, the vendor-neutral telemetry standard / its wire protocol.
- **ADOT**: AWS Distro for OpenTelemetry [39].
- **Static export**: building the Next.js site into plain HTML/JS/JSON files served without a server.
- **Scale to zero**: compute stops (and stops billing) when idle and resumes on the next connection.
- **ELv2**: Elastic License 2.0, source-available, not an OSI-approved open-source license.

## Confidence / what I could not verify

- Confidence: high for AWS service limits and behaviour taken from AWS docs (Step Functions quotas, SQS visibility, Aurora auto-pause, RDS stop, App Runner closure, Lambda quotas). Medium for SaaS prices (pages change often; several rates were extracted from page examples rather than tables).
- Not verified: RDS db.t4g.micro hourly rate (third-party source [73]; AWS table did not render [72]); gp3 storage price; current CloudWatch Synthetics per-run price (2020 rate used [35]); current SQS tiered rates (2016 base rate [12]); S3 Standard storage price per GB; Fargate Spot prices; whether an internet-facing ALB uses one public IPv4 per AZ; Lambda durable functions pricing.
- Not verified: Vercel Hobby non-commercial restriction; licenses of Better Auth, flagd and Unleash OSS; Plausible CE infra requirements; Cloudflare Access DNS/tunnel prerequisites; Sentry AI agent monitoring plan availability; Teams connector status after the May 2026 deadline (only a third-party mirror of the Message Center post [49]).
- Not gathered: adoption data for these tools. No credible, citable dataset was found, so no popularity claims are made.
- Workload numbers (300 jobs, 10 min each, 10k page views) are assumptions to be replaced by Experiment 0 measurements.

## Sources (numbered: title, URL, accessed 2026-12-18)

1. Amazon Cognito pricing, https://aws.amazon.com/cognito/pricing/
2. Clerk pricing, https://clerk.com/pricing
3. Auth0 pricing, https://auth0.com/pricing
4. WorkOS pricing, https://workos.com/pricing
5. Cloudflare Zero Trust plans, https://www.cloudflare.com/plans/zero-trust-services/
6. Tailscale pricing, https://tailscale.com/pricing
7. Authenticate users using an Application Load Balancer, https://docs.aws.amazon.com/elasticloadbalancing/latest/application/listener-authenticate-users.html
8. Better Auth home page, https://www.better-auth.com/
9. Auth.js is now part of Better Auth, https://better-auth.com/blog/authjs-joins-better-auth
10. Supabase pricing, https://supabase.com/pricing
11. Amazon SQS pricing, https://aws.amazon.com/sqs/pricing/
12. Amazon SQS introduces FIFO queues and lower prices (2016), https://aws.amazon.com/about-aws/whats-new/2016/11/amazon-sqs-introduces-fifo-queues-with-exactly-once-processing-and-lower-prices-for-standard-queues
13. Amazon SQS visibility timeout, https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html
14. AWS Step Functions pricing, https://aws.amazon.com/step-functions/pricing/
15. Step Functions service quotas, https://docs.aws.amazon.com/step-functions/latest/dg/service-quotas.html
16. Run Amazon ECS or Fargate tasks with Step Functions, https://docs.aws.amazon.com/step-functions/latest/dg/connect-ecs.html
17. Temporal pricing, https://temporal.io/pricing
18. Inngest pricing, https://www.inngest.com/pricing
19. Hatchet pricing, https://hatchet.run/pricing
20. Hatchet self-hosting docs, https://docs.hatchet.run/self-hosting
21. DBOS pricing, https://www.dbos.dev/pricing
22. DBOS Transact (Python) repository, https://github.com/dbos-inc/dbos-transact-py
23. Procrastinate repository, https://github.com/procrastinate-org/procrastinate
24. PgQueuer repository, https://github.com/janbjorge/pgqueuer
25. Celery: Using Redis, https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html
26. AWS Systems Manager pricing (Parameter Store, AppConfig), https://aws.amazon.com/systems-manager/pricing/
27. AWS Secrets Manager pricing, https://aws.amazon.com/secrets-manager/pricing/
28. Doppler pricing, https://www.doppler.com/pricing
29. Infisical pricing, https://infisical.com/pricing
30. Pydantic Settings docs, https://pydantic.dev/docs/validation/latest/concepts/pydantic_settings/
31. Sentry pricing, https://sentry.io/pricing/
32. Grafana Cloud pricing, https://grafana.com/pricing/
33. Amazon Managed Grafana pricing, https://aws.amazon.com/grafana/pricing/
34. Amazon CloudWatch pricing, https://aws.amazon.com/cloudwatch/pricing/
35. AWS News Blog: New - Use CloudWatch Synthetics (2020), https://aws.amazon.com/blogs/aws/new-use-cloudwatch-synthetics-to-monitor-sites-api-endpoints-web-workflows-and-more
36. UptimeRobot pricing, https://uptimerobot.com/pricing/
37. Better Stack pricing, https://betterstack.com/pricing
38. Checkly pricing, https://www.checklyhq.com/pricing/
39. AWS Distro for OpenTelemetry introduction, https://aws-otel.github.io/docs/introduction
40. Langfuse pricing, https://langfuse.com/pricing
41. Langfuse self-hosting, https://langfuse.com/self-hosting
42. Sentry AI Agent Monitoring docs, https://docs.sentry.io/product/insights/ai/agents/
43. Sentry Python Anthropic integration, https://docs.sentry.io/platforms/python/integrations/anthropic/
44. Arize Phoenix repository, https://github.com/Arize-ai/phoenix
45. Arize Phoenix LICENSE, https://raw.githubusercontent.com/Arize-ai/phoenix/main/LICENSE
46. Inspect AI: Eval Logs, https://inspect.aisi.org.uk/eval-logs.html
47. Slack: Sending messages using incoming webhooks, https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/
48. Microsoft 365 Developer Blog: Retirement of Office 365 connectors within Microsoft Teams, https://devblogs.microsoft.com/microsoft365dev/retirement-of-office-365-connectors-within-microsoft-teams/
49. MC1181996 Migration update for Office 365 connectors retirement (third-party Message Center mirror), https://mc.merill.net/message/MC1181996
50. Amazon SES pricing, https://aws.amazon.com/ses/pricing/
51. Resend pricing, https://resend.com/pricing
52. Unleash pricing, https://www.getunleash.io/pricing
53. GrowthBook pricing, https://www.growthbook.io/pricing
54. flagd home page, https://flagd.dev/
55. PostHog pricing, https://posthog.com/pricing
56. Plausible Analytics (pricing section), https://plausible.io/#pricing
57. Plausible Community Edition, https://plausible.io/self-hosted-web-analytics
58. Umami pricing, https://umami.is/pricing
59. CloudFront: Configure standard logging (v2), https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/standard-logging.html
60. Amazon CloudFront pricing (flat-rate plans), https://aws.amazon.com/cloudfront/pricing/
61. AWS Amplify pricing, https://aws.amazon.com/amplify/pricing/
62. Vercel pricing, https://vercel.com/pricing
63. Vercel Hobby plan docs, https://vercel.com/docs/plans/hobby
64. AWS App Runner availability change, https://docs.aws.amazon.com/apprunner/latest/dg/apprunner-availability-change.html
65. Amazon ECS Express Mode overview, https://docs.aws.amazon.com/AmazonECS/latest/developerguide/express-service-overview.html
66. AWS Fargate pricing, https://aws.amazon.com/fargate/pricing/
67. AWS Lambda pricing, https://aws.amazon.com/lambda/pricing/
68. Lambda quotas, https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html
69. Amazon API Gateway pricing, https://aws.amazon.com/api-gateway/pricing/
70. Elastic Load Balancing pricing, https://aws.amazon.com/elasticloadbalancing/pricing/
71. Amazon VPC pricing (public IPv4, NAT gateway), https://aws.amazon.com/vpc/pricing/
72. Amazon RDS for PostgreSQL pricing, https://aws.amazon.com/rds/postgresql/pricing/
73. Vantage: db.t4g.micro RDS pricing (third party), https://instances.vantage.sh/aws/rds/db.t4g.micro
74. Stopping an Amazon RDS DB instance temporarily, https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html
75. Amazon Aurora pricing, https://aws.amazon.com/rds/aurora/pricing/
76. How Aurora Serverless works, https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2.how-it-works.html
77. Aurora Serverless scaling to zero ACUs (auto-pause), https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html
78. Neon pricing, https://neon.com/pricing
79. AWS Free Tier, https://aws.amazon.com/free/
