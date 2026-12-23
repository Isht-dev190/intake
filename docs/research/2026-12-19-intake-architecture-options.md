# Intake: architecture options (queue, pipeline, failure containment, delivery, auth, integrations, repo, demo)
Date: 2026-12-19 | Status: research only, nothing decided | Feeds: ADRs for each section's "Recommendation"
Sources are numbered [n] and listed at the end, each with URL and "accessed 2026-12-19". Numbers come from sources;
anything we would choose ourselves is labelled **proposal**. Earlier notes (sandbox, provider layer, Sentry,
engineering practices, outsourced services) dated 2026-12-18 still apply where cited as [57].

## 0. ELI5 (one screen)
Think of Intake as a **restaurant kitchen with a ticket rail**. Orders (documents) arrive at the door: upload,
email or Drive. Each order becomes a ticket on a rail, which is a table in Postgres. Each station (parse, extract,
check) has its own cooks and takes only its own tickets. If the oven breaks (the model is down), tickets wait at
that station. The dining room (the UI) keeps serving, because it reads only the rail and the finished plates.
Doubtful plates go to the head chef (human review). A waiter delivers each plate with a signed receipt (a signed
webhook) and writes every attempt in a logbook (the outbox and delivery log). If the customer is out, the waiter
tries again later.

```
 upload / email / Drive
        |
        v
 [API: accept, store file, insert document + job]  ---- one Postgres DB ----
        |                                            documents, artefacts, jobs,
        v                                            reviews, outbox, deliveries
  jobs table ("ticket rail")
   |--> parse worker   (Docling/Tesseract, local)
   |--> extract worker (Ollama; Gemini only for public samples)
   |--> validate+route (rules -> auto-accept | review queue)
   |--> deliver worker (outbox -> signed webhooks / Sheets / n8n)
        |
 UI (Next.js) reads DB state only; never waits on a model
```

---

## 1. Background job queue on Postgres

| Option | How it works (plain words) | Pros | Cons | Failure behaviour | $0? | Src |
|---|---|---|---|---|---|---|
| **Hand-rolled `SKIP LOCKED` + lease** | Workers run `SELECT … FOR UPDATE SKIP LOCKED LIMIT 1`, set `locked_until = now()+lease`, and commit. Expired leases are reclaimed. | Every line is yours to explain. Enqueue joins the business transaction. No new service. | You own the subtle bugs (double processing after lease expiry, stuck rows). You must write the tests. | Crash means the lease expires and another worker retries. Correctness relies on idempotent stages. | Yes | [15] |
| **Procrastinate** (Python, MIT, 3.12.0, 2026-11-19) | A library that keeps jobs in Postgres tables. Has async workers, retry strategies, locks, queueing locks and priorities. | Python-native, sync and async, Django optional. It recovers stalled jobs through worker heartbeats (about 10 s; a worker counts as stalled after 30 s). | Requires Postgres 15+ and Python 3.11+. Its README says it is "looking for additional maintainers". It has no built-in jitter. Stalled-job retry is a periodic task you write yourself. | Retry by `max_attempts`, `wait`, `linear_wait` or `exponential_wait`, with no attempt cap if unset. Exceptions can be filtered. | Yes | [1][2][3][4][5] |
| **PGMQ** (PostgreSQL licence, v1.10.0 seen) | A queue modelled on SQS, inside Postgres. `read()` hides a message for a visibility timeout (vt). `archive()` moves it to an archive table. Exposes `read_ct`. | Familiar SQS semantics. Installs as an extension or as plain SQL. | It is a message queue, not a job system: no retry schedule, DLQ, priority or cron is documented. Those are built on `read_ct`. | A message reappears when vt expires. You add "dead after N reads" yourself. | Yes | [6] |
| **pg-boss / graphile-worker / River / Solid Queue / Oban** (design references only; Node, Node, Go, Ruby, Elixir) | Mature Postgres job queues. | They show what "complete" means. pg-boss: backoff, DLQ with redrive, priority, `SKIP LOCKED`. graphile-worker: `LISTEN/NOTIFY` wake-up, 25 attempts over about 3 days, `job_key` dedupe, serial named queues. River and Oban: transactional enqueue. Solid Queue: process heartbeats (60 s), dead after 5 min, failed-executions table. | Wrong language for our backend. | Reference semantics for our design. | n/a | [7][8][9][10][11] |
| **Hatchet** (MIT) | A durable-workflow platform on Postgres with Python, TS, Go and Ruby SDKs. | Retries with backoff, concurrency keys, rate limits, durable tasks. | It is a whole extra server to run and explain. Hides the very mechanics we want to show. | Handled by the platform. | Self-host yes | [12] |
| **Celery+Redis / Dramatiq** | A classic broker-based task queue. | Huge ecosystem. Celery has `autoretry_for`, `retry_backoff` (1, 2, 4… s), `retry_jitter` (on by default) and `acks_late`. | Adds Redis (against our "no Redis until measured need" rule). Dramatiq is LGPL and lists only RabbitMQ/Redis brokers. Celery warns that `acks_late` can run a task twice. | Broker-dependent. Redelivery needs idempotent tasks. | Yes (local) | [13][14] |

