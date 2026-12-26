# Runbook: Sentry (errors and tracing)

S7.1, D24: Sentry for errors and traces only; logs stay in the JSON log lines (`logs.md`). Three Sentry projects, one
per service: `intake-api`, `intake-worker` (every stage worker and `maintenance`), `intake-web` (browser and web
server). Free Developer plan: 5,000 errors a month (docs/PROJECT.md §4).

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

- API and workers read the file at start (`observability.load_settings`, path `devsetup.sentry_env_file`). The API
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
| `INTAKE_SENTRY_TRACES_SAMPLE_RATE` | `0.1` | share of API requests, stage jobs and web page loads traced; first value, not measured |
| `INTAKE_SENTRY_MAX_EVENTS_PER_HOUR` | `50` | error events one API or worker process sends per clock hour (the web's cap is a constant of 50 per page load or server process); first value, not measured |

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
the SDKs' AI integrations would record prompts and responses, which are document text. No trace headers go out on
any request (`trace_propagation_targets=[]`, `tracePropagationTargets: []`), so a webhook receiver or a model
provider learns nothing. No Session Replay, no user feedback, no profiling.

Tests: `apps/api/tests/test_observability.py` (fake transport, no network), `apps/web/scripts/sentry.test.mjs`
(`pnpm test`).

## Volume

- API: unhandled errors and 5xx responses, except the API's own 503s (write cap, readiness, a transient database or
  object-store outage): every request gets one in an outage, so they are logged only (`REPORTED_STATUS_CODES`).
- Workers: a stage is reported once, when it goes dead (`worker.ReportingStageRunner`); attempts the queue retries
  are not. A document that dies costs one event, not one per attempt. Not reported: a stage marked dead without a
  failing attempt (the stalled-job handler, an operator), maintenance task failures (they are logged).
- Traces: only API requests and stage jobs start one (`observability.traces_sampler`); queries outside them don't.
- Each process stops after the hourly cap above; Sentry also drops events over the plan's quota.

## Set by hand in Sentry (bootstrap)

These live in the Sentry UI; nothing in this repo sets them. Check once per project:

1. Settings > Security & Privacy: "Prevent Storing of IP Addresses" on; "Data Scrubber" and "Use Default Scrubbers"
   on (a second, server-side scrub).
2. Settings > Client Keys > the key > Rate Limits: a per-key limit if one service ever floods (no value chosen yet).
3. The org's spike protection on (Settings > Spike Protection), if the plan offers it.
