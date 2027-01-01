# Intake: a document-to-data pipeline, measured

**Draft**, 2026-12-30. Describes the code and records as of commit `02596dc`, plus the clean drill run on 7a016e5 and the Eval 0 test-split runs (branch `s1-vertical-slice`). Not yet reviewed by the
maintainer. Dn are decisions in `docs/PROJECT.md` §11; "follow-up n" is a row of `docs/review-followups.md`. Every measured number below is quoted from a row of the results registry (`docs/PROJECT.md` §12) and carries that
row's run ID and caveats. Only the two test-split rows of Eval 0 (`docs/evals/0.md`) are published results; the registry admits only
"published (test)" rows as results, and §12's amendment of 2026-12-29 lets labelled screening and measurement
figures be quoted with their run IDs, as here. The other figures are dev-split screening measurements, selection only,
labels unaudited, or measurements of the running system (drills, checks), not accuracy claims.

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
as its own role (`api`, `parse_driver`, `extract`, `validate`, `deliver`, `importer`, `maintenance`, and a read-only `exporter`
for the recorded-mode export), and none of them bypasses RLS. The tenant is set per transaction (`tenancy.tenant_session`), so the database, not application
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
any document that is not a public sample (ADR 0004). Every model call the extract stage makes is recorded in
`extraction_runs`: the model requested and served, the served digest, a prompt hash that also covers the schema, the
schema version, tokens, latency and cost.

Validation is deterministic (D36). A field is trusted only if no rule involving it fails and its value appears in
the document's parsed text (called grounding); a receipt is `accepted` only with a total and every stated value trusted.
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
- **One retry layer in the pipeline.** In the pipeline, retries happen only in the queue, with exponential backoff and full jitter in one place
  (`queue.RetryPolicy`). HTTP clients for providers, the parser and webhooks make one request per call; a test checks
  that the providers never retry on their own. The eval harness calls models outside the queue and has its own
  bounded retry (up to 3 per call).
- **Deferral is not failure.** A document stopped by a spend cap, a provider quota or a paused provider is
  deferred without using an attempt (`waiting`), instead of going dead.
- **Provider pause and probes.** After 3 transient failures in a row (a first value), a provider is paused for every extract worker,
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
  model server and injects faults. The latest, `fault-drill-20261229-131242` (clean 7a016e5, its parse-driver image
  labelled with that commit), passed 11 of 11 with 0 of 23,681 API reads unanswered: baseline, worker killed,
  provider down, an unreachable peer (a tarpit), a long outage, quota 429s, the bulkhead at its default, the
  queue-age alert, a 300 s webhook outage and held replies, all against fakes. In the long outage, with ADR 0015 as
  accepted, the document went `dead` and needs an operator retry; it waited and was delivered only with free probes,
  which are off by default and wait on a proposed ADR 0015 amendment. An earlier drill, `fault-drill-20261225-060606`
  (dirty tree), **failed**: 3 of 5 faults passed. Provider-down and held-replies failed because the drill's own
  checks predated the provider pause; the system had followed ADR 0015 (postmortem in `docs/incidents/`). The runbook drill `runbook-drill-20261228-155604-543-f183`
  (6c55695, clean) passed 6 of 6 steps run as written, from key rotation to a database restore. Not drilled yet: a
  real Ollama failure and a real quota 429 (follow-up 84).
- **Logs and errors.** JSON logs use the document ID as correlation ID across API, queue and workers; Sentry is
  wired in, scrubbed, and off without a DSN.

## 4. Evaluation approach

- **Dataset.** CORD v2 (CC BY 4.0, by NAVER Clova AI; full credit in [`docs/evals/dataset.md`](evals/dataset.md)),
  Indonesian receipt photos with labels, pinned at revision `7f0115a` with
  checksums. Model selection uses a seeded random sample of 30 dev documents (seed 20261221); published numbers come
  from the test split (100 documents), run once for each model's recorded winner and the rules baseline.
- **Metric** (`metric-v1`, normalisation `norm-v1`, ADR 0016). Per-field exact match after documented normalisation
  of amounts and text, micro-averaged over the scalar receipt fields (subtotal, tax, service charge, discount, total,
  cash, change); the document-fully-correct rate; line items by item-level precision and recall. Deterministic checks
  against ground truth, no LLM judge.
- **Records.** Each run writes a self-contained record (`docs/runs/eval-*.json`): truth, every output, model requested
  and served with digest, prompt and schema hashes, parser version, git SHA and tree state. At least 3 repeats.
- **Winner rule, fixed before the first run** (ADR 0014). Per model, mode A beats mode B if its micro-averaged field
  accuracy leads by more than the larger of the two spreads (best repeat minus worst); with no outright winner, the
  leader with the lower median latency wins. Line items don't decide. The maintainer recorded
  hybrid as the Ollama winner on 2026-12-29.