Notes:
- Postgres itself says `SKIP LOCKED` "is not suitable for general purpose work, but can be used to avoid lock
  contention with multiple consumers accessing a queue-like table" [15] (PostgreSQL 19 docs).
- `LISTEN/NOTIFY` is only a wake-up hint. Notifications are delivered only after commit. The docs advise keeping
  durable data in a table and sending only a key, with a payload under 8000 bytes in the default configuration [16].
  Always keep a polling fallback.

**Recommendation: hybrid.** Hand-roll a small queue (one `jobs` table) whose semantics copy the references:
lease plus heartbeat (Solid Queue and Procrastinate), attempts with exponential backoff and full jitter, `status = dead`
after max attempts (pg-boss DLQ), an idempotency or `job_key` unique index (graphile-worker), per-queue concurrency,
`NOTIFY` wake-up with polling fallback, and enqueue inside the business transaction (River and Oban). Keep it behind a
four-call interface (`enqueue / claim / complete / fail`) so Procrastinate can replace it if the bug count grows.
Cost: a few hundred lines plus a crash test (**proposal**: kill a worker mid-job, then assert the job runs again
exactly once to completion). It is the most instructive part of the project. Do it only together with the tests;
without them, use Procrastinate.

**Review question:** "Why not Celery/Redis or SQS? What happens to a job if the worker dies mid-way?"

---

## 2. Document pipeline structure

What real systems do:
- **Paperless-ngx** runs a Redis-compatible broker (Valkey in its Compose file) next to Postgres, Gotenberg and Tika
  [17]. Consumption runs a pre-consume script, then processing, matching and a post-consume script. The scripts
  block, and the post-consume script cannot cancel consumption [18].
- **Unstract** (AGPL-3.0) uses PostgreSQL as both the database and the task queue, with Redis only for cache and log
  streaming. It separates Prompt Studio (schema definition), API deployments and ETL pipelines. Human review and its
  dual-LLM "LLMChallenge" feature are Cloud/Enterprise only [19].
- **docling-serve** (MIT) offers async endpoints: submit, poll `/v1/status/poll/{task_id}`, then fetch the result. It
  supports callbacks, engines `local | rq | ray`, and a sync wait capped at 120 s by default [20][21]. Docling is MIT
  and runs locally [22].

