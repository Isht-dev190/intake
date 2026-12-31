# Runbook: Sentry (errors and tracing)

S7.1 (errors) and S7.2 (tracing), D24: Sentry for errors and traces only; logs stay in the JSON log lines
(`logs.md`). Three Sentry projects, one per service: `intake-api`, `intake-worker` (every stage worker and
`maintenance`), `intake-web` (browser and web server). Free Developer plan: 5,000 errors a month (docs/PROJECT.md §4).

Code: `apps/api/src/intake_api/observability.py` (API and workers), `apps/web/src/lib/sentry*.ts`,
`apps/web/src/instrumentation.ts`, `apps/web/src/app/global-error.tsx`, `apps/web/next.config.ts`.

## Where the DSNs live

Never in the repo. Locally, in the gitignored `infra/local/sentry.env`, written by hand, as `KEY=value` lines
(`#` starts a comment):

```
INTAKE_SENTRY_DSN_API=<the intake-api project's DSN>
INTAKE_SENTRY_DSN_WEB=<the intake-web project's DSN>
INTAKE_SENTRY_DSN_WORKER=<the intake-worker project's DSN>
```

A DSN is in each project's Settings > Client Keys (DSN). The real environment wins over the file, variable by
variable; an empty variable turns that service's Sentry off whatever the file says (`INTAKE_SENTRY_DSN_WORKER=`).
A deployed service sets the variables from its host's secret store.

- API and workers read the file at start (`observability.load_settings`, path `settings.local_sentry_env_file`, which finds the file only in a repo checkout; an installed copy reads the environment only). The API
  reads only `_API`, a worker only `_WORKER`.
- The web app reads it in `next.config.ts` when `next dev` or `next build` starts, and passes the browser and the
  server only `INTAKE_SENTRY_DSN_WEB` (a DSN is public by design: it only lets a client send events). The value is
  built into `.next/`, so after changing it restart `pnpm dev` or rebuild.
- A Compose container doesn't see `infra/local/`: `parse-driver` takes `INTAKE_SENTRY_DSN_WORKER` (and
  `INTAKE_RELEASE`) from the host's environment when Compose starts it, empty (off) by default, so
  `INTAKE_SENTRY_DSN_WORKER=<dsn> docker compose up -d parse-driver` turns it on.
- The Drive poller (`python -m intake_api.drive poll`) reports as a worker (`INTAKE_SENTRY_DSN_WORKER`, tag
  `queue=drive`): one event when a connection's polling stops (`failed`), with its error class.

No DSN (tests, CI, a fresh clone): nothing is set up, `sentry_sdk.init` and `Sentry.init` are never called, no
event is sent, and the browser never loads the Sentry SDK (the client setup is injected only with a DSN, and the
root error page imports the SDK lazily behind the same check). Checked 2026-12-26: after `INTAKE_SENTRY_DSN_WEB=
pnpm build`, no file under `.next/static` mentions Sentry (`grep -ril sentry .next/static`: no match in 21 files). A
value that isn't a DSN stops the API, worker or web build at start.

Settings (all optional):