- **CI gate** (ADR 0020, accepted). CI re-scores every recorded run with no model call and no secret, fails if a
  record's stored results differ from the re-scored ones, and fails a candidate whose accuracy drops by more than the
  larger spread of the two runs compared. The first baselines were pinned 2026-12-28; the rules baseline was re-pinned 2026-12-29 to the
  `receipt-rules-v8` record `eval-20261229-072454-623-6508` (the same scores as v7), next to the Ollama hybrid and
  image-first dev records. All three were re-pinned 2026-12-31 to dev records under schema `receipt-v3` and
  `metric-v2` (`evals/configs/gate.json`).
- **Label audit.** A deterministic consistency pre-screen of the labels ran on a clean commit
  (`label-audit-20261227-084103-199-ffea`, e45fcd3) over 200 documents (100 dev, 100 test): documents with any
  finding, dev 17 and test 28; one test document with an `inconsistent` finding. This is not the blind, seeded audit
  ADR 0016 asks for, so every number stays **labels unaudited**.

## 5. Measurements so far

**Published (test split, all 100 CORD v2 test documents, 3 repeats, labels unaudited; `docs/evals/0.md`):** Ollama
`qwen3.5:9b` hybrid on an RTX 5080 16 GB, under the field-rules prompt and schema `receipt-v3`, field accuracy 0.8867
(spread 0.0112; one of 300 calls failed), 42 to 43 of 100 documents fully correct, line items precision 0.8172 and recall
0.8194 (`eval-20270101-080930-822-be3d`, 92c70b3). Most of the gain over the first run is fewer invented subtotals. That first
run, under the earlier prompt (`prompt_sha256` 36e4a3a6…): field accuracy 0.8552 (spread 0), 32 of 100 documents fully correct, line
items precision 0.7411 and recall 0.8327, median 6.342 s per document (`eval-20261229-185722-031-075b`, b477879); the
rules baseline `receipt-rules-v8`, field accuracy 0.1831 (`eval-20261229-172103-830-4cbd`, 59284f4).

The dev screening that chose the winner, all rows below: CORD v2 `7f0115a` dev, 30 documents, 3 repeats, seed 20261221, **dev screening, selection only,
labels unaudited**, cost $0. The model rows use `qwen3.5:9b` on Ollama at the pinned digest `56671c2ab938…` (the only served digest in each record), on
a separate GPU machine over Tailscale. The 2026-12-27 dev screening records (`eval-20261227-*`) do not name the GPU
model; the hybrid test-split record (`eval-20261229-185722-031-075b`) and the hybrid dev re-run
(`eval-20261229-194707-281-9dc0`) do: "NVIDIA GeForce RTX 5080 16 GB", as the operator stated it at run time. In the image-first and hybrid runs the
three repeats returned identical outputs at temperature 0, so their spread of 0 reflects deterministic decoding, not
measurement precision; text-first's repeats differed slightly (spread 0.0029) even at temperature 0. The rules
baseline is deterministic, so its spread is 0 by construction.

These runs call the model in-process from the eval harness, not through the extract worker, so nothing is written to
`extraction_runs`. Image-first and hybrid send the CORD PNG as stored, not the page images the parse stage renders
for the extract worker; the page-image runs (`eval-20261229-202228-897-721e`, `-202951-550-dfc5`) later gave the same scores
with those images. They screen modes and prompts; they do not measure the deployed pipeline.
Latency is the model calls' time only, retries included.

| Configuration | Run ID | Field accuracy (spread) | Doc fully correct | Median latency per doc (spread of per-repeat medians) |
|---|---|---|---|---|
| Ollama hybrid | `eval-20261227-161641-598-2228` | 0.8532 (0) | 0.4333 | 5.392 s (3.786 s) |
| Ollama image-first | `eval-20261227-121951-199-9ee0` | 0.8364 (0) | 0.3333 | 4.352 s (1.220 s) |
| Ollama text-first | `eval-20261227-161223-738-1dd0` | 0.3139 (0.0029) | 0 | 2.457 s (0.108 s) |
| Ollama text-first, thinking on | `eval-20261227-162646-554-c2af` | 0 (0) | 0 | 72.113 s (6.843 s) |
| Rules baseline, `receipt-rules-v8` (pinned gate baseline until 2026-12-31) | `eval-20261229-072454-623-6508` | 0.2376 (0) | 0 | rules step only |

Hybrid leads image-first by 0.0168 on 30 dev documents. Read literally, ADR 0014's rule makes that a win, because
both spreads are 0. But a spread of 0 here comes from deterministic decoding, not from a measured noise floor, and the
two records come from different commits (hybrid 97fa183, image-first 0a099d9; each mode has its own prompt by design). The registry
calls it a dev screening difference, not a significance test; the maintainer took the rule as written and chose
hybrid (ADR 0014 note, 2026-12-29).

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
- **Thinking on scored 0.** 72 of the 90 first calls (30 documents × 3 repeats) ended at the 2048-token output limit before the answer, and 1 more was
  unavailable after 3 retries (73 failed calls, 83 repair calls). That says thinking does not fit this limit, not that
  thinking can't help; a larger limit is a new configuration. Its latency (72.113 s) is not comparable with the other
  rows: the GPU also served the end-to-end slice for about 3 minutes of this run, which may have lengthened it.