| Option | How it works | Pros | Cons | Failure behaviour | $0? | Src |
|---|---|---|---|---|---|---|
| One job per document | A single job runs parse, extract, validate and route. | Simplest. One status. | A model timeout redoes the parse. One slow stage blocks everything. No per-stage limits. | One failure fails the whole document. | Yes | — |
| **One job per stage** | Each stage finishes by writing its artefact and enqueuing the next stage, in one transaction. | Retry only what failed. Per-stage worker pools (bulkheads). Per-stage metrics. | More rows and states. Needs a document state machine. | The failure is contained to that stage. Upstream artefacts stay. | Yes | [26][29] |
| External engine per stage (docling-serve, Hatchet) | Stages run as separate services. | Process isolation. | More things to run and to explain. | Network failures between services. | Yes, locally | [12][20] |

Extraction and review specifics:
- **Schema-constrained JSON.** Ollama accepts a JSON Schema in `format`, for example from Pydantic
  `model_json_schema()`. Its docs advise also putting the schema in the prompt and using temperature 0. Validate
  with `model_validate_json` afterwards [23]. Treat the schema as a guide to the model, not a guarantee: always
  validate.
- **Confidence.** Token logprobs mostly reflect the generated text, so they miss OCR and layout errors. A 2026 arXiv
  paper combines model, OCR, image-quality, location and two-call agreement signals [24] (one paper, not settled).
  **Proposal:** route to review if any deterministic rule fails (totals add up, date parses, VAT format), if OCR
  confidence is low, or if two extraction passes disagree. Thresholds are set from the eval set, not guessed.
- **Artefacts and versioning (proposal).** Store the raw file by content hash, then `parse_artifact(doc, parser,
  version)`, then `extraction_run(doc, model_id, prompt_hash, schema_version)`. Reprocessing creates a new run and
  never overwrites. Old and new runs can then be compared in the eval harness.

**Recommendation:** one job per stage. Use a document state machine (`received → parsed → extracted →
validated → needs_review | accepted → delivered`, plus `failed` and `dead`), immutable per-stage artefacts and
versioned extraction runs.
**Review question:** "A new prompt makes accuracy worse. How do you find out, roll back and reprocess?"

---

## 3. Failure containment (does one bad thing take the app down?)

| Pattern | Plain words | What it prevents | How Intake applies it (proposal unless cited) | Src |
|---|---|---|---|---|
| Timeouts everywhere | No remote call waits forever. | Hung calls using up every worker. | Every Ollama, Gemini, Drive and webhook call gets a timeout. AWS chooses timeouts from a latency percentile (their example is a 0.1% false-timeout rate). The webhook timeout is 15–30 s per the spec. | [25][32] |
| Retry at **one** layer, with jitter | Retry once at one place, at random intervals. | Retry storms. AWS's example: 3 retries at each of 5 layers gives 243x the load. | Only the queue retries. HTTP clients do not. Exponential backoff with jitter. Never retry on 4xx validation errors. | [25][27] |
| Retry budget / token bucket | Cap total retries. | A dependency outage multiplying load. | Cap retries per provider per minute. | [25][27] |
| Bulkheads | Separate pools so one failure does not drain all. | A slow model starving parse or delivery. | One queue and one worker pool per stage. The extract pool is sized to local hardware. Delivery is independent. | [29][26] |
| Circuit breaker / pause | Stop calling something that keeps failing. | Wasting attempts while it is down. | Microsoft notes that message-driven systems with DLQs often need no breaker [28]. Simpler: after N consecutive provider failures, set `provider_paused_until`, and workers skip that queue. Jobs wait and do not burn attempts. | [28] |
| Poison-message handling | A document that always crashes gets put aside. | Endless crash loops. | After max attempts, set `status=dead`, raise a Sentry issue, show it in the UI with a "retry" action. | [26] |
| Backpressure / queue age | Watch the age of the oldest job, not only the count. | A silent backlog. | Ingest always answers 202 and stores the file. Alert on oldest-job age per stage. | [26] |
| Graceful degradation | Do less, but stay up. | Total outage. | Model down: documents show "waiting for extraction", and the UI, review and search keep working. The Gemini fallback runs only when `document.is_public_sample` is true, enforced in code. | [27] |
| Health checks | A shallow liveness check and a deep readiness check. | Restarts caused by dependency outages, and probe-driven cascades. | `/healthz/live` checks only that the process responds. `/healthz/ready` checks Postgres only. Ollama status is reported as "degraded", never "unhealthy". | [30][27] |

