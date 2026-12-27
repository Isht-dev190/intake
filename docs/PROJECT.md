# PROJECT.md — Living project file

> Read on demand (not loaded every session; `docs/STATUS.md` is). Update it in the same PR whenever a decision, schema, resource or status changes.
> Legend: **[DECIDED]** confirmed by the maintainer. **[PROPOSED]** suggestion awaiting confirmation. **[OPEN]** undecided.
> **No secrets in this file.** Names and locations only.

Last updated: 2026-12-25

## 1. Status snapshot
Current status, progress and next step: `docs/STATUS.md` (loaded every session).

## 2. Product definition
- Working name: **intake [DECIDED 2026-12-20 as working name only]**. The PyPI name `intake` is taken by an unrelated data-catalog library, so pick the final name before S8.
- One line **[PROPOSED]**: "Turn invoices, receipts and forms into validated data, with every accuracy claim backed by a recorded run."
- Users **[PROPOSED]**: small teams that process documents by hand; developers who want a reference implementation of a reliable document pipeline.
- MVP scope **[PROPOSED]**
  - In: upload and API intake, local parsing, LLM field extraction for receipts (D35) with schema validation, deterministic validation rules, review queue, signed webhooks with a delivery log, one Google integration, an eval harness with a CI gate, and a static recorded-mode showcase.
  - Out: billing, a marketplace, mobile apps, public processing of strangers' documents, live hosted backend (until an ADR).
- Data **[DECIDED 2026-12-20]**: MVP uses public datasets only. No real customer documents.

## 3. Positioning and prior art (do not overclaim)
- Exists:
  - commercial IDP (intelligent document processing) services;
  - open-source pipelines and tools: Unstract, Paperless-ngx, Docling and docling-serve;
  - labelling tools: Label Studio;
  - job systems: Procrastinate, PGMQ, Hatchet;
  - webhook services: Svix.
- Our angle **[PROPOSED]**: a small, reliable, observable pipeline with measured per-field accuracy, honest failure reporting and a polished review UI. The novelty is in rigor and presentation, not capability.
- Reuse: Docling and Tesseract for parsing; public datasets for evals (D14). Licences checked 2026-12-21: CORD is CC-BY-4.0; FUNSD is non-commercial with no redistribution; no licence found for SROIE (`docs/research/2026-12-21-local-models-and-datasets.md`).

## 4. Architecture
Diagram: `docs/architecture.md` (Mermaid, written 2026-12-25; not yet seen rendered). Options and sources: `docs/research/2026-12-19-intake-architecture-options.md`.

### Components **[PROPOSED]**
- Next.js UI (reads state only) → FastAPI → Postgres (data, Procrastinate job queue, outbox; RLS by tenant) and a local S3-compatible object store (files)
- Worker pools per stage: parse (trusted driver plus sandboxed Docling/Tesseract parser, ADR 0010) → extract (provider layer: Gemini free tier / Ollama) → validate and route (rules → review queue) → deliver (Standard Webhooks, retries, delivery log)
- Eval harness: datasets → per-field accuracy → results registry → CI gate → exported JSON → static showcase
- Observability: Sentry (errors and tracing) and structured logs with the document ID as correlation ID (D24)

### Decision list (each significant one gets an ADR)
D1–D38 are the major decisions known today (D26–D38 added 2026-12-21). New ones are added as they appear. Small reversible choices are made by the assistant and stated, not carded.

| # | Section | Decision | Status |
|---|---|---|---|
| D1 | S0 | Repo visibility | **[DECIDED]** public from first commit. ADR 0002 |
| D2 | S0 | Showcase hosting | **[DECIDED]** Vercel Hobby static export, Cloudflare fallback. ADR 0003 |
| D3 | S0 | Where models run | **[DECIDED]** Gemini free tier day to day; Ollama on a separate GPU machine over Tailscale for eval batches. ADR 0004 |
| D4 | S0 | Licence | **[DECIDED]** FSL-1.1-ALv2. ADR 0005 |
| D5 | S0 | Name | **[DECIDED]** working name `intake`; final name before S8 |
| D6 | S0 | Local dev environment | **[DECIDED]** hybrid: Postgres and the parse worker in Compose, the rest native, a `full` profile that runs everything in containers (its CI use is D8). ADR 0006 |
| D7 | S0 | Repo layout | **[DECIDED]** plain monorepo (`apps/`, `packages/schemas`, `evals/`, `infra/`). ADR 0007 |
| D8 | S0 | CI pipeline shape | **[DECIDED]** path-filtered jobs, one gate, supply-chain checks. ADR 0008 |
| D9 | S1 | Job queue | **[DECIDED]** Procrastinate on Postgres, behind a thin interface. ADR 0011 |
| D10 | S1 | Job per stage vs per document | **[DECIDED]** one job per stage, document state machine. ADR 0012 |
| D11 | S1 | File storage | **[DECIDED]** local S3-compatible object store (server chosen in 1.2). ADR 0013 |
| D12 | S1 | Extraction approach and models | **[DECIDED]** text-first default; Eval 0 measures input modes; Pydantic as schema source. ADR 0014 |
| D13 | S2 | Failure strategy | **[DECIDED]** full containment set. ADR 0015 |
| D14 | S3 | Eval dataset and metric | **[DECIDED]** CORD v2 first; exact match after normalisation. ADR 0016 |
| D15 | S4 | Inbox layout | **[DECIDED]** dense table, saved views, fetch-next review queue. ADR at the S4 gate |
| D16 | S4 | Review mode | **[DECIDED]** split view, flagged fields first, keyboard-driven. ADR at the S4 gate |
| D17 | S4 | Live updates | **[DECIDED]** polling now, server-sent events later. ADR at the S4 gate |
| D18 | S4 | Fonts, icons, type scale | **[DECIDED]** Geist Sans and Mono, Lucide; type scale proposed in 4.2. ADR at the S4 gate |
| D19 | S5 | Auth in v1 | **[DECIDED]** API keys for machines, Better Auth for people. ADR at the S5 gate |
| D20 | S5 | RLS from day one | **[DECIDED]** RLS from the first migration. ADR 0017 |
| D21 | S6 | Webhooks: build vs Svix | **[DECIDED]** build to the Standard Webhooks spec. ADR at the 6.1 gate |
| D22 | S6 | Email: IMAP vs Gmail OAuth | **[DECIDED]** `.eml` drop folder first, then IMAP on a test mailbox. ADR at the 6.3 gate |
| D23 | S6 | n8n's role | **[DECIDED]** external client of Intake's API; no ADR (maintainer, 2026-12-27; note in `examples/n8n/README.md`) |
| D24 | S7 | Observability depth | **[DECIDED]** Sentry only (errors and tracing) plus structured logs; no OpenTelemetry or Grafana in the MVP |
| D25 | S8 | Showcase interactivity | **[DECIDED]** recorded JSON with run IDs, read-only UI, one replayed upload flow. ADR at the S8 gate |
| D26 | S1 | Data access layer and migrations | **[DECIDED]** SQLAlchemy 2 (Core-first) and Alembic. ADR 0009 |
| D27 | S1 | Parse sandbox boundary (how the isolated parser receives work while holding no secrets) | **[DECIDED]** trusted driver plus untrusted parser on an internal network. ADR 0010 |
| D28 | S1 | Python concurrency style | **[DECIDED]** async throughout. ADR 0009 |
| D29 | S4 | UI component approach | **[DECIDED]** Tailwind v4 and shadcn/ui with our own tokens. ADR at the S4 gate |
| D30 | S4 | Colour and visual direction | **[DECIDED]** warm monochrome; colour only for state, focus and selection. ADR at the S4 gate |
| D31 | S1 | Frontend API client | **[DECIDED]** TypeScript types generated from OpenAPI, thin typed fetch. ADR 0007 |
| D32 | S0 | Git hooks | **[DECIDED]** pre-commit framework; CI runs the same config. ADR 0008 |
| D33 | S1 | Database test strategy | **[DECIDED]** real Postgres: rolled-back tests, fresh databases for committing tests. ADR 0009 |
| D34 | S5 | Integration secrets at rest | **[DECIDED]** app-level envelope encryption. ADR at the S5 gate |
| D35 | S1 | MVP document type | **[DECIDED]** receipts only (one schema, matching the CORD eval); invoices after the MVP |
| D36 | S1 | Per-field confidence | **[DECIDED]** deterministic: a field is trusted only if it passes the rules and its value appears in the parsed text; anything else goes to Needs review. The model's own confidence is not collected in the MVP (maintainer decision 2026-12-24) |
| D37 | S5 | Web sign-in path | **[DECIDED]** Better Auth in Next.js for login and sessions; every data call goes through FastAPI, which checks the session and sets the tenant; no database role for the web app |
| D38 | S1 | Object store server | **[DECIDED]** SeaweedFS (Apache-2.0, re-checked 2026-12-24: 4.59). **[PROPOSED]** aiobotocore as the S3 client, chosen overnight; maintainer to confirm in the S1 PR. ADR 0013 |