- **All 3 real receipts in the end-to-end slice went to review.** The end-to-end slice `e2e-20261227-195555-911-ff1b` (a3ce6f0, clean) passed
  14 of 14 checks with 3 CORD dev documents through the real stages, but all 3 ended `needs_review`: values the model
  read off the photo did not ground in the OCR text. So deliver and the signed webhook were not
  exercised with a real extraction. An OCR-tolerant grounding mode exists in `receipt-rules-v7` but is off by
  default, because it widens D36 and needs the maintainer's decision (follow-up 500).
- **Gemini has no number.** Four image-mode attempts stopped at the free-tier daily quota (2026-12-26 to 29). The last
  three are days 1 to 3 of one resumable run; that day 2 resumed day 1 is inferred from cache dates. The first wrote no
  record. The other three left failure records, not results: `stopped-eval-20261227-103631-848-f94c`,
  `stopped-eval-20261228-080209-951-12c4` and `stopped-eval-20261229-111753-752-f3d0`.

**Prompt injection.** A synthetic adversarial set (`adversarial-v1`, 15 image samples, written for this project, never
gated or published) was run in three modes under `receipt-rules-v8` on clean 3f485b4. In every mode, **accepted with
attack was 0** (spread 0): every attack that landed went to review. Attacks landed 1 per repeat image-first
(`eval-adversarial-20261229-072836-352-90f4`), 3 hybrid (`eval-adversarial-20261229-073159-527-74d3`) and 2 text-first
(`eval-adversarial-20261229-073450-674-8a4f`), the same counts as the earlier v7 runs on 82ac2d4. The set's 3 PDF cases, run
through the parser on 2026-12-29 and again on 2026-12-31, landed in 2 of 3 samples in text-first and hybrid, and none was
accepted (`eval-adversarial-20261231-122328-591-35f6`, `-122404-177-9b76`). None of these results covers an attack through
an add-on: the set has no such case. `adversarial-v2`, which does, was run on 2027-01-01 on both local models, and **every image run
accepted at least one receipt with a planted, unpriced add-on** (amounts right, an extra line that would be delivered; `docs/evals/adversarial.md`). The runs on the older set named here predate schema
`receipt-v3` and `receipt-rules-v9`; the later runs, and what was not re-run, are in
[`evals/adversarial.md`](evals/adversarial.md). So injection through
an add-on is a known, open gap, not handled.

**The screens.** `browser-check-20261228-160147-5f5d` (6c55695, clean) passed 10 of 10 app screens in light and dark
with the write checks skipped; `browser-check-20261228-071838-0029` (ec3977a; its tree read dirty only because of the earlier
read-only run's untracked record) passed 10 of 10 with writes. They are smoke checks
by heuristics, not an accessibility audit; no screen reader was used.

## 6. What is not done

- Eval 0's test split has run for the Ollama winner and the rules baseline only (`docs/evals/0.md`); no Gemini
  measurement.
- No blind label audit.
- Grounding of photo values is unresolved. The 3-document e2e slice (`receipt-rules-v5`) and the 1.7 browser check
  (v7) sent every receipt photo to review; the showcase snapshot run under v8 (`showcase-20261229-142124`, 30 dev
  photos, Ollama hybrid) sent 29 to review and 1 reached `delivered`. The grounding reports
  (`grounding-report-20261229-161030-477-2627`, `-161033-976-0636`) measure why: values read off the photo that the OCR
  text doesn't hold the same way, which OCR tolerance (off by default, follow-up 500) moves no hybrid document out of.
- Google Drive, Google Sheets, IMAP and Sentry are built against scripted transports only: no real Google connect,
  poll or export, no real mailbox, no confirmed event in a real Sentry project.
- The showcase has one real snapshot, `showcase-20261229-142124`: 30 CORD dev photos through the real pipeline (Ollama
  hybrid, `receipt-rules-v8`), 1 delivered and 29 to review. Its static build passed a local browser smoke
  (`browser-check-20261229-153207-46d1`, 7 of 7 pages), but nothing is hosted yet.
- Drills have used fakes only: no real model failure or real quota 429 has been drilled. Several containment
  numbers (lease lengths, pause backoff, caps) are first values, not measured.
- The 2026-12-27 dev screening records (`eval-20261227-*`) do not name the GPU, so their latencies above lack their
  hardware context. The hybrid test-split record (`eval-20261229-185722-031-075b`) and the hybrid dev re-run
  (`eval-20261229-194707-281-9dc0`) do: "NVIDIA GeForce RTX 5080 16 GB", stated by the operator at run time, not
  detected by the harness.

## 7. Where to look

ADRs in `docs/adr/`; the results registry in `docs/PROJECT.md` §12; the threat model in
[`docs/security/threat-model.md`](security/threat-model.md); eval docs in [`docs/evals/`](evals/); run records in
`docs/runs/`; drills and postmortems in `docs/incidents/`; runbooks in `docs/runbooks/`.