**Recommendation:** all of the above. Most of it lives in the queue and worker (one place), plus a fault-injection
script that kills the worker, stops Ollama, and points a webhook at an endpoint returning 500. Record each drill as an
incident or postmortem (carries over from [57]).
**Review question:** "Ollama dies at 2 a.m. with 300 documents queued. What does the user see, and what happens
when it comes back?"

---

## 4. Outbox and webhook delivery

- **Outbox:** write the business change and an outbox row in one transaction, and let a relay publish it. This
  avoids the "dual write" problem. The relay may send twice, so consumers must be idempotent [31]. With a Postgres
  queue, **the outbox row can simply be a `deliver` job enqueued in the same transaction**. That gives one mechanism,
  not two.
- **Standard Webhooks spec** [32]: headers `webhook-id` (stable across retries, so it doubles as the receiver's
  idempotency key), `webhook-timestamp` and `webhook-signature`. The signed content is `id.timestamp.body`, using
  HMAC-SHA256 (`v1`) or Ed25519 (`v2a`). The secret is `whsec_` plus 24–64 random bytes. Compare in constant time.
  Retry with exponential backoff and jitter over days. `410` disables the endpoint; `429/502/504` throttle; honour
  `retry-after`. Payloads usually under 20 kB; timeout 15–30 s. The spec gives no fixed timestamp tolerance.
- **Svix's schedule** [33]: 8 attempts (immediately, then 5 s, 5 min, 30 min, 2 h, 5 h, 10 h, 10 h). The endpoint is
  disabled after 5 days of failures. Svix offers "Recover Failed" and "Replay Missing".

| Option | How it works | Pros | Cons | Failure behaviour | $0? | Src |
|---|---|---|---|---|---|---|
| **Build: outbox job + signer + `delivery_attempts` log** | A deliver job signs and POSTs, then logs status, latency and response excerpt. A UI button redelivers. | Small. Core to the story. Fully explainable. | You own retry and disable logic. | Retries per schedule, then `dead`, with manual redeliver. | Yes | [31][32] |
| Svix OSS server (MIT) | A webhook service: Postgres required, Redis optional. | Battle-tested semantics. | Another service. The README says OSS lacks some hosted features. | Svix-managed. | Self-host yes | [34] |
| Hook0 | Webhook server, Postgres 18+. | Open source. | SSPL v1 (no offering as a managed service). | — | Self-host | [35] |
| Convoy | Webhook gateway. | Feature-rich. | Elastic License 2.0. The Postgres queue is experimental and licence-gated. | — | Community tier | [36] |

**Recommendation:** build it. Follow the Standard Webhooks spec exactly, copy Svix's schedule shape, and cite both.
Ship a tiny receiver example that verifies signatures, and a redelivery UI.
**Review question:** "How does the receiver know a webhook is genuine, not replayed, and not a duplicate?"

---

## 5. Multi-tenancy and auth

**Postgres row-level security (RLS) pitfalls** (PostgreSQL 19 docs [37]):
- Superusers and `BYPASSRLS` roles always bypass RLS.
- Table owners bypass it unless the table has `FORCE ROW LEVEL SECURITY`.
- With RLS enabled and no policy, access is denied by default.

In practice [38][39]:
- Connect as a non-owner app role. If you connect as the migration role, the policies silently do nothing.
- Set the tenant with `SET LOCAL` or `set_config(…, true)` as the first statement of an explicit transaction.
- In autocommit mode, `SET LOCAL` does nothing (it only warns), so no tenant gets set.
- A plain `SET` can leak to the next request when pooled connections are reused.

