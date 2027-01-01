# Intake

Intake is a document-to-data pipeline for receipts (the only document type in the MVP). A document arrives by API
upload, as an email attachment (`POST /emails` or an IMAP mailbox) or from a Google Drive folder; it is parsed in an
isolated sandbox (Docling and Tesseract); an extract stage turns the parsed text into a structured receipt (an LLM
through a provider layer, or a deterministic rules baseline); deterministic rules check every value against the parsed
text; anything they can't confirm goes to a review queue; accepted receipts leave through signed webhooks and,
optionally, a Google Sheets export. The Drive, IMAP and Sheets paths are tested against scripted transports only, so
far (follow-ups 147, 193, 166). It is a modular monolith on one Postgres database, which holds the
data, the job queue and the outbox, with tenant isolation by row-level security. An eval harness measures per-field
accuracy on a public dataset and gates changes in CI. Prior art exists (Unstract, Paperless-ngx, Docling-based
pipelines); the work here is in the reliability engineering and in measuring what it does.

Status: early development; see [`docs/STATUS.md`](docs/STATUS.md). **Published (test-split) results, labels
unaudited:** on all 100 CORD v2 test receipts, a local `qwen3.5:9b` in hybrid mode scored field accuracy 0.8867 (mean of 3 repeats,
spread 0.0112) with 42 to 43 of 100 receipts fully correct (`eval-20270101-080930-822-be3d`). The first run, under an earlier
prompt, schema and parser, scored 0.8552 with 32 (`eval-20261229-185722-031-075b`), and the rules baseline 0.1831
(`eval-20261229-172103-830-4cbd`); write-up in [`docs/evals/0.md`](docs/evals/0.md), every run in the results registry
(`docs/PROJECT.md` §12; see [Evals](#evals-and-the-ci-gate)).

## Pipeline

```
upload / email ──► received ──parse──► parsed ──extract──► extracted ──validate──► accepted ──deliver──► delivered
                                                                          │
                                                                          └──► needs_review ──approve──► accepted
                                                                                            └──reject───► rejected
```

Each stage is its own job on its own queue, run by its own worker process as its own database role (ADRs 0011, 0012,
0017). A stage's state is separate from the document's position: `ok`, `retrying`, `waiting` (deferred by a spend
cap, a provider quota or a paused provider, without using an attempt, until the deferral limit sends the stage dead;
ADR 0015) or `dead` (needs a manual retry). A reprocess
starts a new generation and supersedes everything of the old one. The components and their trust boundaries are in
[`docs/architecture.md`](docs/architecture.md); the screens and API calls of each user flow are in
[`docs/ux/flows.md`](docs/ux/flows.md).

## Run it locally

Needs Docker, [uv](https://docs.astral.sh/uv/) and pnpm (Node 22 or later).

```sh
(cd apps/api && uv run intake-dev credentials)   # per-service object-store keys and database passwords, written to
                                                  # the gitignored infra/local/ (existing ones are kept)
INTAKE_GIT_REVISION=$(git describe --always --dirty --abbrev=40 --exclude="*") docker compose up -d --build
                                          # Postgres 17 on 127.0.0.1:5432, SeaweedFS S3 on 127.0.0.1:8333, the
                                          # sandboxed parser and its parse driver (the parse worker); the first
                                          # build downloads the parser's layout models. The variable labels
                                          # both images with the commit (without it they read "unknown"; with
                                          # uncommitted changes, "<sha>-dirty")
cd apps/api && uv run intake-db setup     # migrator role, migrations (tables, RLS, service roles), role
                                          # passwords, and the local-dev tenant
uv run intake-api                         # API on http://127.0.0.1:8000 (OpenAPI docs at /docs)
```

In PowerShell the build line is two commands:

```powershell
$env:INTAKE_GIT_REVISION = git describe --always --dirty --abbrev=40 --exclude="*"
docker compose up -d --build
```

The e2e slice and the fault drill record the parse-driver image's label beside the commit they ran on
(`parse_driver_image_revision`); `matches_commit` checks the label only, and a `-dirty` label never matches.

On a Linux host, Docker enforces file ownership on bind mounts: the containers built from `apps/api/Dockerfile`
run as uid 10002 and the credential files are 0600. On Linux only, `uv run intake-dev credentials` grants that uid
read access, with a POSIX ACL entry for it alone (`setfacl`; no group or other bits), to each credentials folder or
file a container mounts (`devsetup.CONTAINER_MOUNTS`: the parse driver's folder, the Drive and IMAP pollers' files,
the Sheets exporter's `deliver` folder, the IMAP folder). It needs the `acl` package: without it the commands are
printed and it exits 1. It keeps your own access, which `intake-db setup` needs, and skips a mount that is a symlink. A
mounted file written by hand later (the Google OAuth client file, the IMAP folder) is named as not there yet: run
`intake-dev credentials` again after writing it. Tested with a fake `setfacl` only, not yet on a Linux host
(follow-up 562). Docker Desktop on Windows and
macOS doesn't need this.

Then, each in its own terminal from `apps/api`, the workers (parse already runs in Compose as `parse-driver`):

```sh
INTAKE_EXTRACT_MODE=rules uv run intake-worker extract   # rules baseline: no provider, no key, no model call
uv run intake-worker validate                            # rules check; needs_review creates a review task
uv run intake-worker deliver                             # signed webhooks to the tenant's endpoints (ADR 0018)
uv run intake-worker maintenance                         # sweeper, stalled jobs, cleanup, queue-age alert,
                                                         # rate-limit pruning, orphan sweep (deletes objects),
                                                         # Drive revoke deadline, Sheets revoke retention
```

The maintenance worker's orphan sweep deletes object-store objects the database has no row for (once past a grace
period), every 10 minutes, on by default and only on the database named by `INTAKE_ORPHAN_SWEEP_DATABASE`;
`INTAKE_ORPHAN_SWEEP=off` stops it ([`docs/runbooks/workers.md`](docs/runbooks/workers.md)). Every worker takes
`--concurrency N` (default 1). Without `INTAKE_EXTRACT_MODE=rules` the extract worker needs a model
provider (`INTAKE_OLLAMA_URL` and `INTAKE_OLLAMA_MODEL`, or a Gemini key in the extract service's credentials folder;
ADR 0004) and refuses to start without one. The parse worker is `intake-worker parse`, run by the Compose
`parse-driver` service, the only one on the parser's internal network. Three optional processes are opt-in Compose
profiles, each with its own runbook: the Google Drive poller (`intake-worker drive`, profile `drive`), the Google
Sheets exporter (`intake-worker sheets`, profile `sheets`) and the IMAP poller (`intake-worker imap`, profile `imap`).

The API and the workers log one JSON object per line (`INTAKE_LOG_FORMAT=text` for plain lines): an API line carries
the request ID and the route's document ID, a stage job's line the tenant, document, stage, job and run IDs; following
one document: [`docs/runbooks/logs.md`](docs/runbooks/logs.md). The admin CLIs (`intake-import` logs plain text;
`intake-db`, `intake-keys`, `intake-tenants`, `intake-users`, `intake-dev`) write plain output and are not covered.
With a DSN set, the API, the workers and the web app also report errors to Sentry, scrubbed; without one it is off
([`docs/runbooks/sentry.md`](docs/runbooks/sentry.md)). Delivery to a real Sentry project is not yet confirmed
(follow-up 153). Operating runbooks (workers, dead letters, provider pause, key rotation, sign-in accounts, restore,
parse sandbox): [`docs/runbooks/README.md`](docs/runbooks/README.md).

The web app, from `apps/web`:

```sh
pnpm install && pnpm dev                  # UI on http://localhost:3000; INTAKE_API_URL defaults to http://127.0.0.1:8000
```

`pnpm dev` and `pnpm start` bind to 127.0.0.1 only. Without a session the web server answers 403 to a request whose
`Host` is not a local hostname (`INTAKE_WEB_ALLOWED_HOSTS`, comma-separated hostnames without a port; default
`localhost`, `127.0.0.1`, `[::1]`), since such a request would act as the local-dev tenant; a hostname added there
acts as the dev tenant from any port. Started on any other interface (`next dev -H 0.0.0.0`, no `-H`), the web
server answers 403 to every request without a session, whatever its `Host`, because it checks its own listening
sockets and refuses whenever Next.js's experimental Switchyard may be in front (`apps/web/src/lib/bind.ts`). Serving
the UI beyond loopback needs `INTAKE_WEB_REQUIRE_SIGN_IN=1`.

Pages: `/documents` (inbox with saved views), `/documents/<id>` (one document's status, decision, receipt and
provenance), `/review` (the review queue), `/runs` (stage runs, model calls and a summary), `/integrations/drive`
(the Google Drive connection and folder), `/sign-in`, and `/design` (tokens and components). The home page `/` is an
overview: whether the API is ready, document and review counts, recent stage runs and the model providers.

### Database logins

Postgres accepts password logins only (SCRAM; `infra/postgres/pg_hba.conf`). Each service connects as its own role
(`api`, `parse_driver`, `extract`, `validate`, `deliver`, `importer`, `maintenance`) with the password from its own
credentials folder; no role bypasses RLS. `migrator` owns the schema, runs the migrations and is the admin CLIs'
login; `exporter` is a read-only login for `scripts/export_recorded.py`. A database volume created before passwords
existed needs the one-time switch in [`docs/runbooks/local-db-auth.md`](docs/runbooks/local-db-auth.md).

### Sending documents

```sh
curl -F file=@receipt.jpg http://127.0.0.1:8000/documents
curl -H "Idempotency-Key: $UPLOAD_ID" -F file=@receipt.jpg http://127.0.0.1:8000/documents
curl -H "Content-Type: message/rfc822" --data-binary @message.eml http://127.0.0.1:8000/emails
```

- The type of an upload comes from its bytes (PDF, PNG, JPEG, TIFF or WebP), never from the filename or the
  `Content-Type`. The upload cap is `INTAKE_UPLOAD_MAX_BYTES` (configured default 20 MiB: a first value, not
  measured).
- `Idempotency-Key`: make one UUID per file and reuse it on retries. A retry with the same key and the same bytes
  returns the first document (200, `Idempotent-Replayed: true`) and creates nothing; the same key with other bytes is
  a 422. Keys are unique per tenant, shared by all its API keys. A key replays for 24 hours after its document was
  created (a first value, not measured); after that, the same key creates a new document.
- Upload, email, retry and reprocess are rate-limited per caller and per tenant
  (`INTAKE_RATE_LIMIT_CALLER_WRITES`, `INTAKE_RATE_LIMIT_TENANT_WRITES` per `INTAKE_RATE_LIMIT_WINDOW_S`; first
  values, not measured; 0 turns a limit off; each limit is 0 or at least 10, the most writes one email charges
  at once): over a limit is a 429 with `Retry-After`. Upload and email also hold one
  of the process's `INTAKE_WRITE_CONCURRENCY` write slots; when all are busy the request is a 503 with
  `Retry-After: 1`, before its body is read. An email counts as one write before it is read, plus one for each further
  attachment that will create a new document (an attachment already stored costs nothing).
- `POST /emails` takes one raw RFC 5322 message. Each attachment of an accepted type becomes a document with
  `source = email`; the body, sender, recipients and subject are not stored (ADR 0022). Resubmitting the same message
  creates no second document for the same attachment.
- A document's state: `GET /documents/<id>`; its result: `GET /documents/<id>/result`; a dead stage:
  `POST /documents/<id>/retry` with `{"generation": N}`; a new generation:
  `POST /documents/<id>/reprocess` with `{"from_position": "received" | "parsed", "generation": N}`. Both name the
  generation you saw; a stale one is a 409.

### API keys, people and the local tenant

- **Machine clients** send `Authorization: Bearer intk_...` (ADR 0019). `uv run intake-keys create --tenant <id>`
  prints a new key once; `intake-keys list --tenant <id>` and `intake-keys revoke --tenant <id> <prefix>` manage
  them. Only the key's SHA-256 is stored. A tenant to hold them: `uv run intake-tenants create --name <label>
  [--slug <slug>]` prints the new tenant ID; `intake-tenants list` shows them (the fixed `public-samples` and
  `local-dev` marked).
- **People** sign in on `/sign-in` with a workspace (the tenant ID), email and password (ADR 0021).
  `uv run intake-users create --tenant <id> --email <email>` reads the password from stdin (never an argument);
  `set-password`, `disable`, `revoke-sessions` and `list` manage accounts. The web app keeps only an opaque session
  token and forwards it to the API, which checks it and sets the tenant on every call. With
  `INTAKE_WEB_REQUIRE_SIGN_IN=1` the web app sends every page without a session to `/sign-in`; without it, a page
  without a session acts as the local-dev tenant, and only under a local hostname (403 otherwise; see above).
- **The local-dev tenant** (`00000000-0000-4000-8000-000000000002`): with no credential sent, the API acts for it, for
  local development only. It refuses that setting with a non-loopback `INTAKE_HOST`, and serves it only to loopback
  clients that send an allowed `Host` and, if any, an allowed `Origin` (so another web page can't post to it). A key
  or session that is sent and wrong is a 401, never the local tenant.
- **The client address** (what the local-dev check and the OAuth callback counts see) is the TCP peer.
  Behind a reverse proxy, list that proxy's address in `INTAKE_FORWARDED_ALLOW_IPS` (comma-separated addresses or
  networks; empty by default, `*` refused) and make it the only way in: the API then reads `X-Forwarded-For` from it,
  and from no other peer. (Before 2026-12-30 uvicorn's own default trusted it from loopback; the new default waits for
  the maintainer's confirmation.) The local-dev tenant is never served to a request carrying `X-Forwarded-For`,
  `Forwarded` or `X-Real-IP`, so behind any proxy, a loopback one included, use an API key or sign in.

### Webhooks

`POST /webhooks` with `{"url": "https://..."}` creates an endpoint and returns its signing secret once; `GET /webhooks`
lists endpoints and `POST /webhooks/<id>/disable` disables one (endpoints are never deleted). Each accepted document
is delivered to every enabled endpoint as a `document.accepted` event, signed to the Standard Webhooks spec, with the same
`webhook-id` on every attempt so receivers can deduplicate at-least-once delivery. `GET /documents/<id>/deliveries` is
the delivery log. Endpoints must be `https` and resolve to public addresses, checked again on every attempt. For local
testing, plain `http` to loopback is allowed only with `INTAKE_WEBHOOK_ALLOW_LOOPBACK=true` plus the receiver's port
in `INTAKE_WEBHOOK_LOOPBACK_PORTS` (for example `9000`). [`examples/n8n/`](examples/n8n/README.md) has two workflows
that use Intake as an ordinary API client: an upload with an `Idempotency-Key`, and a webhook receiver that checks the
signature; they have never been run in a real n8n (follow-up 98).
The signature proves where an event came from, not that its values are safe: every receipt value was read from a
document and is untrusted text for the receiver.

### Google Drive, Google Sheets and IMAP

A tenant can connect one Google account and watch one folder (S6.2, ADR 0024): every receipt file in it
becomes a document with `source = drive`. Create the OAuth client and save its JSON as
`infra/local/credentials/api/google_oauth_client.json` ([`docs/runbooks/google-drive.md`](docs/runbooks/google-drive.md)),
open `http://127.0.0.1:8000/integrations/google-drive/connect` in the browser that will consent, then
`PUT /integrations/google-drive/folder` with `{"folder_id": "..."}` (or pick the folder on `/integrations/drive`) and
run the poller from `apps/api` with `uv run intake-worker drive` (or the Compose profile `drive`). The poller runs as
the `api` role and stores each file in-process as an upload is stored (`documents.store_document`), not over HTTP.
`GET /integrations/google-drive` shows the connection's state and what to do next (`reconnect_needed` after Google refuses the token, such as the 7-day expiry of a Testing app; `failed` after
repeated failures, re-armed with `POST .../retry`); `DELETE /integrations/google-drive` disconnects. A file is imported
once per version (`drive:<file id>:<md5>`), within the upload cap and type allow-list; the poll interval (300 s) and
the per-poll call budget (40 Google calls) are first values, not measured. Built and tested against a scripted
transport only: no call to Google yet (ADR 0024, follow-up 147).

The Google Sheets export (ADR 0025, [`docs/runbooks/google-sheets.md`](docs/runbooks/google-sheets.md)) appends each
accepted receipt to a tenant's spreadsheet through the `intake-worker sheets` exporter, which runs as the `deliver`
role. The IMAP poller (ADR 0022 amendment, [`docs/runbooks/imap.md`](docs/runbooks/imap.md), `intake-worker imap`)
reads one mailbox per tenant over IMAPS into the same path as `POST /emails`. Both are tested against scripted
transports only: the exporter has never called Google and the poller has never reached a real mail server (follow-ups
166, 193).

## Tests and checks

From `apps/api`, with the Compose `db` and `s3` services running:

```sh
uv run pytest                    # API tests against real Postgres: builds a fresh database (INTAKE_TEST_DATABASE,
                                 # default intake_test) from the migrations and connects as the service roles
uv run pytest ../../evals/tests  # eval harness and gate
uv run ruff check . ../../evals ../../scripts ../../packages
uv run ruff format --check . ../../evals ../../scripts ../../packages
uv run mypy
```

From `apps/web`: `pnpm lint`, `pnpm typecheck` (runs `next typegen` first) and `pnpm build`. The parser's tests run in
its image with the sandbox restrictions of `compose.yaml`, from the repo root, as the CI job `parser` runs them:

```sh
docker compose -f apps/parser/compose.test.yaml build parser-test
docker compose -f apps/parser/compose.test.yaml run --rm parser-test -q -rA
```

The CI scripts' own tests: `uvx --python 3.12 pytest@9.2.0 scripts/ci -q` from the repo root. Hooks:
`uvx pre-commit install`.

CI runs path-filtered jobs behind one required gate, plus a dependency audit, a secret scan (gitleaks), a workflow
lint (zizmor) and CodeQL (ADR 0008).

Two scripts measure the running stack and write run records: the parse soak (`scripts/parse_soak.py`, synthetic
receipts through the parse sandbox; records in `docs/runs/`) and the fault drill (`scripts/fault_drill.py`, real
workers against a scratch database with a fake model server and injected faults; runbook
[`docs/runbooks/fault-drill.md`](docs/runbooks/fault-drill.md), records in `docs/incidents/`). Neither makes a model
call. Recorded so far, in the results registry (`docs/PROJECT.md` §12) as measurements, not results (follow-up
129): fault drills `fault-drill-20261224-203321`, `fault-drill-20261225-060606` (failed: the drill's own checks were
stale; see its postmortem), `fault-drill-20261225-062043` (after the fix), `fault-drill-20261227-084148` (the first on
a clean commit), `fault-drill-20261229-111835` (tree dirty by untracked files) and `fault-drill-20261229-131242` (the
extended fault list, on a clean commit); parse soak `parse-soak-20261224-103349`. Their records hold the figures. Each
is one run on the development machine, not a service level.

Other recorders write their records to `docs/runs/`: the end-to-end slice (`scripts/e2e_slice.py`), the runbook drill
(`scripts/runbook_drill.py`), the Ollama exposure probe (`scripts/probe_ollama.py`) and the browser smoke
(`tools/browser-check`). The registry lists the end-to-end, runbook-drill and browser-check runs, also as
measurements, not results; the probe's record is not a registry row.

## Evals and the CI gate

The harness (`evals/`, package `intake_evals`) scores extraction against CORD v2 receipts with exact match after
normalisation (ADR 0016, metric `metric-v2`), at least 3 repeats per configuration, and writes a self-contained run
record (`docs/runs/eval-*.json`) that stores the truth and every output, so it can be re-scored offline. The winner
rule between extraction modes is fixed in advance (ADR 0014). How to run it: [`docs/evals/running.md`](docs/evals/running.md).

The CI gate (ADR 0020; [`docs/evals/gate.md`](docs/evals/gate.md)) re-scores recorded runs without a model
call and fails a change whose accuracy drops by more than the spread of the runs compared:

```sh
uv run --no-sync python -m intake_evals gate --baseline B.json --candidate C.json
uv run --no-sync python -m intake_evals gate-ci
```

**Eval runs are recorded; each number traces to a run ID in the results registry (`docs/PROJECT.md` §12), with its
spread.** So far: Eval 0 on CORD v2 (dev screening, then the winner and the rules baseline on the test split, labels unaudited;
[`docs/evals/0.md`](docs/evals/0.md)), and the
synthetic prompt-injection set on a local model. CI's real gate re-scores every recorded run and gates new runs
against the baselines pinned in `evals/configs/gate.json`; it also checks the gate's mechanics on synthetic fixture
records and the rules baseline on hand-written receipt texts. The baselines were re-pinned on
2026-12-31 to dev runs whose model calls were all made in the run ([`docs/evals/gate.md`](docs/evals/gate.md)). Numbers from before the label audit are marked "labels unaudited".

## Security model in brief

The full threat model, with the test behind each control and what is left open, is
[`docs/security/threat-model.md`](docs/security/threat-model.md). In short:

- **Documents are untrusted data.** So are emails, Drive files, model outputs and webhook replies. The prompt quotes
  document text inside delimiters as data, and the web app renders extracted values as text. Delimiters do not stop
  prompt injection: on the synthetic injection set, some attacks changed the local model's output in every mode
  (`eval-adversarial-20261229-072836-352-90f4`, `eval-adversarial-20261229-073159-527-74d3`,
  `eval-adversarial-20261229-073450-674-8a4f`; measurements, not results). What keeps such output from leaving is
  validation: a value is trusted only if it is found in the document's parsed text (its visible text, on a PDF whose
  layout was checked), and a receipt with no total or any untrusted value goes to review. That does not catch every
  attack: text planted on the page is itself in the parsed text, and that set has no attack through an add-on line
  (what the rules still accept is in the threat model, §4).
- **Parse sandbox** (ADR 0010): the parser's supervisor runs as root with only the `SETUID`, `SETGID` and `KILL`
  capabilities and starts each document's child as a non-root user with no capabilities; both run on a read-only root
  filesystem with no secrets and CPU, memory and time limits, on an internal network whose only peer is the trusted
  parse driver. The Docker socket is never mounted. Open: the Docker Desktop VM mounts the Windows drive read-write as
  root, so a container escape would reach it (follow-up 29).
- **Tenancy** (ADR 0017): every tenant table has forced row-level security from the migration that creates it, and
  every service connects as its own role, none of which bypasses RLS. Another tenant's document is a 404.
- **Credentials live where they are used**: model keys in the extract worker only, webhook signing secrets and Google
  Sheets refresh tokens readable by the deliver role only, Google Drive refresh tokens readable by the api role (the
  API and the Drive poller), IMAP passwords in the IMAP poller's own mounted folder, per-service object-store keys
  scoped by bucket and action (ADR 0013), none in the parser. Open: the API's object-store key can overwrite or delete
  an upload (follow-up 14).
- **Model calls** go through a provider router that refuses a provider allowing human review of content for any
  document that is not a public sample (ADR 0004), and through per-run and per-day spend caps enforced in code.
- **Webhooks** are checked against SSRF on every attempt and connect only to the addresses checked (ADR 0018).

Results are stated as "no findings under these tests", never as a claim that the system is secure.

## Repository

- `apps/api`: FastAPI, the stage workers and the CLIs (Python 3.12, uv; SQLAlchemy 2 Core, Alembic, Procrastinate).
- `apps/parser`: the sandboxed parser image. `apps/web`: Next.js (App Router), Tailwind v4.
- `packages/schemas`: the receipt schema (Pydantic). `evals`: the eval harness and gate.
- `docs/adr`: design decisions. `docs/PROJECT.md`: spec, decision list, roadmap and the results registry.
  `docs/review-followups.md`: deferred review findings.
- [`docs/writeup.md`](docs/writeup.md): technical write-up of the project as built (draft).

## Licence

FSL-1.1-ALv2, source-available (see [`LICENSE`](LICENSE), ADR 0005); each release becomes Apache-2.0 two years after it
is published. Eval run records (`docs/runs/eval-*.json`) also contain CORD v2 labels and outputs derived from them,
which stay under CC BY 4.0 ([`docs/runs/README.md`](docs/runs/README.md)).
