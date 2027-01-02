# Architecture

What the code in this repository runs, on the development machine (no deployed environment exists yet). The Google
Drive poller, the Google Sheets exporter and the IMAP poller are built and tested against scripted transports only:
none has yet called Google or reached a real mail server (follow-ups 147, 166, 193).
A modular monolith: one FastAPI codebase (`apps/api`) whose API process and stage workers each run as their own
database role, one Postgres database for data, queue and outbox, and a local S3-compatible object store. Module paths
are relative to `apps/api/src/intake_api/` unless they start with a top-level folder. ADRs are in `docs/adr/`;
"D" numbers are the decision list in `docs/PROJECT.md` §4. The threat model per boundary is
[`docs/security/threat-model.md`](security/threat-model.md).

## Diagram

Dashed boxes are trust boundaries. Everything that crosses into the trusted services from outside (requests, files,
emails, Drive files, mail fetched over IMAPS, Google API replies, model replies, webhook replies) is treated as
untrusted data.

```mermaid
flowchart LR
  subgraph outside["Outside: untrusted callers, content and receivers"]
    browser["Browser"]
    client["API client<br/>(API key)<br/>files and .eml messages"]
    receiver["Webhook receivers"]
    google["Google APIs<br/>(OAuth, Drive, Sheets)"]
    mail["Mail server (IMAPS)"]
  end

  subgraph host["Trusted services: one database role per process (none for the web app)"]
    web["Web app<br/>Next.js, server-side calls only,<br/>no database role"]
    api["API (role api)<br/>uploads, /emails, results, review,<br/>webhooks, runs, auth"]
    subgraph pg["Postgres 17: forced RLS on every tenant table"]
      data[("Tenant data<br/>documents, stage runs, extraction runs,<br/>validation, review, deliveries,<br/>keys, sessions, provider pauses,<br/>Drive, IMAP and Sheets state")]
      queue[("Job queue (Procrastinate)<br/>one queue per stage")]
    end
    store[("Object store (SeaweedFS S3)<br/>uploads, artefacts<br/>keys tenant/sha256")]
    driver["Parse driver (role parse_driver)<br/>intake-worker parse"]
    extract["Extract worker (role extract)<br/>provider router, spend caps,<br/>provider pause, rules baseline"]
    validate["Validate worker (role validate)<br/>deterministic rules"]
    deliver["Deliver worker (role deliver)<br/>signed webhook outbox,<br/>sheet_exports outbox rows"]
    maint["Maintenance worker (role maintenance)<br/>sweeper, stalled jobs, cleanup, queue age,<br/>rate-limit pruning, orphan sweep"]
    drivepoll["Drive poller (role api)<br/>intake-worker drive"]
    imappoll["IMAP poller (role api)<br/>intake-worker imap"]
    sheetsexp["Sheets exporter (role deliver)<br/>intake-worker sheets"]
    cli["Operator CLIs (role migrator)<br/>intake-db, intake-keys, intake-users, intake-tenants;<br/>intake-import, intake_evals publish (role importer);<br/>export_recorded.py (role exporter)"]
  end

  subgraph sandbox["Sandbox: internal network 'parse', no egress, no secrets"]
    parser["Parser<br/>Docling and Tesseract,<br/>non-root child per document"]
  end

  subgraph models["Model providers"]
    gemini["Gemini API<br/>(third party; may allow<br/>human review of content)"]
    ollama["Ollama on the GPU machine<br/>(over Tailscale)"]
  end

  browser -->|"session cookie on the web origin"| web
  browser -->|"OAuth connect and callback"| api
  web -->|"Bearer session token"| api
  client -->|"POST /documents, POST /emails"| api
  api --> data
  api -->|"enqueue in the same transaction"| queue
  api -->|"write uploads, read artefacts (page images, layout)"| store
  api -->|"OAuth code exchange, folder list"| google
  queue --> driver
  queue --> extract
  queue --> validate
  queue --> deliver
  driver -->|"own role, tenant set per transaction"| data
  extract -->|"own role, tenant set per transaction"| data
  validate -->|"own role, tenant set per transaction"| data
  deliver -->|"own role, tenant set per transaction"| data
  driver -->|"read uploads, write artefacts"| store
  driver -->|"document bytes only"| parser
  parser -->|"parse result only"| driver
  extract -->|"read artefacts"| store
  extract -->|"text (and page images)"| gemini
  extract -->|"text (and page images)"| ollama
  validate -->|"read artefacts"| store
  deliver -->|"HTTPS, Standard Webhooks signature"| receiver
  maint --> queue
  maint --> data
  maint -->|"list, delete orphans"| store
  drivepoll -->|"list, download"| google
  drivepoll -->|"write uploads"| store
  drivepoll --> data
  imappoll -->|"IMAPS fetch"| mail
  imappoll -->|"write uploads"| store
  imappoll --> data
  sheetsexp --> data
  sheetsexp -->|"append rows"| google
  cli --> data
  cli -->|"intake-import: write uploads"| store

  style outside stroke-dasharray: 5 5
  style sandbox stroke-dasharray: 5 5
  style models stroke-dasharray: 5 5
```