**Proposal:** a `tenant_id` column on every table; RLS policies on `current_setting('app.tenant_id')`; one SQLAlchemy
session hook that opens the transaction and sets the tenant; and a negative test proving that a query with no
tenant set returns zero rows. Workers set the tenant from the job row.

| Auth option | How it works | Pros | Cons | Fit | Src |
|---|---|---|---|---|---|
| **Better Auth** (in Next.js) | A TS auth library. Its JWT plugin publishes `/api/auth/jwks`, with EdDSA/Ed25519 as the default. | FastAPI verifies JWTs offline against the JWKS endpoint. Self-hosted, $0. | You must refetch the JWKS on an unknown `kid`. Docs show JS examples only. | Good | [40] |
| Auth.js | The former NextAuth. | Known. | Maintained by the Better Auth team since 2025-09-22, with security patches. Better Auth is recommended for new projects. | Weak for new code | [41] |
| fastapi-users | Python-side auth. | Keeps auth in Python. | "Now in maintenance mode": no new features. | Avoid | [42] |
| Supabase Auth / Clerk / WorkOS | Hosted auth. | Fast to set up. | External dependency. Free-tier limits are covered by another note. | Optional | — |
| API keys (machine clients) | A random key, shown once, stored only as a hash, with a visible prefix. | Needed by n8n and scripts. | You must build rotation and scoping. | Required | (not sourced) |

**Recommendation:**
- v1: API keys for machines, plus Better Auth only if a multi-user local mode is shown. The public demo is static
  and needs no auth (consistent with [57]).
- Build tenant RLS from day one, because adding it later is a migration on every table.

**Review question:** "How do you guarantee tenant A can never read tenant B's invoices, even if there is a bug in
a query?"

---

## 6. Integrations and Google OAuth

- **Testing mode** [43][44]: up to 100 test users. Authorisations and refresh tokens expire 7 days after consent,
  except for basic profile scopes.
- **Production mode, unverified** [43]: sensitive or restricted scopes show an "Unverified app" warning, with a
  lifetime cap of 100 new users that cannot be reset.
- **Drive scopes** [46]: `drive.file` is **non-sensitive**. It covers files the user opens with the app or shares
  through the Picker, and Google recommends it. `drive` and `drive.readonly` are **restricted**. Apps that store or
  transmit restricted data on servers "must go through a security assessment".
- **Gmail scopes** [47]: `gmail.readonly`, `gmail.metadata` and `gmail.modify` are all **restricted**. Only label and
  add-on scopes are non-sensitive.
- **Refresh tokens** [44][45]:
  - A token stops working if access is revoked, after 6 months unused, or (with Gmail scopes) after a password change.
  - Each Google Account allows 100 refresh tokens per client; a new one beyond that silently invalidates the oldest.
  - Encrypt tokens at rest, handle `invalid_grant`, and request scopes incrementally and minimally.

**Recommendation:**
- Drive: use `drive.file` plus the Picker. This avoids restricted-scope verification at $0.
- Gmail via OAuth: it is effectively closed at $0 for anyone but test users. Ingest email instead through a mailbox
  the owner controls (for example IMAP on a dedicated test account; not verified here). Or run Gmail in Testing mode
  for the owner only and document the 7-day re-consent as a known limitation.
- Tokens: store them encrypted, in their own table.

**Review question:** "Why `drive.file` and not `drive.readonly`?" The answer covers scope classification, the
security-assessment cost and least privilege.

---

## 7. n8n's role

The n8n Sustainable Use License [48] allows use "for your own internal business purposes or for non-commercial or
personal use". Distribution is allowed only "free of charge for non-commercial purposes". `.ee` files need an
Enterprise licence.

