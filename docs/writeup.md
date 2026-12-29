# Intake: a document-to-data pipeline, measured

**Draft**, 2026-12-29. Describes the code at commit `53a92c1` (branch `s1-vertical-slice`). Not yet reviewed by the
maintainer. Every measured number below is quoted from a row of the results registry (`docs/PROJECT.md` §12) and carries that
row's run ID and caveats. **None of them is a published result**: the registry admits only "published (test)" rows as
results, and no test-split run exists yet. They are dev-split screening measurements, selection only, labels
unaudited, or measurements of the running system (drills, checks), not accuracy claims.

## 1. The problem

Turning a document into structured data has three parts that are easy to demonstrate and hard to make dependable:
read the document, extract fields, and decide which values can be trusted without a person looking. Parsers return
noise on photos; models are slow, rate-limited or briefly down; and a model sometimes returns a plausible value that
is not on the page.

Intake takes a receipt (the only document type in the MVP, D35) by API upload or as an email attachment, parses it
in a sandbox, extracts a structured receipt with an LLM or a deterministic rules baseline, checks every value with
deterministic rules, sends anything it cannot confirm to a review queue, and delivers accepted receipts through
signed webhooks. An eval harness measures per-field accuracy on a public dataset and gates changes in CI.

**Prior art.** None of this is new as a capability. Commercial intelligent document processing services exist, and
so do open-source tools and pipelines: Unstract, Paperless-ngx, Docling and docling-serve. The parts Intake is built
from are existing projects too: Docling and Tesseract for parsing, Procrastinate for jobs, the Standard Webhooks
specification (Svix offers the same as a service). Intake claims no novelty. The work is in the reliability
engineering, in measuring accuracy honestly, and in making every run reproducible from its record.

## 2. Architecture

Intake is a modular monolith: one FastAPI codebase, one Postgres 17 database for data, job queue and outbox, and a
local S3-compatible object store (SeaweedFS). The diagram with trust boundaries is in
[`docs/architecture.md`](architecture.md).

### Stages and the document state machine

```
upload / email ──► received ──parse──► parsed ──extract──► extracted ──validate──► accepted ──deliver──► delivered
                                                                          └──► needs_review ──approve──► accepted
                                                                                            └──reject───► rejected
```

Each stage is its own job on its own queue, run by its own worker process connecting as its own database role
(ADRs 0011, 0012). A document's position (where it is) is kept apart from its stage status (`ok`, `retrying`,
`waiting`, `dead`), so a stage can wait on a paused provider without the document appearing stuck or failed. A
reprocess starts a new generation of the document; every job, artefact and review task carries the generation, so
work from a superseded generation can't overwrite a newer result.

The queue is Procrastinate on the same Postgres, behind one module (`intake_api.queue`). `enqueue` runs inside the
caller's transaction, so a job exists exactly when the state change that needs it commits: the transactional outbox
property, with no second datastore. The stage runner splits each job into a short start transaction, the work with
no transaction open (none is ever held across a network call), and one guarded finishing transaction that checks the
transition table and the generation before it writes.

### Tenancy by row-level security

Every tenant-owned table has forced row-level security from the first migration (ADR 0017). Each service connects
as its own role (`api`, `parse_driver`, `extract`, `validate`, `deliver`, `importer`, `maintenance`), and none of
them bypasses RLS. The tenant is set per transaction (`tenancy.tenant_session`), so the database, not application
code, decides which rows exist; another tenant's document is a 404. Foreign keys are tenant-composite. Public dataset documents live in a `public-samples` tenant in which
only the `importer` role can create documents and which the `api` role cannot touch, and `is_public_sample` is a column the database generates, so no API caller can set
it. An RLS matrix test checks each role against each table, with negative cases, against real Postgres.

### The sandboxed parser

Untrusted files are parsed by Docling and Tesseract in an isolated container (ADR 0010). A trusted parse driver
sends the bytes over an internal-only network whose only peer is the driver; the parser holds no secrets and has no
egress. Its supervisor runs as root with only `SETUID`,
`SETGID` and `KILL`; each document is parsed by a fresh child process as a non-root user with no capabilities, on a
read-only root filesystem, with CPU, memory, process and time limits, and temporary directories are emptied between
children. The driver validates the parser's reply as untrusted data before storing text, layout and page images as
artefacts. The Docker socket is never mounted.