### Stack table
| Layer | Choice | Status |
|---|---|---|
| Frontend | Next.js (App Router, pnpm), TypeScript strict; Tailwind v4 and shadcn/ui; Geist and Lucide; API types from OpenAPI (openapi-typescript, openapi-fetch) | [DECIDED 2026-12-21] D18, D29, D31 |
| Backend | Python 3.12, FastAPI (uv), async throughout | [DECIDED 2026-12-21] D28, ADR 0009 |
| DB and queue | Postgres; SQLAlchemy 2 and Alembic; Procrastinate | [DECIDED 2026-12-21] ADRs 0009, 0011 |
| Parsing | Docling, Tesseract, behind our own thin wrapper (docling-serve fallback) | [DECIDED 2026-12-21] ADR 0010 |
| Models | Gemini API free tier; Ollama (remote GPU machine over Tailscale; the adapter is tested with recorded fixtures until the tailnet is up) | [DECIDED] ADR 0004 |
| Showcase hosting | Vercel Hobby (static export); Cloudflare fallback | [DECIDED] ADR 0003 |
| Errors and tracing | Sentry; structured JSON logs | [DECIDED 2026-12-21] D24 |
| CI | GitHub Actions (public repo, standard runners) | [DECIDED 2026-12-21] ADR 0008 |
| Object storage | SeaweedFS (S3-compatible, local) | [DECIDED 2026-12-21] ADR 0013, D38 |
| Auth | API keys; Better Auth for people, sessions checked by FastAPI (S5) | [DECIDED 2026-12-21] D19, D37 |
| Tests | pytest against real Postgres (Compose locally, a service container in CI) | [DECIDED 2026-12-21] ADR 0009 |
| Git hooks | pre-commit framework | [DECIDED 2026-12-21] ADR 0008 |
| Cloud provider | None. AWS deferred while the budget is $0 and no live backend exists | [DECIDED 2026-12-20] |
| Local dev | Root `compose.yaml` (Postgres, parse services) plus native uv and pnpm; `full` profile runs everything in containers | [DECIDED 2026-12-21] ADR 0006 |