| Option | How it works | Pros | Cons | Failure behaviour | Src |
|---|---|---|---|---|---|
| **A: n8n as a client** | n8n receives Intake's signed webhooks and calls its API with an API key. | This is how clients actually wire tools. Intake's core stays testable. Ships as an exported workflow JSON plus a guide. | Users still learn n8n. | An n8n outage only fails deliveries, which retry. | [48] |
| B: n8n inside the pipeline | Stages run as n8n workflows. | Visual. | The core becomes non-code, hard to version, test and eval. Licence questions if redistributed. An extra runtime. | An n8n outage stops processing. | [48] |
| C: no n8n | Webhooks and native integrations only. | Least to learn. | Loses the integration example that automation users commonly ask for (unverified here). | — | — |

Make and Zapier are the hosted equivalents. Treat them like n8n under option A: they consume the same webhooks. Their
limits are not researched here.

**Recommendation:** option A.
**Review question:** "Why isn't your workflow engine your pipeline?"

---

## 8. Repo shape

- Langfuse uses pnpm and Turborepo with `web/`, `worker/` and `packages/` [50].
- Documenso uses Turborepo with `apps/` and `packages/` [51].
- Twenty uses Nx and Yarn with `packages/`, and BullMQ on Redis for jobs [52].
- The FastAPI full-stack template uses `backend/` and `frontend/` with uv, Docker Compose and GitHub Actions [53].
- uv workspaces share one lockfile. They are a poor fit when members have conflicting requirements [49].

The first three are TypeScript-heavy repos with many JS packages, which is why they need Turbo or Nx.

**Proposal:**
```
apps/web        Next.js (pnpm)              apps/api   FastAPI + worker entrypoints (one uv project)
packages/schemas JSON Schemas -> Pydantic + generated TS types
evals/          datasets manifest, harness, results    infra/  compose.yaml (Postgres, Ollama)
docs/           ADRs, runbooks, incidents             .github/workflows/
```
**Recommendation:**
- One uv project, not a workspace. API and worker are two entrypoints of one modular monolith.
- Plain pnpm with no Turborepo: there is only one JS app, and Turbo can be added if a second appears.
- Everything shares one schema source.

**Review question:** "Why a monorepo, and why no Turborepo?"

---

## 9. Recorded-mode demo (static, Vercel)

Next.js `output: 'export'` builds HTML/JS into `out/`. Its limits [54]:
- Dynamic routes need `generateStaticParams()`.
- Route handlers can only be static GETs.
- Not supported: cookies, rewrites, redirects, `headers` config, Server Actions, ISR, and default image optimisation.

Vercel Hobby includes 100 GB fast data transfer and 1M CDN requests per month. Exceeding a limit can pause the
feature for 30 days [56]. Precedents:
- Inspect AI's `view bundle` produces a static log viewer [57].
- MSW intercepts `fetch` in the browser through a Service Worker, so the same UI code can be served recorded
  responses "for live demos" [55].

| Option | How it works | Pros | Cons | Src |
|---|---|---|---|---|
| **Export JSON + build-time data layer** | A CLI dumps real runs into versioned JSON (with run IDs). `generateStaticParams` reads them. | Zero runtime. Every number traces to a run ID. | Two data adapters (live and recorded). | [54] |
| MSW replay | The browser intercepts API calls and returns recorded responses. | The UI runs the real code paths, including loading and error states. | Service-worker setup. Mocks can drift from the API (validate against the OpenAPI spec). | [55] |
| Hosted read-only API | A small live backend. | Real queries. | Costs money or hits free-tier sleep. Must be patched. | [57] |

**Recommendation:** use JSON export plus a build-time data layer as the main approach. Generate the fixtures with
the real pipeline and check them against the schema in CI. Optionally add MSW for the one interactive "upload a
sample" flow, replaying a recorded run with realistic delays.
**Review question:** "How do you prove the demo shows real results, not mock-ups?"

---