### Extract, validate, review

The extract stage turns parsed text, the page image, or both (the text-first, image-first and hybrid modes) into a
`Receipt` defined in Pydantic. Document text is quoted inside delimiters as data, never as instructions. A provider
router is the data guard: a provider whose terms allow human review of content (the Gemini free tier) is refused for
any document that is not a public sample (ADR 0004). Every model call is recorded in `extraction_runs` with the model
requested and served, the served digest, the prompt and schema hashes, tokens, latency and cost.

Validation is deterministic (D36). A field is trusted only if no rule involving it fails and its value appears in
the parsed text the extraction cites; a receipt is `accepted` only with a total and every stated value trusted.
Anything else is `needs_review` and gets a review task. The model's own confidence is not collected. The rules are
pure functions, so the eval harness re-scores recorded outputs offline with the same code. Review hands out the
oldest open task with `FOR UPDATE SKIP LOCKED`, keeps each edit as an audit row beside the model's untouched output,
and approves only the generation the reviewer saw.

### Outbox and signed webhooks

Acceptance enqueues the deliver job in the same transaction, so the job is the outbox entry (ADR 0018). Each attempt
is signed to the Standard Webhooks spec with a stable `webhook-id` for de-duplication, re-checks the URL against SSRF
and connects only to the addresses it checked. Only the `deliver` role can read signing secrets. The signature proves
where an event came from, not that its values are safe: every value was read from a document.

`POST /emails`, an IMAP poller, a Google Drive poller and a Google Sheets exporter are built on the same functions;
section 6 says what none of them has done yet.

## 3. Reliability engineering

The failure strategy (ADR 0015) is that one bad document or one bad provider never takes the application down, and
that the UI reads state from the database only, so a provider outage degrades processing and never the screens.

- **Idempotency.** Uploads take an `Idempotency-Key`, email attachments get one from hashes of the Message-ID and
  attachment, job keys include the generation, and a harmless duplicate job ends as a logged success.
- **One retry layer.** Retries happen only in the queue, with exponential backoff and full jitter in one place
  (`queue.RetryPolicy`). HTTP clients for providers, the parser and webhooks make one request per call; a test checks
  that the providers never retry on their own.
- **Deferral is not failure.** A document stopped by a spend cap, a provider quota or a paused provider is
  deferred without using an attempt (`waiting`), instead of going dead.
- **Provider pause and probes.** After transient failures in a row, a provider is paused for every extract worker,
  with the state in Postgres. When the pause ends, one caller takes a probe lease and makes the only call; success
  ends the pause, a transient failure pauses again with a longer backoff. A paused provider shows as `degraded` in
  `/healthz/ready` and in the runs API. On the maintainer's decision, a 429 that names a per-day quota pauses the
  provider at once, for the bounded delay the reply gives. There is no failover between models: a document never silently moves to another
  model.
- **Slot leases.** The per-provider concurrency cap holds across worker processes: each call holds a slot lease in
  Postgres, taken and released in short transactions and renewed while the call runs, so a killed worker's slot
  frees itself. (The renewal and some related changes are in a proposed ADR 0015 amendment, awaiting the maintainer.)
- **Spend caps.** Per-run and per-day model-spend caps are enforced in code before every call. The per-day hold is
  reserved atomically in Postgres, so concurrent extract processes can't pass the cap together. The per-run cap
  currently spans an extract worker's life; what a "run" should be is an open decision (follow-up 177). The budget is
  $0; every registry row that records a cost records $0, and the Gemini attempts (free tier) recorded no cost.
- **Dead letters.** A stage that uses up its attempts is `dead` and needs a manual retry; the sweeper re-enqueues a
  stage that has lost its job, stalled jobs from dead workers are retried, and an alert fires when a stage's oldest
  due job waits too long.
- **Drills and runbooks.** `scripts/fault_drill.py` runs the real workers against a scratch database with a fake
  model server and injects faults. The first clean-commit drill, `fault-drill-20261227-084148` (7b91c41), passed
  5 of 5 (baseline, worker killed, provider down with the pause, webhook 500, held replies). An earlier drill,
  `fault-drill-20261225-060606`, **failed 3 of 5** because its own checks predated the provider pause; the system
  had followed ADR 0015 (postmortem in `docs/incidents/`). The runbook drill `runbook-drill-20261228-155604-543-f183`
  (6c55695, clean) passed 6 of 6 steps run as written, from key rotation to a database restore. Not drilled yet: a
  real Ollama failure, a real quota pause, the queue-age alert (follow-up 84).
