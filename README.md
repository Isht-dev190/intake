# Intake

Intake is a document-to-data pipeline for receipts (the only document type in the MVP). A document arrives by API
upload or as an email attachment; it is parsed in an isolated sandbox (Docling and Tesseract); an extract stage turns
the parsed text into a structured receipt (an LLM through a provider layer, or a deterministic rules baseline);
deterministic rules check every value against the parsed text; anything they can't confirm goes to a review queue;
accepted receipts leave through signed webhooks. It is a modular monolith on one Postgres database, which holds the
data, the job queue and the outbox, with tenant isolation by row-level security. An eval harness measures per-field
accuracy on a public dataset and gates changes in CI. Prior art exists (Unstract, Paperless-ngx, Docling-based
pipelines); the work here is in the reliability engineering and in measuring what it does.

Status: early development; see [`docs/STATUS.md`](docs/STATUS.md). **No published (test-split) eval number
yet**: dev screening only, selection only and labels unaudited, each run in the results registry (`docs/PROJECT.md`
§12; see [Evals](#evals-and-the-ci-gate)).

## Pipeline

```
upload / email ──► received ──parse──► parsed ──extract──► extracted ──validate──► accepted ──deliver──► delivered
                                                                          │
                                                                          └──► needs_review ──approve──► accepted
                                                                                            └──reject───► rejected
```

Each stage is its own job on its own queue, run by its own worker process as its own database role (ADRs 0011, 0012,
0017). A stage's state is separate from the document's position: `ok`, `retrying`, `waiting` (deferred by a spend
cap, a provider quota or a paused provider, without using an attempt) or `dead` (needs a manual retry). A reprocess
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
uv run intake-worker maintenance                         # sweeper, stalled jobs, cleanup, queue-age alert
```

Every worker takes `--concurrency N` (default 1). Without `INTAKE_EXTRACT_MODE=rules` the extract worker needs a model
provider (`INTAKE_OLLAMA_URL` and `INTAKE_OLLAMA_MODEL`, or a Gemini key in the extract service's credentials folder;
ADR 0004) and refuses to start without one. The parse worker is `intake-worker parse`, run by the Compose
`parse-driver` service, the only one on the parser's internal network.

The API and the workers log one JSON object per line (`INTAKE_LOG_FORMAT=text` for plain lines): an API line carries
the request ID and the route's document ID, a stage job's line the tenant, document, stage, job and run IDs; following
one document: [`docs/runbooks/logs.md`](docs/runbooks/logs.md). The admin CLIs (`intake-import` logs plain text;
`intake-db`, `intake-keys`, `intake-tenants`, `intake-users`, `intake-dev`) write plain output and are not covered.
Operating runbooks (workers, dead letters, provider pause, key rotation, sign-in accounts, restore, parse sandbox):
[`docs/runbooks/README.md`](docs/runbooks/README.md).

The web app, from `apps/web`:

```sh
pnpm install && pnpm dev                  # UI on http://localhost:3000; INTAKE_API_URL defaults to http://127.0.0.1:8000
```

`pnpm dev` and `pnpm start` bind to 127.0.0.1 only. Without a session the web server answers 403 to a request whose
`Host` is not a local hostname (`INTAKE_WEB_ALLOWED_HOSTS`, comma-separated hostnames without a port; default
`localhost`, `127.0.0.1`, `[::1]`), since such a request would act as the local-dev tenant; a hostname added there
acts as the dev tenant from any port. Serving the UI beyond loopback needs `INTAKE_WEB_REQUIRE_SIGN_IN=1`.

Pages: `/documents` (inbox with saved views), `/documents/<id>` (one document's status, decision, receipt and
provenance), `/review` (the review queue), `/runs` (stage runs, model calls and a summary), `/sign-in`, and `/design`
(tokens and components). The home page `/` shows whether the API is ready.

### Database logins

Postgres accepts password logins only (SCRAM; `infra/postgres/pg_hba.conf`). Each service connects as its own role
(`api`, `parse_driver`, `extract`, `validate`, `deliver`, `importer`, `maintenance`) with the password from its own
credentials folder; no role bypasses RLS. A database volume created before passwords existed needs the one-time
switch in [`docs/runbooks/local-db-auth.md`](docs/runbooks/local-db-auth.md).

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
- Both write routes are rate-limited per caller and per tenant (`INTAKE_RATE_LIMIT_CALLER_WRITES`,
  `INTAKE_RATE_LIMIT_TENANT_WRITES` per `INTAKE_RATE_LIMIT_WINDOW_S`; first values, not measured; 0 turns a limit
  off): over a limit is a 429 with `Retry-After`. When all of a process's `INTAKE_WRITE_CONCURRENCY` write slots are
  busy, a write is a 503 with `Retry-After: 1`. One email counts as one write.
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

### Webhooks

`POST /webhooks` with `{"url": "https://..."}` creates an endpoint and returns its signing secret once; `GET /webhooks`
lists endpoints and `POST /webhooks/<id>/disable` disables one (endpoints are never deleted). Each accepted document
is delivered to every enabled endpoint as a `document.accepted` event, signed to the Standard Webhooks spec, with the same
`webhook-id` on every attempt so receivers can deduplicate at-least-once delivery. `GET /documents/<id>/deliveries` is
the delivery log. Endpoints must be `https` and resolve to public addresses, checked again on every attempt. For local
testing, plain `http` to loopback is allowed only with `INTAKE_WEBHOOK_ALLOW_LOOPBACK=true` plus the receiver's port
in `INTAKE_WEBHOOK_LOOPBACK_PORTS` (for example `9000`). [`examples/n8n/`](examples/n8n/README.md) has two workflows
that use Intake as an ordinary API client: an upload with an `Idempotency-Key`, and a webhook receiver that checks the
signature.
The signature proves where an event came from, not that its values are safe: every receipt value was read from a
document and is untrusted text for the receiver.

### Google Drive

A tenant can connect one Google account and watch one folder (S6.2, ADR 0024): every receipt file in it
becomes a document with `source = drive`. Create the OAuth client and save its JSON as
`infra/local/credentials/api/google_oauth_client.json` ([`docs/runbooks/google-drive.md`](docs/runbooks/google-drive.md)),
open `http://127.0.0.1:8000/integrations/google-drive/connect` in the browser that will consent, then
`PUT /integrations/google-drive/folder` with `{"folder_id": "..."}` and run the poller from `apps/api` with
`uv run python -m intake_api.drive poll`. `GET /integrations/google-drive` shows the connection's state and what to do
next (`reconnect_needed` after Google refuses the token, such as the 7-day expiry of a Testing app; `failed` after
repeated failures, re-armed with `POST .../retry`); `DELETE /integrations/google-drive` disconnects. A file is imported
once per version (`drive:<file id>:<md5>`), within the upload cap and type allow-list; the poll interval (300 s) and
the per-poll call budget (40 Google calls) are first values, not measured.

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
its image: `docker build -f apps/parser/Dockerfile --target test -t intake-parser:test .`, then run that image with the
sandbox flags in `.github/workflows/ci.yml` (job `parser`). The CI scripts' own tests: `uvx --python 3.12
pytest@9.2.0 scripts/ci -q` from the repo root. Hooks: `uvx pre-commit install`.

CI runs path-filtered jobs behind one required gate, plus a dependency audit, a secret scan (gitleaks), a workflow
lint (zizmor) and CodeQL (ADR 0008).

Two scripts measure the running stack and write run records: the parse soak (`scripts/parse_soak.py`, synthetic
receipts through the parse sandbox; records in `docs/runs/`) and the fault drill (`scripts/fault_drill.py`, real
workers against a scratch database with a fake model server and injected faults; runbook
[`docs/runbooks/fault-drill.md`](docs/runbooks/fault-drill.md), records in `docs/incidents/`). Neither makes a model
call. Recorded so far, in the results registry (`docs/PROJECT.md` §12) as measurements, not results (follow-up
129): fault drills `fault-drill-20261224-203321`, `fault-drill-20261225-060606` (failed: the drill's own checks were
stale, see its postmortem) and, after the fix, `fault-drill-20261225-062043`; parse soak `parse-soak-20261224-103349`.
Their records hold the figures. Each is one run on the development machine, not a service level.

## Evals and the CI gate

The harness (`evals/`, package `intake_evals`) scores extraction against CORD v2 receipts with exact match after
normalisation (ADR 0016, metric `metric-v1`), at least 3 repeats per configuration, and writes a self-contained run
record (`docs/runs/eval-*.json`) that stores the truth and every output, so it can be re-scored offline. The winner
rule between extraction modes is fixed in advance (ADR 0014). How to run it: [`docs/evals/running.md`](docs/evals/running.md).

The CI gate (ADR 0020; [`docs/evals/gate.md`](docs/evals/gate.md)) re-scores recorded runs without a model
call and fails a change whose accuracy drops by more than the spread of the runs compared:

```sh
uv run --no-sync python -m intake_evals gate --baseline B.json --candidate C.json
uv run --no-sync python -m intake_evals gate-ci
```

**Eval runs are recorded; each number traces to a run ID in the results registry (`docs/PROJECT.md` §12), with its
spread.** So far: Eval 0 dev screening on CORD v2 (selection only, labels unaudited; no test-split number yet), and the
synthetic prompt-injection set on a local model. CI's real gate re-scores every recorded run and gates new runs
against the baselines pinned in `evals/configs/gate.json`; it also checks the gate's mechanics on synthetic fixture
records and the rules baseline on hand-written receipt texts. Numbers from before the label audit are marked "labels
unaudited".

## Security model in brief

The full threat model, with the test behind each control and what is left open, is
[`docs/security/threat-model.md`](docs/security/threat-model.md). In short:

- **Documents are untrusted data.** So are emails, model outputs and webhook replies. Their content is never
  followed as instructions; the prompt quotes document text inside delimiters, and the web app renders extracted
  values as text.
- **Parse sandbox** (ADR 0010): the parser runs as a non-root child with no capabilities, a read-only root
  filesystem, no secrets and CPU, memory and time limits, on an internal network whose only peer is the trusted parse
  driver. The Docker socket is never mounted.
- **Tenancy** (ADR 0017): every tenant table has forced row-level security from the first migration, and every
  service connects as its own role, none of which bypasses RLS. Another tenant's document is a 404.
- **Credentials live where they are used**: model keys in the extract worker only, webhook signing secrets readable
  by the deliver role only, per-service object-store keys scoped by bucket and action (ADR 0013), none in the parser.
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