| Variable | Default | Meaning |
|---|---|---|
| `INTAKE_ENVIRONMENT` | `local` | Sentry's environment |
| `INTAKE_RELEASE` | `unknown` | the git SHA the process runs; whoever starts it sets it (`INTAKE_RELEASE=$(git rev-parse HEAD)`) |
| `INTAKE_SENTRY_TRACES_SAMPLE_RATE` | `0` | share of API requests, stage jobs and web page loads and server requests traced, from 0 to 1; `0` is tracing off (below) |
| `INTAKE_SENTRY_MAX_EVENTS_PER_HOUR` | `50` | error events one API or worker process sends per clock hour (the web's cap is a constant of 50 per page load or server process); first value, not measured |
| `INTAKE_SENTRY_MAX_TRACES_PER_HOUR` | `100` | traces one API or worker process sends per clock hour (the web's cap is a constant of 100, `lib/sentry-trace.ts`); first value, not measured |
| `INTAKE_SENTRY_TRACE_PEERS` | `["127.0.0.1","::1"]` | JSON list of the IP addresses (the web server's) whose trace headers the API follows; every other caller's `sentry-trace`, `baggage`, `traceparent` and `tracestate` are dropped before Sentry reads them (follow-up 236). An IPv4-mapped entry (`::ffff:a.b.c.d`) counts as its IPv4 address. The address checked is the request's client as uvicorn reports it (below the table) |

The web build reads `INTAKE_SENTRY_TRACES_SAMPLE_RATE` from the real environment, else from the same file; the other
rows are API and worker settings.

`INTAKE_SENTRY_TRACE_PEERS` and proxies: uvicorn, as `intake-api` runs it, takes a request's client address from
`X-Forwarded-For` when the TCP peer is in its `forwarded_allow_ips` (environment `FORWARDED_ALLOW_IPS`, default
`127.0.0.1,::1`), else uses the TCP peer. So any process on the API's own machine can claim any address in that header,
a listed one included (the list guards against remote callers, not local ones). Behind a reverse proxy on loopback,
each request carries the address that proxy forwards, so the list still means "these clients". Behind a proxy
elsewhere (not in `forwarded_allow_ips`), every request has the proxy's address: listing it trusts every caller.
Set the list to the web server's address as the API sees it, or `[]` to follow no caller's trace headers.

## Send one test event by hand

Only when you mean to: this sends to Sentry. From `apps/api`:

```sh
uv run --no-sync python -c "import sentry_sdk; from intake_api import observability; assert observability.init('api'); sentry_sdk.capture_exception(RuntimeError('test')); sentry_sdk.flush()"
```

Use `init('worker')` for the worker project. In Sentry the issue shows `RuntimeError` with the message `[not sent]`
(messages are never sent, below), tags `service`, `environment`, `release`.

Web: with the DSN in place, stop the API (`intake-api`), run `pnpm dev` and open `/documents`. The page shows its
"Can't reach the Intake API" error; the web server reports the failed Server Component render (`onRequestError`) to
`intake-web`.

## What is sent, and what never is

Sent: an exception's type and stack trace (file, function, line and the surrounding source lines; no local
variables), the route (`/documents/{document_id}`) or stage, the trace, and IDs as tags: `document_id`, `stage`,
`request_id`, `run_id`, `job_id` (and the web error's `digest`, which matches the web server log). With these, find
the full error in the JSON logs:

```sh
jq -c 'select(.document_id == "<id from the Sentry tag>")'
```

Never sent: exception messages (shown as `[not sent]`: they can quote document text or extracted values), request
and response bodies, cookies, query strings, URL paths outside the route name (a URL is cut to scheme and host: a
webhook URL can carry its secret in the path), headers other than `accept`, `content-length`, `content-type`,
`host`, `x-request-id`, the user, the client IP address, the tenant ID, `extra`, breadcrumbs on the web (a click's
element text or a URL can name a file), file names, logs. Every string kept goes through the same secret patterns as
the logs (`intake_api.logs.SECRET_PATTERNS`; the web keeps a copy in `lib/sentry-scrub.ts`). The home folder in a
file path becomes `~`.

How: the SDKs' own collection is switched off (`data_collection` in Python, `dataCollection` in the web, both at
their most restrictive), then a scrubber on every outgoing event and span keeps only allowlisted fields
(`observability.scrub_event`, `scrub_span`, `scrub_breadcrumb`; `lib/sentry-scrub.ts`). A scrubber that fails sends
nothing (a span, which the SDKs can't drop, goes out as a bare name). Integrations are listed, never auto-enabled:
the SDKs' AI integrations would record prompts and responses, which are document text. Trace headers go out on one
kind of request only: the web server's calls to the Intake API's own origin (below). The API and workers send none
(`trace_propagation_targets=[]`), nor does the browser, so a webhook receiver or a model provider learns nothing. No
Session Replay, no user feedback, no profiling.

Tests: `apps/api/tests/test_observability.py` (fake transport, no network), `apps/web/scripts/sentry.test.mjs`
(`pnpm test`).

## Tracing (S7.2)

Off by default: with `INTAKE_SENTRY_TRACES_SAMPLE_RATE` unset or `0`, no span is sent from any service, whatever a
request's `sentry-trace` header asks (the API and workers keep a sampler that answers 0, since sentry-sdk would
otherwise follow an incoming `sampled=1`; the web sets no sampler, so its SDK records no span). Error reporting is
not affected.

Turn it on, only when you mean to (spans count against the Sentry plan): put a rate in `infra/local/sentry.env` or the
environment, for example `INTAKE_SENTRY_TRACES_SAMPLE_RATE=1.0` for a short local check, restart the API and workers,
and restart `pnpm dev` (the web value is built in). A value outside 0 to 1 stops the service or the build at start.
Turn it off again with `0`.

What a trace carries:

- API request: one segment span per request, named after its route template (`/documents/{document_id}`); a request
  no route matched (a 404) is named `unrouted request`, since its path is the client's text. Attributes: method,
  status code, `url.full` cut to scheme and host, `request_id` and the route's `document_id`. Never the path, the
  query string, headers, the client address or the user agent.
- Stage job: one segment span per job, its own trace, named after the stage (`parse`), op `queue.process`, with
  `stage`, `attempt` (the queue's, from 1), `outcome` (the runner's: `succeeded`, `superseded`, `duplicate`,
  `skipped`, `fenced`, `deferred`; for a job that raised, as the worker's runner recorded the failure: `retrying`
  when the queue retries the attempt, `dead` when it sent the stage dead; `failed` when the job raised anything
  else, an error before any stage run existed, such as a document not visible under the job's tenant, or one
  while recording the failure, which the queue retries as usual; follow-up 235), `document_id`, `job_id` and
  `run_id` (IDs only, as on error events; never the tenant).
- Inside them: each database query (SQLAlchemy; SQL text with every literal replaced by `?`, bound values never
  collected: `database_query_data` off and `hide_parameters` on), each outgoing HTTP call (named method and host:
  the parser, a webhook, a model provider) and each model call (op `gen_ai.chat`, named `chat <model>`, with the
  configured provider's name and kind and the pinned model; its duration is the call's latency; never the prompt,
  images, schema or reply) and each object-store call (op `http.client`, named after the operation and bucket,
  `get uploads`, with `store.operation` and `store.bucket`; never the key, which holds the tenant ID and the file's
  hash; follow-up 234; a streamed read's span covers opening it, up to the first byte).
- Web: page loads, navigations and server requests as the SDK names them (by route where it knows the route; not
  yet checked against a real Sentry, follow-up 233), IDs in any span name replaced by `[id]`, query strings cut.
  The web server's fetches to the API carry `sentry-trace` and `baggage` to the API's origin only
  (`lib/sentry-trace.ts` `apiPropagationTargets`, from `INTAKE_API_URL`), so the API's spans join the web server
  request's trace. The browser sends trace headers to nobody. The API continues an incoming trace only when its
  baggage names the same Sentry organisation as the API's DSN (a sentry.io DSN names one;
  `strict_trace_continuation`) and the request comes from `INTAKE_SENTRY_TRACE_PEERS` (the web server's address):
  another caller's trace headers are dropped before Sentry reads them (`observability.gate_trace_headers`, run by
  `app.IntakeApp` outside Sentry's wrapper), so it can't pick its own sample draw (`sentry-sample_rand`) and have every
  request traced (follow-up 236). Any other request starts a new trace, and no incoming `sampled` flag is followed.

Every span goes through the same allowlist scrubber as events (`observability.scrub_span`, `lib/sentry-scrub.ts`
`scrubSpan`): attributes not on the list are dropped, every string kept goes through the secret patterns. sentry-sdk 3
and the web SDK send traces as streamed spans, never as transaction events; the API drops any event that is not an
error or a message (`_EVENT_TYPES`), so nothing can bypass the span scrubber that way.

Find a trace from a log line: a stage job's span has the `document_id` and `run_id` of its JSON log lines.

## Volume

- API: unhandled errors and 5xx responses, except the API's own 503s (write cap, readiness, a transient database or
  object-store outage): every request gets one in an outage, so they are logged only (`REPORTED_STATUS_CODES`).
- Workers: a stage is reported once, when it goes dead (`worker.ReportingStageRunner`); attempts the queue retries
  are not. A document that dies costs one event, not one per attempt. The stalled-job handler and the sweeper also
  report each stage they end dead, once (`maintenance._report_dead`). Not reported: an operator's action.
- Pushes (`intake.export`, tag `task` = `export`): one event when a push ends without a retry, from the deliver
  worker, or from the stalled-job handler when it ends one: whichever ends it first takes the export's one report
  (`exports.reported_dead_at`, migration 0040). A database outage at the moment a push dies can still cost two: the
  worker reports without the claim, and maintenance again if the job's end wasn't recorded either. Also when the delivery row no longer exists. Not for a refused or
  superseded push, or an endpoint someone disabled. A Drive output that stops is reported once, as a Sheets target is (`DriveOutputDeadLetter`).
- Maintenance tasks: a periodic task (`sweep`, `stalled`, `cleanup`, `queue_age`, `rate_limits`, `orphans`) that
  raises out of itself is reported once per failure streak in its process (`worker.reported_task`, tag `task`): the
  first failure, then nothing until a pass of that task succeeds again. A persistent fault in a task that runs every
  minute therefore costs one event per maintenance process, not 60 an hour; every failure is still logged. Inside
  `stalled`, a single job the handler could not end or handle is reported once per failure streak of its job ID
  (`maintenance._STALLED_FAILING`, kept per queue app, so per maintenance process): the first failing pass reports
  it, later ones only after a pass in which it did not fail (handled, gone or no longer stalled); every failure is
  still logged.
- Traces: none at rate 0 (the default). Above 0, only API requests and stage jobs start one
  (`observability.traces_sampler`); queries and model calls outside them (a maintenance task, the eval harness) don't.
  Each process stops starting traces after `INTAKE_SENTRY_MAX_TRACES_PER_HOUR` in a clock hour (counted as their
  segment span is sent, so the traces running at the cap still finish).
- Each process stops after the hourly cap above; Sentry also drops events over the plan's quota.

## Set by hand in Sentry (bootstrap)

These live in the Sentry UI; nothing in this repo sets them. Check once per project:

1. Settings > Security & Privacy: "Prevent Storing of IP Addresses" on; "Data Scrubber" and "Use Default Scrubbers"
   on (a second, server-side scrub). Spans carry no client address from these SDKs; whether Sentry infers one from
   the connection for streamed spans is not checked here (follow-up 233), so keep this setting on.
2. Settings > Client Keys > the key > Rate Limits: a per-key limit if one service ever floods (no value chosen yet).
3. The org's spike protection on (Settings > Spike Protection), if the plan offers it.