## 10. Assembled recommended architecture
```
 Upload (UI/API) ─┐  IMAP poll ─┐  Drive (drive.file + Picker) ─┐
                  v             v                               v
        FastAPI  ──(1 txn: store file by hash, insert document, enqueue parse)──┐
          │  /healthz/live (shallow)  /healthz/ready (Postgres only)             │
          │  API keys + optional Better Auth JWT (JWKS)                          v
          │                                              ┌──────── Postgres (RLS by tenant_id) ────────┐
 Next.js ─┘ reads state only                             │ documents  artefacts  extraction_runs       │
 (local)                                                 │ jobs(queue,status,attempts,locked_until,key) │
                                                         │ reviews  outbox/deliver jobs  delivery_log   │
                                                         └──┬────────┬──────────┬──────────┬────────────┘
                       NOTIFY wake-up + polling fallback    │        │          │          │
                                                     parse pool  extract pool  validate  deliver pool
                                                     Docling/    Ollama (Gemini  rules ->  Standard Webhooks
                                                     Tesseract   public only;    review    HMAC, retry+jitter,
                                                                 pause on fail)  queue     410 disable, redeliver
                                                                                                 │
                                                                     n8n / Sheets / CRM (clients)┘
 Sentry + structured logs (correlation id = document id) on API and every worker
 evals/: CORD, SROIE, FUNSD per-field accuracy -> CI gate -> exported JSON -> static Next.js on Vercel
```

## 11. Build ourselves vs use a library
- **Build:**
  - Postgres job queue (lease, backoff with jitter, dead status, concurrency, NOTIFY)
  - document state machine
  - artefact and extraction-run versioning
  - validation rules and review routing
  - outbox and webhook delivery, with Standard Webhooks signing and a delivery log
  - provider pause
  - RLS session hook
  - API keys
  - static-export data layer
  - eval harness glue
- **Use:**
  - Docling, Tesseract, Ollama structured outputs, Pydantic
  - SQLAlchemy and Alembic (assumed; not researched here)
  - Better Auth (if UI auth is needed)
  - Google API client
  - Next.js static export
  - MSW (optional)
  - Sentry
- **Reference only:** pg-boss, graphile-worker, River, Solid Queue, Oban, Svix, Paperless-ngx, Unstract.
- **Fallbacks if the build goes badly:** Procrastinate (queue), Svix OSS (webhooks).

## 12. Confidence / what I could not verify
- **High:** licences and features quoted from the official README or docs pages: Procrastinate, PGMQ, pg-boss,
  River, Solid Queue, Oban, Hatchet, Svix, Hook0, Convoy, Docling, n8n. Also Postgres RLS, `SKIP LOCKED` and NOTIFY
  behaviour, Google scope classes and token rules, the Next.js export limits, and the AWS, Google SRE and Microsoft
  patterns.
- **Medium:**
  - The RLS pooling pitfalls come from vendor and blog articles [38][39], not the Postgres docs.
  - The confidence-scoring approach rests on one arXiv paper [24].
- **Not verified:**
  - Exact release dates for PGMQ, pg-boss, docling-serve and Docling.
  - Whether Hatchet self-hosting needs anything beyond Postgres.
  - Whether `drive.file` with the Picker grants access to *a folder's future files* (this matters for "Drive sync"
    and must be spiked before an ADR).
  - IMAP and app-password details for email ingest.
  - Vercel Hobby's commercial-use terms: answered in the free-tier note (source [8] there; ADR 0003).
  - Whether Vercel can add security headers for a static export (Next.js `headers` is unsupported [54]).
  - n8n licence scope for Intake's use as an API client: answered by the n8n licence FAQ (free-tier note, source [49]).
  - API-key hashing practice (no source fetched).
  - Ollama throughput on the owner's hardware, which decides the extract pool size and must be measured.
- Paperless-ngx's own docs site returned HTTP 403, so its pipeline description comes from repo docs and the Compose
  file only.