## 5. Domain model (entities; fields to be specified in `docs/schemas/`) **[PROPOSED]**
- **Tenant** (a `public-samples` tenant owns the dataset documents; ADR 0017), **ApiKey** (`intk_<tenant-id>_<secret>`; only the secret's hash is stored; ADR 0017), **Integration** (OAuth connection; secrets encrypted at rest, D34)
- **Document**: source, file hash, position state, stage status and generation (ADR 0012), `is_public_sample` (a generated column, true only for the `public-samples` tenant, so it can never be set through the API; ADRs 0004, 0017)
- **Artefact**: immutable output of a stage (page images, parsed text, layout)
- **ExtractionRun**: model source and digest (requested and served), input mode, thinking on or off, prompt hash, schema version, pipeline SHA, fields, tokens, latency, cost. The model's self-reported confidence is not collected in the MVP (maintainer decision 2026-12-24: models change, so add it later if Eval 0 shows a use)
- **ValidationResult** (rule results and per-field confidence, D36), **ReviewTask**, and **ReviewEdit** (audit log of reviewer changes)
- **Job**: a row in Procrastinate's job table (queue, status, attempts, lock), plus our idempotency key (ADR 0011)
- **StageRun**: one row per stage attempt (stage, attempt, outcome, timings, error class), tenant-scoped; the UI's job history (ADR 0017)
- **WebhookEndpoint**, **DeliveryAttempt**
- **EvalRun**: run ID, purpose and split, dataset and label-overlay version, sample seed, configuration (model, input mode, thinking), per-field scores, spread, document-fully-correct rate, line-item precision and recall
- **Incident / ADR / Decision**: documentation entities (in the repo, not the database)

## 6. Eval 0 (first measurement) **[DECIDED 2026-12-21]** (ADRs 0014, 0016)
- Goal: measure real per-field accuracy, spread across repeats, latency and cost per document for the extraction stage, and choose each provider's default input mode.
- Data: CORD v2 (CC-BY-4.0). Selection on a random 30-document sample of the dev split; published numbers on the 100-document test split. The first published numbers are marked "labels unaudited"; a blind, seeded label audit of about 30 test documents follows later (decided 2026-12-21).
- Configurations: four input modes (rules baseline, text-first, image-first, hybrid) on 2 models: one Gemini Flash-family model (public samples only) and `qwen3.5:9b` on Ollama (ADR 0004). Thinking-on is screened as one extra configuration. 3 repeats each.
- Winner rule (fixed before running, per model): mode A beats mode B if its micro-averaged field accuracy leads by more than the larger of the two spreads (best repeat minus worst); with no outright winner, the leader with the lower median latency wins. Line items don't decide; thinking-on (text-first) is eligible; a rules-baseline win becomes that provider's default and is reported as a finding. Each model's winning mode and the rules baseline then run on the test split.
- Metric: per-field exact match after documented normalisation; the document-fully-correct rate; line items by item-level precision and recall.
- Record per run: model source and full digest (requested and served), date, pipeline git SHA, parser (Docling) version, prompt and schema hash, input mode, thinking on or off, dataset split and label-overlay version, sample seed, tokens, latency, cost (recorded as $0 where it is $0), per-field results and spread.
- Models and licences: `docs/research/2026-12-21-local-models-and-datasets.md`. Hardware: write-ups name the GPU model; other machine specs stay generic.
- Output: rows in the results registry (section 12), with screening runs marked "selection only (dev)", and a short write-up in `docs/evals/0.md`.
- CI gate (3.4): re-scores recorded model outputs offline, so CI makes no model calls and holds no secrets (decided 2026-12-21).

## 7. Environments, services and limits
- Environments: local development; static showcase (Vercel). No live backend is deployed.
- Monthly cloud budget cap: **$0 until revisited [DECIDED 2026-12-18]**. Monthly model-API spend cap: **$0 until revisited [DECIDED 2026-12-18]**.
- Free-tier limits that matter (verified 2026-12-19; Tailscale and n8n rows 2026-12-20; Docker Desktop row 2026-12-21; sources in `docs/research/2026-12-19-free-tier-limits-and-ci.md`, `2026-12-18-zero-cost-options.md` and `2026-12-21-local-dev-environment.md`):

| Service | Plan | Limit that matters | When exceeded | Tripwire |
|---|---|---|---|---|
| GitHub Actions | Public repo, standard runners | No minute cap; cache 10 GB per repo | n/a | Never use larger runners (billed even when public) |
| Vercel | Hobby | 100 GB transfer/month, 100 deployments/day, personal or non-commercial use only | Paused, usually for 30 days; does not resume on its own | Move to Cloudflare when the commercial-use trigger fires (ADR 0003) or usage passes 50% |
| Cloudflare | Free | Static assets free and unlimited; Pages 500 builds/month | Builds blocked | Fallback now; primary once the ADR 0003 trigger fires |
| Sentry | Developer | 5,000 errors/month, 30-day retention | Events dropped | Rate-limit noisy errors |
| Gemini API | Free tier | Flash and Flash-Lite models only; rate limits not published in the docs (the vendor's own 429 body for this project, 2026-12-26: `GenerateRequestsPerDayPerProjectPerModel-FreeTier`, limit 20 for `gemini-3.6-flash`; `docs/research/2026-12-26-gemini-free-tier-quota.md`; other models' limits on the AI Studio rate-limit page); free-tier content may be reviewed by humans and used by Google; only paid services may be offered to users in the EEA, Switzerland or UK | Requests rejected | Code guard refuses non-public documents (ADR 0004); read limits from the AI Studio dashboard |
| Tailscale | Personal | "Only suitable for non-commercial use"; up to 6 users; unlimited user devices; 3 ACL groups | ACL and tag limits not currently enforced (per Tailscale) | Development on public data only; "non-commercial" is our reading until the ToS is read (S1.5) |
| n8n | Self-hosted, Sustainable Use License | Internal business, non-commercial or personal use; no hosting n8n as a service | n/a | Used only as an external client of Intake's API; Intake does not host or redistribute n8n (D23) |
| Docker Hub | Anonymous / logged in | 100 / 200 pulls per 6 hours | Pulls fail | Log in on CI or cache images |
| Docker Desktop | Personal | Free for personal use, education, non-commercial open source, and small businesses (under 250 employees and under $10M revenue) | A paid subscription is required | Re-read the terms in the monthly check; $0 fallback is Docker Engine inside WSL2 (ADR 0006) |

- Monthly tripwire check (usage against the table above, Ollama update, confirm the weekly dependency updates ran, teardown of unused resources). Last done: never (first check in January 2027, once Dependabot has run). Dependabot does not cover these, so bump them by hand: the SHA-pinned pre-commit hooks (`pre-commit autoupdate --freeze`), and in `ci.yml` the uv, pre-commit, zizmor and pytest versions and the gitleaks version with its SHA256.
- Secret inventory (NAME | stored in | used by), names only: (empty)

## 8. Observability **[PROPOSED]**
- Sentry projects: web, api, worker (D24: Sentry only; set up in 7.1)
- Alerts and runbooks: (empty)

## 9. Design (UI/UX) **[PROPOSED]**
- Screens:
  1. document inbox;
  2. review screen (page image with field boxes, side by side with the form);
  3. runs and job logs;
  4. settings (integrations, API keys, webhooks with a delivery log);
  5. accuracy dashboard;
  6. showcase landing page.
- References and options: `docs/research/2026-12-19-ux-ui-reference-repos.md`. Principles, colour and 12 testable rules: `docs/research/2026-12-21-ui-design-principles.md`
- Direction decided 2026-12-21 (ADRs at the S4 gate): D15 dense table inbox with saved views and a fetch-next queue; D16 split-view review, flagged fields first; D18 Geist and Lucide; D29 Tailwind v4 and shadcn/ui with our own tokens; D30 warm monochrome, with colour only for state, focus and selection. Status labels follow ADR 0012: Received, Processing, Needs review, Accepted, Rejected, Delivered, Retrying, Failed
- Status: not started (flows, mockups and tokens in S4)

## 10. Roadmap and progress
Progress is reported two ways: completed subsections ÷ 46, and completed size points ÷ 179. Sizes are **planning estimates, not measurements**: S = 1 point (up to about 3 hours), M = 3 (about 3–10 hours), L = 8 (about 10–25 hours). They are recalibrated from observed pace after S0 and S1.

Build order (decided 2026-12-21): S0 → S1 → S3 (Eval 0) → S2 → S4 → S5 → S6 → S7 → S8. A clickable UI prototype on real data follows S1, so the maintainer can shape the visual design while backend work continues.

| Section | Subsections (size) | Done (count · points) |
|---|---|---|
| S0 Foundation | 0.1 Research (M) ✅ · 0.2 Going-public decisions (S) ✅ · 0.3 Docs rewrite (M) ✅ · 0.4 ADRs (M) ✅ · 0.5 Repo skeleton and local dev environment (M) ✅ · 0.6 First CI, branch protection, first public push (M) ✅ | 6/6 · 16/16 |
| S1 Vertical slice | 1.1 Data model and migrations (M) ✅ · 1.2 Upload API and storage (M) ✅ · 1.3 Job queue v1 (L) ✅ · 1.4 Parse (M) ✅ · 1.5 Extract and provider layer (L) · 1.6 Validate and route (M) ✅ · 1.7 Bare result page (S) | 5/7 · 20/29 |
| S3 Evals | 3.1 Dataset and licence (M) · 3.2 Harness and metrics (L) · 3.3 First real run → registry (M) · 3.4 CI eval gate (M) | 0/4 · 0/17 (3.4 CI eval gate built, awaiting ADR 0020 (proposed); it has not run on GitHub Actions yet and has no recorded baseline to gate; the importer stores the dataset label and can retry a dead public sample, 2026-12-25; 3.1 label consistency pre-screen 2026-12-27, record `label-audit-20261227-084103-199-ffea` on clean commit e45fcd3, not the blind audit of ADR 0016) |
| S2 Reliability | 2.1 Retries, backoff, dead letter (M) · 2.2 Idempotency (M) ✅ · 2.3 Failure containment (L) · 2.4 Crash tests (M) | 1/4 · 3/17 (2.2 done 2026-12-25; 2.4 fault drill built and run three times, one run failed on stale drill checks, real Ollama still to drill, follow-up 84; 2.3 provider pause, per-provider bulkhead and queue-age alert built 2026-12-25, the pause drilled on a refused connection only (`fault-drill-20261225-062043`), per-provider queues open, follow-ups 35, 84, 104–107, 118; write rate limits and a per-process write cap built 2026-12-25 with first-value limits, follow-up 117; orphan sweep built, not scheduled, follow-up 18; 2026-12-27: the provider cap is shared across worker processes, the per-day spend hold is atomic, waiters defer to the probe lease's end, the pause is shown in readiness and the runs API (migration 0022, ADR 0015 amendment proposed; closes 38, 104, 107; no drill covers them yet, 84)) |
| S4 UX/UI | 4.1 Flows (M) · 4.2 Design tokens (M) · 4.3 Mockups from real data (M) · 4.4 Inbox (L) · 4.5 Review screen (L) · 4.6 Runs, logs and accuracy dashboard (L) | 0/6 · 0/33 (4.1 flows written 2026-12-25 in `docs/ux/flows.md`, 13 questions for the maintainer; 4.2 `/design` page, dark mode and 4.4 inbox built, not yet checked in a browser, follow-up 92; accessibility pass by code reading plus a contrast check in `pnpm lint`, no browser or screen-reader run, follow-up 115; 4.5 review API built, no screen yet; 4.6 runs dashboard built 2026-12-25, not browser-checked, accuracy panel has no data source, follow-up 97; 2026-12-27: 4.6 accuracy panel reads published eval results (`eval_results`, migration 0024, `intake_evals publish`); nothing published yet, not browser-checked (97, 201)) |
| S5 Security and tenancy | 5.1 Threat model, including prompt injection in documents (M) · 5.2 Auth (M) · 5.3 RLS with negative tests (L) ✅ · 5.4 API keys (M) ✅ | 2/4 · 11/17 (5.3 done 2026-12-24; 5.4 done 2026-12-25, ADR 0019 accepted; 5.1 threat model written, reviewed as not done 2026-12-26: bounded plain-text values (follow-up 89 closed; schema now `receipt-v2`, since validation changed and the JSON schema did not), lookalike-amount, bidi and hidden-PDF-line rules (`receipt-rules-v4`; white, covered or background-coloured PDF text still grounds values, follow-up 86), a synthetic adversarial set and scorer built but never run on a model, so how often injection lands is unmeasured (87), the Ollama exposure controls neither committed nor verified (88); 5.2 sign-in built 2026-12-25, awaiting ADR 0021 (proposed), not browser-checked, follow-ups 108–112) |
| S6 Delivery and integrations | 6.1 Outbox, signed webhooks, delivery log (L) ✅ · 6.2 Google Drive (L) · 6.3 Email intake (M) · 6.4 n8n example workflow (M) · 6.5 Sheets export (S) | 1/5 · 8/23 (6.1 done 2026-12-25, ADR 0018 accepted; 6.3 `.eml` intake built 2026-12-25, awaiting ADR 0022 (proposed), IMAP not built, follow-ups 99–102; 6.4 n8n example built, never run in a real n8n, no D23 ADR needed (maintainer, 2026-12-27), follow-up 98; 6.2 Drive intake built 2026-12-26 (`intake-worker drive` and the Compose `drive-poller`, the queued revoke at Google in its own migration 0020, the callback limit, the `/integrations/drive` screen), reviewed as not done: never run against Google, no real connect, poll or revoke (follow-up 147), the screen never opened in a browser (149), ADR 0024 proposed, the callback answers JSON (162), that one revoke ends the whole grant is unverified, and because Sheets shares the OAuth client the revoke is skipped while a Sheets target exists (172); a disconnected token waits for the opt-in poller with no deadline (174); 6.5 Sheets export built 2026-12-26 (`intake-worker sheets` and the Compose `sheets-exporter`, migration 0021, the outbox written by deliver, RAW writes with a formula guard, the callback limit and its negative tests), reviewed as not done: never run against Google (166: `files.create` under `drive.file`, the app-property search, scope merging and `updatedRange` unverified), ADR 0025 proposed, no revoke on disconnect (168), no outbox-age alert (173), line-item layout undecided (171); 2026-12-27: 6.3 IMAP poller built (migration 0023, ADR 0022 amendment proposed), scripted transport only, never run against a real mailbox (193)) |
| S7 Operate | 7.1 Sentry (S) · 7.2 Structured logs and Sentry tracing (S) · 7.3 Failure drills and postmortems (M) · 7.4 Runbooks and reliability log (M) | 0/4 · 0/8 (7.1 Sentry built 2026-12-26 on the API, workers and web, reviewed as not done: no event sent to a real Sentry (every Python test uses a fake transport, the web builds an empty or never-dialled DSN, follow-up 153), no source maps or `withSentryConfig`, the Sentry project settings (IP storage, server scrubbers) unchecked, no browser check; the parse-driver container (opt-in from the host environment) and the Drive poller now report too, follow-up 151; 7.2 JSON logs built 2026-12-25 (request ID and route document ID in the API; tenant, document, stage, job and run IDs in stage jobs; secret redaction), Sentry tracing not built, it comes with 7.1 (D24), so 7.2 isn't done by its own wording; 7.3 drill run twice 2026-12-25, `fault-drill-20261225-060606` failed 3 of 5 on stale checks and `fault-drill-20261225-062043` passed 5 of 5 after the fix, postmortems in `docs/incidents/`, fake Ollama only, dirty trees, not re-drilled after the third batch's retry, reprocess and parser-deferral changes, follow-ups 84, 118; 7.4 twelve runbooks and `docs/reliability-log.md` written, `dead-letters.md` updated for the queued-job retry 409, the restore run on a test database, key rotation and clearing a live pause not exercised) |
| S8 Showcase | 8.0 Hello-world static site on Vercel, plus a Cloudflare dry run (S, was 0.7) · 8.1 Recorded-mode export (M) · 8.2 Landing page (M) · 8.3 README and architecture diagram (S) · 8.4 Write-up and video (M) · 8.5 Ecosystem contribution (L) | 0/6 · 0/19 (8.1 export built 2026-12-25 and made fail-closed after review: every document must be a dataset file by sha256 and filename, every snapshot a registry row before the build (ADR 0023, proposed); no real snapshot exists (no CORD data, no extraction), follow-up 123; 8.2 landing page built from the synthetic fixture only, with the CORD credit (2026-12-26), no browser or static-host check (126), quotes no registry figure (129); 8.3 README rewritten and architecture diagram written 2026-12-25; the Mermaid diagram has not been seen rendered) |
| **Total** | 46 subsections | **15/46 · 58/179** |

The roadmap covers the MVP up to the showcase. Work after S8 (a live backend, real users) needs new sections and ADRs.

## 11. Decision log and ADR index
| Date | Decision | Why | ADR |
|---|---|---|---|
| 2026-12-18 | Budget caps $0 for cloud and model spend, until revisited | Self-funded, $0 budget | — |
| 2026-12-19 | Pivot from a skill-testing tool to Intake | Broader audience (not measured), ground-truth datasets, more of the system is ours to build, fits $0 | [0001](adr/0001-pivot-to-document-to-data.md) |
| 2026-12-19 | Public repo from the first commit; private notes in gitignored `docs/private/` | Free CI and security features; no minute cap | [0002](adr/0002-public-repository.md) |
| 2026-12-19 | Static showcase on Vercel Hobby, Cloudflare fallback | $0, no attack surface, host-agnostic output | [0003](adr/0003-static-showcase-hosting.md) |
| 2026-12-20 | Gemini free tier daily; Ollama on a remote GPU machine via Tailscale for eval batches | Quality without local VRAM; a provider outage only pauses the queue | [0004](adr/0004-model-compute.md) |
| 2026-12-20 | Licence FSL-1.1-ALv2 | Readable and usable, but no competing clones for 2 years per release | [0005](adr/0005-licence-fsl.md) |
| 2026-12-20 | Working name `intake` | Renaming is cheap; final name before S8 | — |
| 2026-12-20 | MVP uses public datasets only | No real documents until data handling and security are proven | — |
| 2026-12-20 | No cloud provider for now: AWS deferred. Grafana back to [PROPOSED] (D24) | $0 budget and no live backend to host | — |
| 2026-12-20 | Commercial-use trigger defined: only the showcase host changes | One stack throughout; Vercel Hobby is non-commercial | [0003](adr/0003-static-showcase-hosting.md) |
| 2026-12-20 | Public `CLAUDE.md` says an AI coding assistant is used; the `Co-Authored-By` trailer marks content the assistant wrote or co-wrote (paired) | Honest attribution | [0002](adr/0002-public-repository.md) |
| 2026-12-21 | Local dev: hybrid Compose and native | Fast reloads on Windows; the parse worker is containerised in every mode | [0006](adr/0006-local-dev-environment.md) |
| 2026-12-21 | Repo layout: plain monorepo | One JS app and one Python project; shared schemas; folders map to CI jobs (D8) | [0007](adr/0007-repo-layout.md) |
| 2026-12-21 | Base stack confirmed: Python and FastAPI (uv), Postgres, Next.js (pnpm) | Every decision assumes it | — |
| 2026-12-21 | CI: path-filtered jobs, one gate, supply-chain checks | Fast feedback; workflow and dependency security; $0 on public runners | [0008](adr/0008-ci-pipeline.md) |
| 2026-12-21 | Data access: SQLAlchemy 2 (Core-first) and Alembic | Widely known; explicit SQL where correctness matters | [0009](adr/0009-data-access-and-migrations.md) |
| 2026-12-21 | Parse sandbox: trusted driver plus untrusted parser; CLAUDE.md §9 clarified | The parser holds no secrets and has one private peer | [0010](adr/0010-parse-sandbox-boundary.md) |
| 2026-12-21 | Job queue: Procrastinate (chosen over a hand-rolled queue) | Mature library; effort moves to integration and failure semantics | [0011](adr/0011-job-queue-procrastinate.md) |
| 2026-12-21 | One job per stage with a document state machine | Retry only what failed; per-stage pools | [0012](adr/0012-job-per-stage.md) |
| 2026-12-21 | Local S3-compatible object store | Real object-storage practice; same interface as a cloud bucket | [0013](adr/0013-object-storage.md) |
| 2026-12-21 | Extraction text-first; Eval 0 measures input modes; Pydantic as schema source | Small prompts and page positions; the default is decided by measurement | [0014](adr/0014-extraction-approach.md) |
| 2026-12-21 | Failure strategy: full containment set | One bad document or provider never takes the app down | [0015](adr/0015-failure-strategy.md) |
| 2026-12-21 | Eval dataset: CORD v2 first, exact match after normalisation | Permissive licence, real scans, fixed split | [0016](adr/0016-eval-dataset-and-metric.md) |
| 2026-12-21 | Row-level security from the first migration | Database-enforced isolation that fails closed | [0017](adr/0017-row-level-security.md) |
| 2026-12-21 | Decided early, ADR at each section's gate: D17 polling then SSE; D19 API keys and Better Auth; D21 build webhooks; D22 `.eml` then IMAP; D23 n8n as a client | Settles the direction now; each is re-checked at its research gate | — |
| 2026-12-21 | Eval write-ups name the GPU model; other machine specs stay generic | Latency results need hardware context | — |
| 2026-12-21 | Review fixes: a database role per service, tenant-by-tenant maintenance, one document per parser process; CLAUDE.md §9 credentials line clarified | Controls as first written couldn't be built, or overclaimed | [0010](adr/0010-parse-sandbox-boundary.md), [0017](adr/0017-row-level-security.md) |
| 2026-12-21 | Eval 0: four input modes, selected on the dev split, reported on the test split, winner rule fixed in advance | Published numbers stay free of selection bias | [0014](adr/0014-extraction-approach.md), [0016](adr/0016-eval-dataset-and-metric.md) |
| 2026-12-21 | Async Python throughout; real-Postgres tests in two tiers | Suits slow network calls and Procrastinate; RLS tested for real | [0009](adr/0009-data-access-and-migrations.md) |
| 2026-12-21 | API types generated from OpenAPI; pre-commit hooks with the same checks in CI | One typed contract; one set of checks | [0007](adr/0007-repo-layout.md), [0008](adr/0008-ci-pipeline.md) |
| 2026-12-21 | Second review fixes: tenant ID inside API keys; a supervisor forks one parser process per document; an exact Eval 0 winner rule, with each model's best mode reported on test; position state and stage status split; a generated `is_public_sample` | No cross-tenant lookups or bypass roles; Docker restarts need 10 s of uptime; pre-registration must leave no room for judgment | [0010](adr/0010-parse-sandbox-boundary.md), [0012](adr/0012-job-per-stage.md), [0014](adr/0014-extraction-approach.md), [0017](adr/0017-row-level-security.md) |
| 2026-12-21 | Third review fixes: one parser child at a time with `/tmp` and `/dev/shm` emptied between children; harmless duplicate jobs end as logged successes; a default input mode per provider; registry columns for every published number | Each claim now matches its mechanism | [0010](adr/0010-parse-sandbox-boundary.md), [0012](adr/0012-job-per-stage.md), [0014](adr/0014-extraction-approach.md) |
| 2026-12-21 | Fourth review fixes: a document generation that every reprocess increments; parser children leave no processes behind; only `importer` creates documents in `public-samples` | Design aims, tested in 1.1, 1.3 and 1.4: superseded jobs don't store stale results; no process outlives its document; the data guard covers every intake path | [0004](adr/0004-model-compute.md), [0010](adr/0010-parse-sandbox-boundary.md), [0012](adr/0012-job-per-stage.md), [0017](adr/0017-row-level-security.md) |
| 2026-12-21 | Decided early, ADR at each section's gate: D15 table inbox with saved views; D16 split-view review; D18 Geist and Lucide; D29 Tailwind v4 and shadcn/ui; D30 warm monochrome; D25 recorded-data showcase with one replay; D34 envelope encryption for integration secrets | Settles the direction now; each is re-checked at its gate | — |
| 2026-12-21 | Batch 3: code-first working mode (CLAUDE.md v0.5); proof-first build order with 0.7 moved into S8 (section 10); D24 Sentry only; D35 receipts only; D36 deterministic per-field confidence; D37 web sign-in through FastAPI; D38 SeaweedFS; first published numbers marked "labels unaudited"; the CI eval gate re-scores recorded outputs offline; Google Drive stays in 6.2 | A working pipeline and a measured result before polish; fewer moving parts at $0 | [0013](adr/0013-object-storage.md) |
| 2026-12-24 | 1.2: SeaweedFS 4.59 chosen (MinIO and Garage are AGPL), storage components on loopback behind the S3 gateway; aiobotocore as the S3 client [PROPOSED]; per-service keys generated into gitignored `infra/local/`; a fixed `local-dev` tenant until API keys (S5.4) [PROPOSED], served only to loopback clients with an allowed Host and Origin; upload cap 20 MB; images pinned by digest | The recorded proposals, taken on the maintainer's overnight go-ahead; to be confirmed in the S1 PR | [0013](adr/0013-object-storage.md) |
| 2026-12-24 | Maintainer decisions on the 1.4 and 1.5 reviews: parser children run under a second user ID; the dev Postgres gets generated passwords (scram, no trust); the C: drive exposure through the Docker Desktop VM is not accepted (to be fixed, not recorded as residual); 8.22 s per parsed document (median, run `parse-soak-20261224-054907`, before the second-UID change; 6.94 s after it, run `parse-soak-20261224-103349`) accepted for the MVP; validate gets read access to parse artefacts (ADR 0013 amended); no model self-reported confidence for now; a document stopped by a spend cap or provider quota waits instead of going dead (ADR 0015 amended); fields no arithmetic checks are trusted on grounding (D36) | Recorded review findings; maintainer chat 2026-12-24 | [0010](adr/0010-parse-sandbox-boundary.md), [0013](adr/0013-object-storage.md), [0015](adr/0015-failure-strategy.md) |
| 2026-12-24 | 1.3: transactional enqueue through a tenant-checked `SECURITY DEFINER` function, so `api` and `importer` have no rights on Procrastinate's tables; Procrastinate's schema vendored into Alembic; full-jitter retries; maintenance worker (sweeper, stalled jobs, cleanup); provider pause needs per-provider queues | Verified against Procrastinate 3.12.0's SQL and real Postgres | [0011](adr/0011-job-queue-procrastinate.md), [0017](adr/0017-row-level-security.md) |
| 2026-12-25 | Showcase export: only files of the fetched dataset, checked by sha256 and filename, else the whole export is refused; every snapshot names registry runs and is itself a registry row before the build; the synthetic fixture builds only with `--fixture` [PROPOSED] | The first export's guard was a maintainer flag, and it published non-dataset documents under placeholder names (review of 2026-12-25) | [0023](adr/0023-showcase-export.md) |
| 2026-12-27 | D23 closed without an ADR (maintainer decision): n8n stays an external client of Intake's public API, so 6.4 needs no ADR of its own; the note is in `examples/n8n/README.md` | n8n adds no service, role, credential or data path to Intake; its licence terms are recorded in section 7 | — |

## 12. Results registry (every published number must appear here)
| Run ID | Date | Purpose (split) | Model requested | Model served (source, digest) | Configuration (input mode, thinking) | Prompt/schema hash | Pipeline SHA | Parser version | Dataset, overlay version, seed | Docs | Repeats | Field accuracy (mean, spread) | Doc fully correct (mean, spread) | Line items (precision, recall; mean, spread) | Median latency per doc (spread) | Tokens per doc (in, out; mean, spread) | Cost per doc (mean, spread) | Notes |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| parse-soak-20261224-043244 | 2026-12-24 | measurement: parse soak (ADR 0010 acceptance), not an extraction eval; superseded | n/a | n/a | n/a | n/a | dd03110 | `docling-2.159.2`, `tesseract-cli (eng)` (from the run's artefacts; no models digest recorded then) | 25 synthetic receipts drawn by `scripts/parse_soak.py`, seed 20261224 | 25 | 1 | n/a | n/a | n/a | 6.92 s upload to parsed (range 6.28 to 7.14) | n/a | $0 | Before the 1.4 review fixes; a review agent ran tests on the same machine during the run; attempts and image IDs not recorded. Record: `docs/runs/parse-soak-20261224-043244.json` |
| parse-soak-20261224-051116 | 2026-12-24 | measurement: parse soak (ADR 0010 acceptance), not an extraction eval; superseded | n/a | n/a | n/a | n/a | 5421bcf (clean tree) | `docling-2.159.2+models.f3c78ababc3d`, `tesseract 5.5.0 (eng)` (from the run's artefacts) | 25 synthetic receipts drawn by `scripts/parse_soak.py`, seed 20261224 | 25 | 1 | n/a | n/a | n/a | 8.27 s upload to parsed (range 7.41 to 11.30) | n/a | $0 | After the first 1.4 review fixes; one at a time on the dev machine, parser limited to 2 CPUs; 25 parse attempts, no retries; image IDs in the record; parser version read from the database, not the record. Record: `docs/runs/parse-soak-20261224-051116.json` |
| parse-soak-20261224-054907 | 2026-12-24 | measurement: parse soak (ADR 0010 acceptance), not an extraction eval | n/a | n/a | n/a | n/a | fee151f (clean tree) | `docling-2.159.2+models.f3c78ababc3d`, `tesseract 5.5.0 (eng)` (in the record) | 25 synthetic receipts drawn by `scripts/parse_soak.py`, seed 20261224 | 25 | 1 | n/a | n/a | n/a | 8.22 s upload to parsed (range 7.78 to 9.42) | n/a | $0 | After the 1.4 re-review fixes; one at a time on the dev machine, parser limited to 2 CPUs; 25 parse attempts, no retries; image IDs and parser version in the record. Record: `docs/runs/parse-soak-20261224-054907.json` |
| parse-soak-20261224-090005 | 2026-12-24 | measurement: parse soak (ADR 0010 acceptance); **failed** | n/a | n/a | n/a | n/a | a30dd09 | not reached | 1 synthetic receipt drawn by `scripts/parse_soak.py`, seed 20261224 | 1 | 1 | n/a | n/a | n/a | none: 0 of 1 parsed, 0 parse attempts | n/a | $0 | Failed: the parse-driver image predated the Postgres password change and sent no password, so its worker never connected (`fe_sendauth: no password supplied`). Fixed by rebuilding the image; the cut-over runbook now says `--build`. Record: `docs/runs/parse-soak-20261224-090005.json` |
| parse-soak-20261224-103349 | 2026-12-24 | measurement: parse soak (ADR 0010 acceptance), not an extraction eval | n/a | n/a | n/a | n/a | a30dd09 (tree dirty with docs only: this row's runbook and README edits and the failed run's record) | `docling-2.159.2+models.f3c78ababc3d`, `tesseract 5.5.0 (eng)` (in the record) | 25 synthetic receipts drawn by `scripts/parse_soak.py`, seed 20261224 | 25 | 1 | n/a | n/a | n/a | 6.94 s upload to parsed (range 6.52 to 7.58) | n/a | $0 | After the second-UID change (children as uid 10010, cleanup helper per document) and the Postgres password switch; one at a time on the dev machine, parser limited to 2 CPUs; 25 parse attempts, no retries. Faster than run 054907, not explained by a change: likely a quieter machine (no test runs alongside). Record: `docs/runs/parse-soak-20261224-103349.json` |
| fault-drill-20261224-203321 | 2026-12-24 | measurement: fault drill (ADR 0015, 2.4), not an extraction eval | `drill-fake:0` (a fake Ollama served by the drill script; no real model call) | n/a | text mode; Gemini off | n/a | c66bf61 (tree dirty: uncommitted `apps/api` edits from parallel tracks) | not recorded (parse-driver image `sha256:4f7078601ed9…`, built before those edits) | 1 synthetic PDF receipt drawn by `scripts/fault_drill.py` | 9 | 1 | n/a | n/a | n/a | baseline 23.6 s upload to delivered (one document, no spread) | n/a | $0 | 5 of 5 faults passed (baseline, worker killed, provider down, webhook 500, held replies); API reads 0 not answered in every phase. Real Ollama and the 2.3 mechanisms not drilled (follow-up 84). Record: `docs/incidents/fault-drill-20261224-203321.json`; summary and postmortem beside it |
| fault-drill-20261225-060606 | 2026-12-25 | measurement: fault drill (ADR 0015, 2.4), not an extraction eval; **failed** (3 of 5) | `drill-fake:0` (a fake Ollama served by the drill script; no real model call) | n/a | text mode; Gemini off; Ollama bulkhead at its default (1) | n/a | 0ee91d1 (tree dirty: two empty migration placeholders at the start; parallel tracks edited `apps/api/src` from 06:08 UTC, during the run; only the held-replies extract worker, started 06:15, loaded edited code) | not recorded (parse-driver image `sha256:0d7fbb8b93fc…`, rebuilt from the tree before the run) | 1 synthetic PDF receipt drawn by `scripts/fault_drill.py` | 9 | 1 | n/a | n/a | n/a | baseline 26.1 s upload to delivered (one document, no spread) | n/a | $0 | Failed: provider-down and held-replies checked the behaviour from before the provider pause and the per-provider bulkhead (built in 0ee91d1), so the document deferred instead of going dead (operator retry 409) and only 1 of 5 calls was held. The system followed ADR 0015 §2.3; the script was wrong and is fixed. API reads 0 not answered in every phase. Record: `docs/incidents/fault-drill-20261225-060606.json`; summary and postmortem beside it |
| fault-drill-20261225-062043 | 2026-12-25 | measurement: fault drill (ADR 0015, 2.4), not an extraction eval | `drill-fake:0` (a fake Ollama served by the drill script; no real model call) | n/a | text mode; Gemini off; Ollama bulkhead raised to 5 for the drill | n/a | 50856ee (tree dirty: uncommitted `apps/api/src` edits and migrations 0015/0016 from parallel tracks, unchanged during the run, and this run's `scripts/fault_drill.py` fix) | not recorded (parse-driver image `sha256:e943881e7565…`, rebuilt from that tree before the run) | 1 synthetic PDF receipt drawn by `scripts/fault_drill.py` | 9 | 1 | n/a | n/a | n/a | baseline 22.1 s upload to delivered (one document, no spread) | n/a | $0 | 5 of 5 faults passed (baseline, worker killed, provider down with the provider pause, webhook 500, held replies). Provider down: pause after 3 failures, document delivered 91.3 s after the restore with no operator retry. API reads 0 not answered in every phase. Not drilled: real Ollama, 429 or quota pause, queue-age alert, bulkhead at its default (follow-up 84). Record: `docs/incidents/fault-drill-20261225-062043.json`; summary and postmortem beside it |
| fault-drill-20261227-084148 | 2026-12-27 | measurement: fault drill (ADR 0015, 2.4), not an extraction eval | `drill-fake:0` (a fake Ollama served by the drill script; no real model call) | n/a | text mode; Gemini off; Ollama bulkhead raised to 5 for the drill | n/a | 7b91c41 (clean tree; the first drill on a clean commit, including the 2.3 cross-process slot leases, spend holds and probe leases of migration 0022) | not recorded (parse-driver image `sha256:92fa99c9179c…`, rebuilt from e45fcd3's source before the run) | synthetic PDF receipts drawn by `scripts/fault_drill.py` | see record | 1 | n/a | n/a | n/a | baseline 26.2 s upload to delivered (one document, no spread) | n/a | $0 | 5 of 5 faults passed (baseline, worker killed, provider down with the provider pause, webhook 500, held replies). Worker killed: delivered 155.1 s after the kill. Provider down: paused 25.2 s after upload, delivered 76.2 s after the restore with no operator retry. API reads 0 not answered in every phase. Not drilled: real Ollama, 429 or quota pause, queue-age alert, bulkhead at its default (follow-up 84). Record: `docs/incidents/fault-drill-20261227-084148.json`; summary beside it |
| eval-20261226-081234-447-91ec | 2026-12-26 | Eval 0 dev screening, rules baseline (ADR 0014 option 1); selection only (dev) | `rules-baseline-v1` | `rules-baseline-v1` (no model call) | rules; thinking n/a | baseline config hash in the record | 02f4a28 (tree clean) | `docling-2.159.2+models.f3c78ababc3d`, `tesseract 5.5.0 (eng)` | CORD v2 `7f0115a`, overlay v0, seed 20261221; labels unaudited | 30 | 3 | 0.0198 (2 of 101 fields; spread 0) | 0 (spread 0) | 0, 0 (spread 0) | 0.0002 s for the rules step (parse excluded; parse wall median 17.9 s per document, client-observed) | n/a | $0 | **A negative result: the parse step, not the rules, is the bottleneck.** 3 of 30 documents dead at parse (`PermanentError` after about 83 s; the three largest images in the sample, 7.6 to 10.7 MB PNGs; cause not logged by the run; read back from the container logs on 2026-12-26: not a timeout or a kill, the parser answered and the driver refused each reply as `parser response failed validation` (`string_too_long`), most likely a page image over the driver's `MAX_IMAGE_B64_CHARS` bound, an inference a re-run confirms; follow-up 144). Of the 27 parsed, 6 have empty text and the rest are mostly OCR noise: Docling with Tesseract (eng) on these receipt photos yields little readable text, so the rules extract almost nothing (25 of 27 predictions empty). Not a usable baseline for the gate. Follow-up 144. Record `docs/runs/eval-20261226-081234-447-91ec.json`. |
| eval-20261227-121951-199-9ee0 | 2026-12-27 | Eval 0 dev screening, Ollama image-first (ADR 0014); selection only (dev) | `qwen3.5:9b` | `qwen3.5:9b` at digest `56671c2ab938…` (every call checked; the only served model in the record) | image-first (the CORD PNG as stored, no parse step); thinking off | `prompt_sha256` e9481d3c…, schema `receipt-v2` | 0a099d9 (tree clean; run from a separate worktree) | n/a (no parse step) | CORD v2 `7f0115a`, overlay v0, seed 20261221; labels unaudited | 30 | 3 | 0.8364 (spread 0) | 0.3333 (spread 0) | 0.7941, 0.8852 (spread 0) | 4.352 s (per-repeat median spread 1.220 s) | 2217.2 in, 195.6 out (spread 0) | $0 | **First model result.** Every call runs at temperature 0, so the three repeats returned identical outputs: the spread of 0 reflects deterministic decoding, not measurement precision; latency still varies. No failed calls, no repairs. Image-use check `image-check-20261227-121924-927-5165` passed first (ADR 0014). Called in-process from the eval, not through the extract worker. Selection only: not a published test-split number. Record `docs/runs/eval-20261227-121951-199-9ee0.json`. |
| eval-20261227-142603-536-caf1 | 2026-12-27 | Eval 0 dev screening, rules baseline (ADR 0014 option 1) after the receipt-photo parser change (follow-up 144); selection only (dev) | `rules-baseline-v1` | `rules-baseline-v1` (no model call) | rules; thinking n/a | baseline config hash in the record, schema `receipt-v2` | 97fa183 (tree clean; run from a separate worktree) | `docling-2.159.2+models.f3c78ababc3d+child.3+src.ea111a807703+tess.ef471e75a235` (`ind+eng` for images) | CORD v2 `7f0115a`, overlay v0, seed 20261221; labels unaudited | 30 | 3 | 0.2376 (24 of 101; spread 0) | 0 (spread 0) | 0.1923, 0.0820 (spread 0) | 0.0001 s for the rules step (parse excluded; parse wall median 7.859 s per document, client-observed) | n/a | $0 | Same 30 ids as `eval-20261226-081234-447-91ec` (0.0198, under the retired schema `receipt-v1`, so the two are not re-scored against each other). 0 of 30 dead at parse (3 before), 5 of 30 predictions empty (25 of 27 before). The four parser changes shipped together, so the gain is not attributed to any one of them. All 30 re-parsed as new public-samples documents (the old parses were not read). Rules are deterministic, so the spread is 0 by construction. Still weak on line items (recall 0.0820). Record `docs/runs/eval-20261227-142603-536-caf1.json`. |
| (no record) eval attempt 2026-12-26, Gemini image mode | 2026-12-26 | Eval 0 dev screening, Gemini image mode; **stopped, no record written** | `gemini-3.6-flash` | not recorded | image-first; thinking off (model default) | `prompt_hash("image")` 9d870114… (at 76e848a) | 76e848a (tree clean at start) | n/a (no parse step) | CORD v2 `7f0115a`, overlay v0, seed 20261221 | as configured: 30 dev docs | as configured: 3 | n/a | n/a | n/a | n/a | n/a | not recorded | **Failed: stopped at the free-tier daily quota; no record.** No artefact backs a count from this attempt (calls made, errors seen), so none is given here, and no accuracy number exists. The quota's size is the vendor's statement in a 429 read the same day, recorded in `docs/research/2026-12-26-gemini-free-tier-quota.md`, not a result of this run. The adapter at 76e848a wrote no record when it stopped on quota. Since follow-up 175 (closed 2026-12-26) a stopped run writes a failure record with its own run ID (`docs/runs/stopped-eval-<id>.json`: stop class, quota id and delay, calls attempted, outcome classes; never scored or gated); none exists for this attempt and none can be made after the fact. Resumable runs and the daily-quota stop: follow-up 160, closed 2026-12-26. |
| stopped-eval-20261227-103631-848-f94c | 2026-12-27 | Eval 0 dev screening, Gemini image mode (day 1 of a resumable run); **failure record, not a result** | `gemini-3.6-flash` | `gemini-3.6-flash` (the only served model in the record) | image-first; thinking off (model default) | schema `receipt-v2` | 3476e8c (clean tree; run from a separate worktree) | n/a (no parse step) | CORD v2 `7f0115a`, overlay v0, seed 20261221 | as configured: 30 dev docs | as configured: 3 | n/a | n/a | n/a | n/a | n/a | not recorded | **Stopped at the free-tier daily quota** (HTTP 429, quota id `GenerateRequestsPerDayPerProjectPerModel-FreeTier`, retry delay 76552 s) during repeat 1 at `cord-v2-dev-0035`. Calls attempted 21 (retries of HTTP 503 replies included); predictions made 14, all with outcome `extracted`. No accuracy, latency, token or cost figure exists for this run: the failure record holds outcome classes only. The 14 answers are in the local call cache; re-running the same command resumes. Record: `docs/runs/stopped-eval-20261227-103631-848-f94c.json`. |
| label-audit-20261227-075334-959-46cc | 2026-12-27 | measurement: label audit (3.1, ADR 0016) of dev and test, deterministic internal-consistency checks of the labels; not an extraction eval and not the blind audit | n/a | n/a (no model call) | check version `label-audit-v1`; labels as released, overlay not applied | schema `receipt-v2`, normalisation `norm-v1` | b6a9b54 (tree dirty: other tracks' uncommitted edits, and the audit code itself was not yet committed; to be re-run on a clean commit) | n/a | CORD v2 `7f0115a` (both parquet files hashed, equal to the manifest), overlay v0 (not applied), no seed (every document) | 200 (100 dev, 100 test) | 1 (deterministic: `--verify` re-ran the checks with equal findings) | n/a | n/a | n/a | n/a | n/a | $0 | Documents with any finding: dev 17, test 28. With an `inconsistent` finding: dev 0, test 1 (`cord-v2-test-0071`, cash minus change is not the total; image not checked). `ambiguous`: dev 15, test 25. Problems in our mapping or normaliser (`parse_ours`): dev 3, test 3; in the label (`parse_label`): dev 1, test 0. norm-v1 misreads amounts labelled in two boxes with different values (follow-up 185). Exclusion list `evals/configs/label-exclusions-v1.json` (1 entry; opt-in, off by default). Labels stay unaudited (overlay `audited: false`). Summary `docs/evals/label-audit.md`; record `docs/runs/label-audit-20261227-075334-959-46cc.json`. |
| label-audit-20261227-084103-199-ffea | 2026-12-27 | measurement: label audit (3.1, ADR 0016) of dev and test, deterministic internal-consistency checks of the labels; not an extraction eval and not the blind audit | n/a | n/a (no model call) | check version `label-audit-v1`; labels as released, overlay not applied | schema `receipt-v2`, normalisation `norm-v1` | e45fcd3 (clean tree; same findings as the dirty-tree run `label-audit-20261227-075334-959-46cc`) | n/a | CORD v2 `7f0115a` (both parquet files hashed, equal to the manifest), overlay v0 (not applied), no seed (every document) | 200 (100 dev, 100 test) | 1 (deterministic: `--verify` re-ran the checks with equal findings) | n/a | n/a | n/a | n/a | n/a | $0 | Documents with any finding: dev 17, test 28. With an `inconsistent` finding: dev 0, test 1 (`cord-v2-test-0071`, cash minus change is not the total; image not checked). `ambiguous`: dev 15, test 25. Problems in our mapping or normaliser (`parse_ours`): dev 3, test 3; in the label (`parse_label`): dev 1, test 0. norm-v1 misreads amounts labelled in two boxes with different values (follow-up 185). Exclusion list `evals/configs/label-exclusions-v1.json` (1 entry, made from the dirty-tree run; opt-in, off by default). Labels stay unaudited (overlay `audited: false`). Summary `docs/evals/label-audit.md`; record `docs/runs/label-audit-20261227-084103-199-ffea.json`. |
| scrypt-timing-20261227-105128-377-020d | 2026-12-27 | measurement: sign-in password check timing (5.2, ADR 0021, follow-up 111), not an eval | n/a | n/a (no model call) | `sessions.verify_password` at the configured cost, scrypt N=2^15, r=8, p=3 (32 MiB per hash, computed from the parameters, not measured); a 24-character password; one warm-up call not counted; single calls, then batches of 4 calls on 4 threads (the sign-in pool) | n/a | de9ea54 (tree dirty: other tracks' uncommitted edits; `scripts/time_scrypt.py` itself not yet committed) | n/a | none (no dataset, no seed) | n/a | 9 per mode | n/a | n/a | n/a | one call: median 684.5 ms (min 676.0, max 704.3); a batch of 4 at once: median 1091.1 ms (min 708.9, max 1147.8) | n/a | $0 | On the development laptop (Windows 11, 16 logical CPUs, Python 3.12, OpenSSL 3.5; the record's `host`), not a deployment host (none exists); wall clock with other load on the machine. **The batch samples are disturbed:** the first three took 708.9 to 788.2 ms and the last six 1080.0 to 1147.8 ms, so the machine's state changed during the run; no throughput or capacity figure is drawn from it. The OWASP figures ADR 0021 quotes were not checked (no network). Record: `docs/runs/scrypt-timing-20261227-105128-377-020d.json`. |

Purpose is "published (test)" or "selection only (dev)". Only published rows may be quoted as results.

**Showcase snapshots** (ADR 0023, proposed) get a row each before the showcase is built from them: Run ID = the
snapshot's `snapshot_id` (`showcase-<UTC date>-<time>`), Purpose "showcase snapshot (S8.1), not an eval", Pipeline
SHA = its `source.commit` (and whether the tree was dirty), Docs = its document count, Notes = the registry run IDs it
names (`related_run_ids.registry`) and the dataset manifest hash; every other column n/a. `pnpm build:showcase`
refuses a snapshot whose ID or registry runs have no row here. The durations, latencies and costs the showcase pages
show are that snapshot's recorded rows and trace to this row; they are not results.

## 13. Risks and assumptions
- Free-tier limits or terms change (Gemini, Vercel). Mitigation: a provider interface, a host-agnostic static export, and this section's tripwires.
- Gemini free-tier rate limits are unpublished and may be too low for eval batches. Mitigation: measure early; run batches on the local Ollama machine.
- The remote GPU machine is offline. Mitigation: jobs wait in the durable queue and the UI stays up (ADR 0004).
- Documents carry prompt injection or parser exploits. Mitigation: treat them as untrusted data, an isolated parse worker, adversarial fixtures, a threat model (S5).
- Public datasets may not allow redistribution. Mitigation: check licences before committing any sample (D14).
- Scope creep. Mitigation: the roadmap order and small PRs.
- Procrastinate's README asks for more maintainers, and its releases can ship schema migrations. Mitigation: the thin interface, exact pinning, migrations copied into Alembic, and the hand-rolled queue as the fallback (ADR 0011).
- No S3-compatible server passes the licence check (no AGPL). Mitigation: the disk fallback behind the same interface (ADR 0013).
- Procrastinate's job table is not tenant-isolated: a compromised worker could read, forge or cancel other tenants' job rows, and so trigger, delay or cancel their stage work (the rows hold no document content). Recorded for the S5 threat model (ADR 0017).
- A parser exploit escapes its container on the development machine. Docker Desktop's VM is not a security boundary and may be able to see the Windows drives (not verified). Mitigation: public datasets only; the §9 parse controls and one document per parser process (ADR 0010, tested in 1.4); the S5 threat model decides where hostile fixtures run: a dedicated WSL2 distro, or an ephemeral host, which needs a budget ADR (ADR 0006).

## 14. Questions for senior review
1. Procrastinate was chosen (ADR 0011). Is a sweeper an acceptable fallback if jobs can't be enqueued inside our own transaction?
2. One job per stage was chosen (ADR 0012). Does the state machine (position plus stage status `retrying` or `dead`, `rejected`, reprocessing) cover the failure cases you would expect?
3. RLS from day one was chosen, with a role per service and tenant-by-tenant maintenance (ADR 0017). Is the Procrastinate job-table exception acceptable?
4. Which decision here is most likely to be wrong at 10x?

## 15. Open questions
- Final project name (before S8)
- Whether and when to run a live hosted backend (needs an ADR and a non-zero budget)
- A future cloud ADR must restate the rules deferred on 2026-12-20: managed services first, the compute stance, multi-AZ only when uptime is promised, short-lived SSO credentials, staging and canary deploys

## 16. Repo layout
Current:
```
intake/                         (local folder currently named skill-lab)
  CLAUDE.md                     rules for AI coding assistants; imports docs/STATUS.md
  LICENSE                       FSL-1.1-ALv2
  .github/                      CI, CodeQL and Dependabot (ADR 0008)
  infra/github/                 repo settings and the main ruleset as JSON, applied by apply.sh
  docs/runbooks/                bootstrap steps for anything set outside the repo
  .claude/settings.json         permission guardrails (deny secret files at any depth; allow add/commit in Bash; ask before force-add, push, repo create/edit, gh api, infra/github/apply.sh, aws, apply/destroy, long-form commit --no-verify)
  .claude/agents/reviewer.md    read-only reviewer subagent
  docs/PROJECT.md               this file
  docs/adr/                     architecture decision records
  docs/research/                research notes with sources
  docs/incidents/               postmortems
  docs/review-followups.md      review findings deferred to the section that builds each mechanism
  docs/private/                 GITIGNORED: maintainer notes
```
Product layout decided in ADR 0007 (D7): `apps/web`, `apps/api`, `packages/schemas`, `evals/`, `infra/`, a root `compose.yaml` (`name: intake`) and `.github/workflows/`. Created in 0.5 (2026-12-23), with `infra/env/*.env.example` and `.pre-commit-config.yaml`.

## 17. Going-public checklist (before the first commit for identity items, before the first push for the rest)
- [x] Secret scan of the working tree and full history (gitleaks 8.30.0: no leaks, 2026-12-23; CI repeats it on every run)
- [x] Grep the staged blobs (`git grep --cached`), not just the working tree, for private wording and secrets (2026-12-23: only generic rule text matched)
- [x] Before the first commit: branch renamed to `main`; `user.name` set; `user.email` is the GitHub noreply address (2026-12-20)
- [x] GitHub settings: "Keep my email addresses private" and "Block command line pushes that expose my email" on; two-factor authentication on (2026-12-21, reported by the maintainer)
- [ ] Committed Tailscale ACL policy uses tags only (no login emails, no tailnet IPs)
- [x] A clone without `docs/private/` starts a session cleanly (CLAUDE.md v0.6 imports only `docs/STATUS.md`, 2026-12-23)
- [ ] Guardrail test in a fresh default-mode session, then in auto mode. Must prompt: `git push --dry-run`, `git -C <repo> push --dry-run`, `git commit --dry-run -m t && git push --dry-run` (and the PowerShell `;` form), `git commit --dry-run -m t --no-verify`, `git add -f <ignored file>` (then unstage it), `bash infra/github/apply.sh x/y`. Must not prompt: `git commit --dry-run -m t`
- [x] Pre-commit hook and CI check that fail if a staged path matches `docs/private/`, a private agent file (`.claude/agents/` other than `reviewer.md`) or `.env*` (template excepted), because combined short flags such as `git add -Af` cannot be pattern-matched (0.6)
- [x] `docs/private/` and the private agent files confirmed untracked (2026-12-23)
- [x] README, ADRs, research notes and commit messages contain no private strategy (2026-12-23: grep of every commit; the two earlier commits were rewritten before the first push to drop a private agent name and a reference file name)
- [x] `LICENSE` (FSL-1.1-ALv2) added; public wording says "source-available", not "open source"
- [ ] Results registry matches published claims
- [ ] Demo links do not expose internal URLs or credentials
- [ ] Before accepting outside contributions: a CLA so the licence can still change later (ADR 0005)

## 18. History
- 2026-12-18 research notes (`docs/research/2026-12-18-*.md`) studied the earlier skill-testing concept, superseded by ADR 0001. Their findings on CI, provider choice, sandboxing and incident automation still apply.