Not drawn: the eval harness (`evals/`), which runs outside the request path, and Sentry (S7.1; errors and sampled
traces from the API, the workers and the web app, scrubbed; `docs/runbooks/sentry.md`), which nothing in the pipeline
waits on. Delivery of events to a real Sentry project is not yet confirmed (follow-up 153).

## Components

**Web app** (`apps/web`; D37, ADR 0021). Next.js App Router pages that read state through the API only, never
from the database, so a provider outage degrades processing and never the UI (CLAUDE.md §5). Every API call is made
server-side (`apps/web/src/lib/api.ts`, `lib/review.ts`, `lib/runs.ts`); the API URL never reaches the browser. The
web app holds no secret and no database role: after sign-in it keeps the opaque session token in an HttpOnly cookie
on its own origin and forwards it as `Authorization: Bearer` (`lib/auth.ts`). `src/proxy.ts` sends pages without a
session to `/sign-in` when `INTAKE_WEB_REQUIRE_SIGN_IN=1`; that is navigation, and the API makes the access decision.

**API** (`app.py`, ADR 0019, ADR 0021). FastAPI routers: `documents.py` (upload with `Idempotency-Key`, list, read,
retry, reprocess), `uploads.py` (the file type comes from the bytes only), `email_intake.py`, `results.py`,
`review.py`, `webhooks.py`, `runs.py`, `sessions.py`, `health.py`, `drive.py` and `sheets.py` (connect, callback,
status), `imap.py` (status only), `page_images.py` (page images and layout for review), `overview.py`,
`eval_results.py`, and `GET /whoami` (`documents.identity_router`). A caller is a tenant through an API key
(`apikeys.py`: only the key's SHA-256 is stored), a web session (`sessions.py`), or, on loopback only, the local-dev
tenant. Every query runs in a tenant session (`tenancy.py`, `tenant_session`), so RLS decides what exists. An upload
stores the bytes, then creates the document and its parse job in one transaction.

**Postgres, tenancy and migrations** (`schema.py`, `tenancy.py`, `dbadmin.py`, `apps/api/migrations/versions/`;
ADR 0009, ADR 0017). Alembic migrations, run as `migrator`, are the source of truth for tables, RLS policies and grants;
`schema.py` mirrors the columns for SQLAlchemy Core. Every tenant table has forced RLS from the migration that creates
it, and every service connects as its own role, none with `BYPASSRLS`; `migrator` owns the schema and runs the admin
CLIs, and `exporter` is a read-only login for the recorded-mode export (migration 0026). The `public-samples` tenant
holds dataset documents and is hidden from the `api` role by a restrictive policy (migration
`0009_api_not_public_samples.py`).

**Queue and stage runner** (`queue.py`, `stages.py`, `worker.py`; ADR 0011, ADR 0012, ADR 0015). Procrastinate on the
same Postgres; `queue.py` is the only module that imports it. `enqueue` runs inside the caller's transaction, so a job
exists exactly when the state change that needs it commits (the outbox property). `StageRunner` runs each job in
three steps, start, work with no transaction open, and one guarded finishing transaction, following the transition
table `stages.TRANSITIONS`. Retries use exponential backoff with full jitter in one place (`queue.RetryPolicy`); a
deferral (`queue.Deferred`) reschedules without using an attempt, until the stage has waited `StageRunner.max_wait`
(`queue.MAX_DEFERRED_WAIT`): then `DeferralLimitReached` sends it dead. `intake-worker <stage>` runs one stage's queue
as that stage's role.

**Object store** (`blobstore.py`, `devsetup.py`; ADR 0013). SeaweedFS behind a small `BlobStore` interface, buckets
`uploads` and `artefacts`, keys `{tenant}/{sha256}`. Each service has its own S3 identity with only the buckets and
actions ADR 0013 lists for it (written by `intake-dev credentials`); the Drive and IMAP pollers use the API's keys,
and the Sheets exporter and the parser have none.

**Parse driver and sandboxed parser** (`parse.py`, `apps/parser/src/intake_parser/supervisor.py` and `child.py`,
`compose.yaml` services `parser` and `parse-driver`; ADR 0010). The trusted driver reads the upload, sends the bytes to
the parser over the internal `parse` network, validates the reply as untrusted data and stores text, layout and page
images as artefacts. The parser holds no credentials and reaches nothing: its supervisor runs as root with only
`SETUID`, `SETGID` and `KILL` and starts each document's child as a non-root user with no capabilities, on a read-only
root filesystem with CPU, memory, process and time limits. Open residual: the Docker Desktop VM mounts the Windows
drive read-write as root, so a container escape would reach it (follow-up 29).

**Extract, providers and the provider pause** (`extract.py`, `providers.py`, `containment.py`, `baseline.py`,
`packages/schemas/src/intake_schemas/receipt.py`; ADR 0004, ADR 0014, ADR 0015). The extract stage turns parsed text
(and page images in the image and hybrid modes) into a `Receipt`. Document text is quoted inside delimiters as data.
`ProviderRouter` is the data guard (a provider allowing human review is refused for any non-public document) and
`SpendGuard` enforces the per-run and per-day caps before any call. Every call is recorded in `extraction_runs` with
its provenance and cost. `containment.ProviderPauses` pauses a provider after transient failures in a row, shared by
all extract workers through Postgres; paused or busy providers defer documents instead of failing them. The `rules`
mode (`baseline.extract_receipt`) calls no provider at all.

**Validate** (`validate.py`, `rules.py`; D36, ADR 0012). Deterministic rules over the newest valid extraction and the
exact parse artefact it cites. A field is trusted only if its value appears in the parsed text and no rule involving
it fails; the receipt is `accepted` only with a total and every stated value trusted, else `needs_review`, which also
creates the review task. The model's own confidence is never consulted, and the rules are pure functions so the eval
harness can re-score recorded outputs offline.

**Review** (`review.py`, migration `0006_review_queue.py`; D15, D16). Fetch-next claims the oldest open task with
`FOR UPDATE SKIP LOCKED`; a claim lapses after `CLAIM_TTL` (configured 15 minutes: a first value, not measured).
Edits change `corrected_output` and add one audit row per changed field; the model's output is never overwritten.
Approve and reject are guarded transitions that name the generation the reviewer saw; approve moves the document to
`accepted` and enqueues deliver in the same transaction. A reprocess closes open tasks as `superseded`.

**Deliver and webhooks** (`deliver.py`, `webhooks.py`, migration `0007_delivery.py`; ADR 0018). The deliver job,
enqueued with the acceptance, is the outbox entry. Its first run fixes one `deliveries` row per enabled endpoint, and
each attempt sends a `document.accepted` event signed to the Standard Webhooks spec with a stable `webhook-id`. Every
attempt re-checks the URL against SSRF and connects only to the addresses it checked. Signing secrets are readable by
the `deliver` role only; the API can insert a secret but not read one back. The signature proves where an event came
from, not that its values are safe: every receipt value in it was read from a document and is untrusted text for the
receiver (the `POST /webhooks` description says so). When the tenant has a Google Sheets target, the deliver stage
also writes one `sheet_exports` outbox row holding the exact cells to send (`sheets.write_outbox`, ADR 0025).

**Email intake** (`email_intake.py`; D22, ADR 0022). `POST /emails` takes one raw `.eml` message. Each
attachment of an accepted type goes through `documents.store_document` exactly like an upload, with an idempotency key
built from hashes of the Message-ID and the attachment. The body, sender, recipients and subject are neither stored
nor logged, and structural limits are checked before the message is decoded. The IMAP poller (`imap.py`,
`intake-worker imap`, ADR 0022 amendment, migration 0023) feeds the same functions from one mailbox per tenant: IMAPS
only, a cursor of UIDVALIDITY and the last UID, an optional sender allow-list, and a new mailbox starts at the folder's
next UID. Its mailbox config and passwords are in its own mounted folder, which the API never mounts. It has never
reached a real mail server: every test uses a scripted session or server (follow-up 193).

**Google Drive intake and Sheets export** (`drive.py`, `sheets.py`; ADR 0024, ADR 0025). The API runs the OAuth
connect and callback (the browser is sent to Google and back) and the code exchange, and lists folders for the folder
picker. The Drive poller (`intake-worker drive`, Compose profile `drive`) is a second process of the API service, as
the `api` role with the API's object-store keys and OAuth client file: it lists the chosen folder, downloads new file
versions and stores each one in-process through `documents.store_document`, as an upload is stored (not over HTTP).
Drive refresh tokens are in `drive_tokens`, readable by the `api` role. The Sheets exporter (`intake-worker sheets`,
Compose profile `sheets`) is a second process of the deliver service, as the `deliver` role with no object-store keys:
it sends the `sheet_exports` rows to the tenant's spreadsheet as appended rows. The API can insert a Sheets refresh
token but only `deliver` reads one. Both are built and tested against scripted transports only, with no call to
Google yet (follow-ups 147, 166).

**Maintenance** (`maintenance.py`, `containment.alert_queue_age`, `worker.register_maintenance`; ADR 0011, ADR 0015).
Periodic jobs as the `maintenance` role: the sweeper re-enqueues a stage that has no live job, or marks it dead when
its attempts are used up; stalled jobs (a dead worker) are retried, using an attempt; finished jobs are cleaned up;
the age of each stage's oldest due job is checked for an alert; ended rate-limit counters are pruned hourly. The
orphan sweep (`maintenance.sweep_orphans`) deletes store objects the database has no row for, once older than a grace
period, every 10 minutes. It is on by default, and deletes only on the database named by
`INTAKE_ORPHAN_SWEEP_DATABASE`; `INTAKE_ORPHAN_SWEEP=off` stops it ([`runbooks/workers.md`](runbooks/workers.md)).

**Operator CLIs and the importer** (`dbadmin.py`, `devsetup.py`, `apikeys.py`, `sessions.py`, `importer.py`;
ADR 0017, ADR 0019, ADR 0021). `intake-db`, `intake-keys`, `intake-users` and `intake-tenants` run as `migrator`; the
`api` role can read keys and stamp their last use, and creates web sessions at sign-in, but can't create keys or
accounts. `intake-import` loads public dataset files into the `public-samples` tenant as the `importer` role, the only
role allowed to create documents there, and `is_public_sample` is a column the database generates, so the data guard
sees those documents as public without anyone setting a flag. `python -m intake_evals publish` also runs as
`importer`; `scripts/export_recorded.py` reads public samples as `exporter` (ADR 0023).

**Logs** (`logs.py`; CLAUDE.md §7). The API and the workers write one JSON object per line. A request binds its
request ID and the route's document ID; a stage run binds the tenant, document, stage, job and run IDs. Our code logs
IDs, states and error classes, not document contents, keys or webhook URLs; pattern redaction is a backstop for a
mistake, not a guarantee ([`runbooks/logs.md`](runbooks/logs.md)).

**MCP access and output push** (`mcp_server.py`, `exports.py`, `connectors.py`; ADR 0026). `intake-mcp` is a separate
stdio process that holds one `mcp`-scoped API key and calls the REST API: reads, plus a push of a delivered document's
output to one destination. Every output is one versioned event ([`outputs.md`](outputs.md)), sent by the deliver
service through a webhook, Google Sheets or Google Drive connector. It was tried over stdio with the MCP Python SDK's client
on a development machine on 2026-12-31 (reads only; observed, no record); not yet used from Claude Desktop or Claude Code; no push has reached an outside receiver or Google.

**Eval harness and CI gate** (`evals/src/intake_evals/`, `scripts/ci/`; ADR 0014, ADR 0016, ADR 0020). Runs
extraction configurations over CORD v2 samples and writes self-contained run records to `docs/runs/`; `gate.py`
re-scores recorded runs in CI with no model call ([`docs/evals/gate.md`](evals/gate.md)); the baselines,
re-pinned on 2026-12-31, are dev runs whose model calls were all made in the run. Eval 0's published test-split runs and its dev screening are written up in
[`docs/evals/0.md`](evals/0.md) (labels unaudited), each run in the results registry (`docs/PROJECT.md` §12).