## Sources (all accessed 2026-12-19)
1. https://procrastinate.readthedocs.io/en/stable/
2. https://procrastinate.readthedocs.io/en/stable/howto/advanced/retry.html
3. https://procrastinate.readthedocs.io/en/stable/howto/production/retry_stalled_jobs.html
4. https://github.com/procrastinate-org/procrastinate
5. https://pypi.org/project/procrastinate/
6. https://github.com/pgmq/pgmq
7. https://github.com/timgit/pg-boss
8. https://worker.graphile.org/docs
9. https://github.com/riverqueue/river
10. https://github.com/rails/solid_queue
11. https://github.com/oban-bg/oban
12. https://github.com/hatchet-dev/hatchet
13. https://docs.celeryq.dev/en/stable/userguide/tasks.html
14. https://github.com/Bogdanp/dramatiq
15. https://www.postgresql.org/docs/current/sql-select.html
16. https://www.postgresql.org/docs/current/sql-notify.html
17. https://github.com/paperless-ngx/paperless-ngx/blob/dev/docker/compose/docker-compose.postgres-tika.yml
18. https://github.com/paperless-ngx/paperless-ngx/blob/dev/docs/advanced_usage.md
19. https://github.com/Zipstack/unstract
20. https://github.com/docling-project/docling-serve
21. https://github.com/docling-project/docling-serve/blob/main/docs/configuration.md
22. https://github.com/docling-project/docling
23. https://docs.ollama.com/capabilities/structured-outputs
24. https://arxiv.org/pdf/2606.24420
25. https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter
26. https://builder.aws.com/content/3EuRcgkTP1MI0c7zM8W6HL3WIqA/avoiding-insurmountable-queue-backlogs
27. https://sre.google/sre-book/addressing-cascading-failures/
28. https://learn.microsoft.com/en-us/azure/architecture/patterns/circuit-breaker
29. https://learn.microsoft.com/en-us/azure/architecture/patterns/bulkhead
30. https://learn.microsoft.com/en-us/azure/architecture/patterns/health-endpoint-monitoring
31. https://microservices.io/patterns/data/transactional-outbox.html
32. https://github.com/standard-webhooks/standard-webhooks/blob/main/spec/standard-webhooks.md
33. https://docs.svix.com/retries
34. https://github.com/svix/svix-webhooks
35. https://github.com/hook0/hook0
36. https://github.com/frain-dev/convoy
37. https://www.postgresql.org/docs/current/ddl-rowsecurity.html
38. https://encore.dev/articles/postgres-row-level-security-multi-tenant
39. https://skycloak.io/blog/postgres-row-level-security-multi-tenant/
40. https://www.better-auth.com/docs/plugins/jwt
41. https://better-auth.com/blog/authjs-joins-better-auth
42. https://github.com/fastapi-users/fastapi-users
43. https://support.google.com/cloud/answer/15549945
44. https://developers.google.com/identity/protocols/oauth2
45. https://developers.google.com/identity/protocols/oauth2/resources/best-practices
46. https://developers.google.com/workspace/drive/api/guides/api-specific-auth
47. https://developers.google.com/workspace/gmail/api/auth/scopes
48. https://github.com/n8n-io/n8n/blob/master/LICENSE.md
49. https://docs.astral.sh/uv/concepts/projects/workspaces/
50. https://github.com/langfuse/langfuse
51. https://github.com/documenso/documenso
52. https://github.com/twentyhq/twenty
53. https://github.com/fastapi/full-stack-fastapi-template
54. https://nextjs.org/docs/app/guides/static-exports
55. https://mswjs.io/docs/
56. https://vercel.com/docs/plans/hobby
57. Internal: docs/research/2026-12-18-inspect-ai-fit.md (Inspect `view bundle`), 2026-12-18-outsourced-services.md (static demo, no v1 auth), 2026-12-18-self-healing-and-multi-agent.md (Sentry, incidents)