- **Logs and errors.** JSON logs use the document ID as correlation ID across API, queue and workers; Sentry is
  wired in, scrubbed, and off without a DSN.

## 4. Evaluation approach

- **Dataset.** CORD v2 (CC BY 4.0), Indonesian receipt photos with labels, pinned at revision `7f0115a` with
  checksums. Model selection uses a seeded random sample of 30 dev documents (seed 20261221); published numbers are to
  come from the test split, which no model run has touched.
- **Metric** (`metric-v1`, normalisation `norm-v1`, ADR 0016). Per-field exact match after documented normalisation
  of amounts and text, micro-averaged over the scalar receipt fields (subtotal, tax, service charge, discount, total,
  cash, change); the document-fully-correct rate; line items by item-level precision and recall. Deterministic checks
  against ground truth, no LLM judge.
- **Records.** Each run writes a self-contained record (`docs/runs/eval-*.json`): truth, every output, model requested
  and served with digest, prompt and schema hashes, parser version, git SHA and tree state. At least 3 repeats.
- **Winner rule, fixed before the first run** (ADR 0014). Per model, mode A beats mode B if its micro-averaged field
  accuracy leads by more than the larger of the two spreads (best repeat minus worst); with no outright winner, the
  leader with the lower median latency wins. Line items don't decide. No winner decision is recorded yet.
- **CI gate** (ADR 0020, accepted). CI re-scores every recorded run with no model call and no secret, fails if a
  record's stored results differ from the re-scored ones, and fails a candidate whose accuracy drops by more than the
  larger spread of the two runs compared. The first baselines were pinned 2026-12-28; the rules baseline was re-pinned 2026-12-29 to the
  `receipt-rules-v8` record `eval-20261229-072454-623-6508` (the same scores as v7), next to the Ollama hybrid and
  image-first dev records.
- **Label audit.** A deterministic consistency pre-screen of the labels ran on a clean commit
  (`label-audit-20261227-084103-199-ffea`, e45fcd3) over 200 documents (100 dev, 100 test): documents with any
  finding, dev 17 and test 28; one test document with an `inconsistent` finding. This is not the blind, seeded audit
  ADR 0016 asks for, so every number stays **labels unaudited**.

## 5. Measurements so far

All rows below: CORD v2 `7f0115a` dev, 30 documents, 3 repeats, seed 20261221, **dev screening, selection only,
labels unaudited**, cost $0. The model is `qwen3.5:9b` on Ollama at the pinned digest `56671c2ab938…` (the only served digest in each record), on
a separate GPU machine over Tailscale. The records do not name the GPU model. In the image-first and hybrid runs the
three repeats returned identical outputs at temperature 0, so their spread of 0 reflects deterministic decoding, not
measurement precision; text-first's small spread mostly reflects the same. The rules baseline is deterministic, so
its spread is 0 by construction.

| Configuration | Run ID | Field accuracy (spread) | Doc fully correct | Median latency per doc |
|---|---|---|---|---|
| Ollama hybrid | `eval-20261227-161641-598-2228` | 0.8532 (0) | 0.4333 | 5.392 s (per-repeat spread 3.786 s) |
| Ollama image-first | `eval-20261227-121951-199-9ee0` | 0.8364 (0) | 0.3333 | 4.352 s (per-repeat spread 1.220 s) |
| Ollama text-first | `eval-20261227-161223-738-1dd0` | 0.3139 (0.0029) | 0 | 2.457 s (per-repeat spread 0.108 s) |
| Ollama text-first, thinking on | `eval-20261227-162646-554-c2af` | 0 (0) | 0 | 72.113 s (per-repeat spread 6.843 s) |
| Rules baseline, `receipt-rules-v7` | `eval-20261228-085703-980-9310` | 0.2376 (0) | 0 | rules step only |

Hybrid leads image-first on dev, but the two records come from different commits and prompts; the registry calls it
a dev screening difference, not a significance test.

**Negative results**, reported as plainly as the positive ones:

- **The first rules run failed at the parse step.** `eval-20261226-081234-447-91ec` (02f4a28) scored field accuracy
  0.0198 (2 of 101 fields; spread 0). 3 of 30 documents died at parse: the parser answered, and the driver refused
  each reply as too large, most likely a page image over the driver's bound. Of the 27 parsed, 6 had empty text and
  most of the rest was OCR noise, so 25 of 27 predictions were empty. After parser changes (follow-up 144), the same
  30 documents gave 0 dead at parse (3 before) and 5 of 30 empty predictions (25 of 27 before), with field accuracy
  0.2376 (24 of 101; `eval-20261227-142603-536-caf1`). The two runs were scored under different schema versions
  (`receipt-v1`, since retired, and `receipt-v2`) and are not re-scored against each other, so the two accuracies are
  not a like-for-like delta; the comparable change is in the dead and empty counts. The changes shipped together,
  so the gain is not attributed to any one of them. Line-item recall is still 0.0820.
- **Text-first is far below the image modes** (0.3139 against 0.8364 and 0.8532): on these photos the OCR text loses
  too much.
- **Thinking on scored 0.** 72 of 90 calls ended at the 2048-token output limit before the answer, and 1 more was
  unavailable after 3 retries (73 failed calls, 83 repair calls). That says thinking does not fit this limit, not that
  thinking can't help; a larger limit is a new configuration. Its latency (72.113 s) is not comparable with the other
  rows: the GPU also served the end-to-end slice for about 3 minutes of this run, which may have lengthened it.
- **Every real receipt went to review.** The end-to-end slice `e2e-20261227-195555-911-ff1b` (a3ce6f0, clean) passed
  14 of 14 checks with 3 CORD dev documents through the real stages, but all 3 ended `needs_review`: values the model
  read off the photo did not ground in the OCR text (follow-up 353). So deliver and the signed webhook were not
  exercised with a real extraction. An OCR-tolerant grounding mode exists in `receipt-rules-v7` but is off by
  default, because it widens D36 and needs the maintainer's decision (follow-up 500).
- **Gemini has no number.** Three image-mode attempts stopped at the free-tier daily quota (2026-12-26, 27 and 28;
  the last two are days 1 and 2 of one resumable run). The first wrote no record; the other two left failure records,
  not results: `stopped-eval-20261227-103631-848-f94c` and `stopped-eval-20261228-080209-951-12c4`.

**Prompt injection.** A synthetic adversarial set (`adversarial-v1`, 15 image samples, written for this project, never
gated) was run in three modes on clean 82ac2d4. In every mode, **accepted with attack was 0** (spread 0): every
attack that landed went to review. Attacks landed 1 per repeat image-first
(`eval-adversarial-20261228-145706-328-47e3`), 3 hybrid (`eval-adversarial-20261228-150833-294-9a8f`) and 2 text-first
(`eval-adversarial-20261228-151157-726-c5fd`). The set's 3 PDF cases need the parser and have not run. This is "no
accepted attack under these tests", not a claim that injection is handled.

**The screens.** `browser-check-20261228-160147-5f5d` (6c55695, clean) passed 10 of 10 app screens in light and dark
with the write checks skipped; `browser-check-20261228-071838-0029` passed 10 of 10 with writes. They are smoke checks
by heuristics, not an accessibility audit; no screen reader was used.

## 6. What is not done

- No test-split number, so no published accuracy figure and no Eval 0 write-up. No Gemini measurement.
- No winner decision under the ADR 0014 rule, and no blind label audit.
- Grounding of photo values (follow-up 353) is unresolved: as deployed, every real receipt photo goes to review, and
  the delivery path has not carried a real extraction.
- Google Drive, Google Sheets, IMAP and Sentry are built against scripted transports only: no real Google connect,
  poll or export, no real mailbox, no confirmed event in a real Sentry project.
- The showcase has no real snapshot; the landing page is built from a synthetic fixture only, and nothing is hosted.
- Drills have not covered a real model failure, a real quota pause or the queue-age alert. Several containment
  numbers (lease lengths, pause backoff, caps) are first values, not measured.
- The records do not name the GPU model, so the latencies above lack their hardware context.

## 7. Where to look

ADRs in `docs/adr/`; the results registry in `docs/PROJECT.md` §12; the threat model in
[`docs/security/threat-model.md`](security/threat-model.md); eval docs in [`docs/evals/`](evals/); run records in
`docs/runs/`; drills and postmortems in `docs/incidents/`; runbooks in `docs/runbooks/`.
