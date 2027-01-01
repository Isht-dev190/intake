# Runbook: run the workers

Each pipeline stage has its own queue and its own worker process, connected as that stage's own database role
(ADR 0012, ADR 0017). Code: `apps/api/src/intake_api/worker.py`. Run the commands from `apps/api`.

## Before you start

- Compose `db`, `objects`, `s3` and `parser` healthy: `docker compose ps` (from the repo root).
- Credentials written once: `uv run intake-dev credentials`; roles and tables: `uv run intake-db setup`.
- A worker reads its credentials folder (`infra/local/credentials/<role>/`) when it starts (`settings.load_settings`),
  so restart it after a password or key rotation (`docs/runbooks/local-db-auth.md`).

## Start

| Stage | Command | Runs as | Notes |
|---|---|---|---|
| parse | runs in Compose: `docker compose up -d parse-driver` (repo root) | `parse_driver` | `compose.yaml` runs `intake-worker parse` in the `intake-api:dev` image. The parser is only on the internal `parse` network and publishes no port, so a parse worker on the host cannot reach it |
| extract | `uv run intake-worker extract` | `extract` | `INTAKE_EXTRACT_MODE` is unset by default: each provider runs its own mode (Ollama `hybrid`, Gemini `text`; below). `text`, `image` or `hybrid` sets one mode for every provider; `rules` (the rules baseline) needs no provider. The model modes need `INTAKE_OLLAMA_URL`/`INTAKE_OLLAMA_MODEL` or the Gemini key (`providers.ProviderSettings`); the worker refuses to start on an `INTAKE_OLLAMA_URL` that is not a Tailscale IPv4 (100.64.0.0/10) or loopback address (ADR 0004, follow-up 218; a LAN or public address, a MagicDNS name and Tailscale IPv6 are refused, the error naming the setting, never its value; `ollama.md` step 11). The provider pause reads `INTAKE_EXTRACT_PAUSE_ON_QUOTA` (default `true`) and `INTAKE_EXTRACT_FREE_PROBES` (default 0, ADR 0015 as accepted; above 0, the proposed amendment of 2026-12-29, a failed probe defers its document as `ProviderProbeFailed` instead of using an attempt) at start (`provider-pause.md`) |
| validate | `uv run intake-worker validate` | `validate` | |
| deliver | `uv run intake-worker deliver`, or in Compose `docker compose --profile deliver up -d deliver` (repo root; one or the other, not both) | `deliver` | Webhooks must be `https`; local plain-http receivers need `INTAKE_WEBHOOK_ALLOW_LOOPBACK=true` and `INTAKE_WEBHOOK_LOOPBACK_PORTS` (`deliver.WebhookSettings`) and the native worker: in the container, loopback is the container itself. The Compose service's networks are below |
| maintenance | `uv run intake-worker maintenance` | `maintenance` | Every minute: `sweep`, `stalled`, `queue_age`; hourly at :17 `cleanup`, at :41 the ended rate-limit counters and at :53 finished Sheets revokes (below); every 5 min `drive_revokes`, Drive revokes past their deadline; every 10 min the orphan sweep, in delete mode, only as below (`worker.register_maintenance`) |

### The extract stage's input mode

| `INTAKE_EXTRACT_MODE` | What the model is sent |
|---|---|
| unset (default) | the default of the provider that serves the document (`extract.DEFAULT_INPUT_MODES`, ADR 0014): Ollama `hybrid`, its Eval 0 winner; Gemini `text`, until it has a winner |
| `text` | the parsed text |
| `image` | the page images, no text; a document whose parse stored no page image goes `dead` |
| `hybrid` | the page images and the parsed text; a document whose parse stored no page image is sent as text and always goes to review; one with only some page images (or more than 4) is sent with those, and the rules decide (follow-up 976) |
| `rules` | nothing: the rules baseline reads the parsed text, and no provider or key is loaded |

At start the worker logs the modes in use: `extract input modes: ollama hybrid, gemini text (each provider's default)`.
An empty value (`INTAKE_EXTRACT_MODE=`) is refused; leave the variable out. The mode follows the provider that serves
the call: a document tried on one provider and later on another has each call recorded in that provider's mode. The
router itself picks one provider per run (the first the data guard allows, or `INTAKE_EXTRACT_PROVIDER`) and never
moves a failed call to another one.

Hybrid with no page image (follow-up 976; a proposed note in ADR 0014, waiting for the maintainer): the document is
extracted in text mode, and the worker logs `the parse stored no page image (<reason>): extracting in text mode instead
of hybrid` with the `document_id`, once per attempt (a deferred or retried document logs it again). The reason is the
parser's (`not_rendered`, `over_budget`, `unreadable`). Validate then always sends it to review: the verdict's first
result is a failed `page_images_read`, which the result page and the review page show with its reason. To list such
runs: `SELECT document_id FROM extraction_runs WHERE input_mode_requested = 'hybrid' AND input_mode = 'text'`.

Upgrading a database to migration 0041: apply it first, then restart the API, then the validate workers, then the
extract workers. In between:
- an older extract worker leaves `input_mode_requested` NULL, as on every row from before 0041. Validate then sends a
  model's text run to review if its parse stored no page image, because it may have been a fallback. A run configured
  for text is reviewed too in that case, once, for a document still waiting at `extracted`;
- an older validate worker ignores the new column and can accept a fallback, which is why validate restarts before
  extract;
- on a database still at 0040, a newer extract worker makes the call and can't record it, and a newer validate worker
  can't read the extraction: both end their documents `dead` (`ProgrammingError`), to be retried after the migration,
  and the document's result answers 500. Nothing is accepted.

Verdicts already stored are not changed: a fallback accepted before the upgrade stays accepted.

### The orphan sweep and the shared object store

The object store is one SeaweedFS for every database on this machine: the dev database, the tests' and the drills'
scratch ones. The orphan sweep (`maintenance.sweep_orphans`) deletes an object when the database it is connected to
has no row for it, and the fixed tenants (public-samples, local-dev) exist in every database, so a sweep on the
wrong database would delete the dev database's objects. Two settings (`settings.py`) decide whether it deletes:

| Variable | Default | Meaning |
|---|---|---|
| `INTAKE_ORPHAN_SWEEP` | `on` | `off`: the worker doesn't schedule the sweep at all (logs `orphan sweep off`) |
| `INTAKE_ORPHAN_SWEEP_DATABASE` | `intake` (the dev database, from the default `INTAKE_DATABASE_URL`) | the one database a delete pass may run on; every pass compares it with `current_database()` |

A pass on any other database lists nothing, deletes nothing and logs `orphan sweep <bucket>: refused, nothing
deleted: connected to database ...`. Keys whose tenant the database doesn't have are another database's: counted
as `foreign` in the pass's warning line and left alone. The fault drill's maintenance worker runs with
`INTAKE_ORPHAN_SWEEP=off`. A deployment with its own store per database names its database here. The durable fix
(a store-ownership marker, or one bucket pair per database) is follow-up 328.

### Ended rate-limit counters

`maintenance.prune_rate_limits` (follow-up 540, migration 0031) deletes `rate_limits` rows whose window started
more than `ratelimit.MAX_WINDOW_S` (3600 s, the upper bound of every window setting) plus
`maintenance.RATE_LIMIT_MARGIN_S` (600 s) ago: write, IMAP, `read:` and `cb:` counters alike. It runs tenant by
tenant as `maintenance` under RLS, at most `RATE_LIMIT_BATCH` (500) rows per transaction and
`RATE_LIMIT_PASS_LIMIT` (10 000) per pass, hourly at :41 (`maintenance.RATE_LIMIT_CRON`); all first values, not
measured. A deleted counter starts again at 1 on its next hit, as an ended window would. It never reads or changes a
count, and a live window is never deleted. A tenant whose batch fails logs `rate limits not pruned for a tenant` and
is tried again on the next pass. Registered in `worker.register_maintenance` as the periodic task `rate_limits`
(`tests/test_sweeper_attempts.py`); not yet seen running in a maintenance worker against the dev database. To check
by hand (admin connection): `SELECT count(*) FROM rate_limits WHERE window_start < now() - interval '130 minutes'`
(the 70-minute bound plus one hourly pass) should be 0 while the maintenance worker runs and no pass hits its limit.

### Drive and Sheets revokes

`drive_revokes` (`maintenance.expire_drive_revokes`, follow-up 174) ends every tenant's queued Drive revoke past its
deadline that no poller holds, through `intake_expire_drive_revokes()` (migration 0034): the token is deleted
unrevoked, `revoke_status: expired`, and the pass sends one Sentry event carrying the count (`expired_count`) plus one
warning line per connection (`docs/runbooks/google-drive.md` section 5). The deadline is the one the disconnect stored
on the connection (`revoke_deadline_at`, from the API's `INTAKE_DRIVE_REVOKE_DEADLINE_S`), so the maintenance worker
needs no Drive setting.

`sheets_revokes` (`maintenance.prune_sheets_revokes`, follow-up 168) deletes finished Sheets revokes (`revoked`,
`failed`, `superseded`, `skipped_shared`; they hold no token) whose `finished_at` is more than
`maintenance.SHEETS_REVOKE_KEEP_S` (30 days, a first value) ago, through `intake_prune_sheets_revokes` (migration
0034): at most `maintenance.SHEETS_REVOKE_PRUNE_MAX_ROWS` (10 000) a pass, oldest first, never a `pending` one, and never a tenant's newest, which the Sheets status shows. The
function refuses a keep under 1 day. Neither pass has yet been seen running in a maintenance worker against the dev
database (`tests/test_sweeper_attempts.py` checks the schedule, `tests/test_sheets_revoke_retention.py` and
`tests/test_drive_revoke_deadline.py` the functions).

`--concurrency N` (default 1) sets how many jobs one process runs at once (`worker.main`). The extract worker also
caps calls in flight per provider (`INTAKE_OLLAMA_MAX_CONCURRENCY`, default 1; `INTAKE_GEMINI_MAX_CONCURRENCY`,
default 2; first values, not measured).

Without the maintenance worker, nothing retries a job whose worker died and nothing re-enqueues a document that
lost its job. Run it whenever any stage worker runs.

Logs go to stderr (`logs.configure`; reading them: `docs/runbooks/logs.md`). A worker logs
`worker starting` with its queue and role once it has connected.

## Check

From the repo root (the superuser over the container's trusted unix socket; read-only queries):

```sh
docker compose exec -T db psql -U intake -d intake -c \
  "SELECT queue_name, status, count(*) FROM procrastinate_jobs GROUP BY 1, 2 ORDER BY 1, 2"
```

`todo` jobs that do not go down mean no worker is consuming that queue. `doing` jobs with no live worker are picked
up by the maintenance worker's stalled check once their worker has missed heartbeats for 120 s
(`queue.STALLED_AFTER_S`), at the next minute's check. In drill `fault-drill-20261224-203321` a killed extract
worker's document was delivered 182.5 s after the kill.

Per-stage run history is in the API: `GET /runs/stages?stage=extract&outcome=retrying` (`runs.py`).

## Stop

The first Ctrl+C (or SIGTERM) stops taking jobs and waits for the running ones to finish, with no time limit
(`queue.run_worker` sets no `shutdown_graceful_timeout`); Procrastinate then removes its handler, so a second Ctrl+C
stops the process at once. A held model call can take up to the provider timeout (120 s for Ollama, 60 s for
Gemini; `providers.ProviderSettings`). A hard kill is safe but slow: the job
stays `doing` until the stalled check retries it, which uses one of the stage's 5 attempts (`queue.RetryPolicy`), and
the lost stage run is closed as `WorkerLost` by the next run (ADR 0011).

## Deliver worker network egress

The deliver worker is the only process that connects to addresses a tenant chooses (ADR 0018). What it needs:
Postgres as `deliver`, the system DNS resolver, and outbound HTTPS to the receivers' global addresses on whatever port
their URLs name (any port from 1 to 65535; plain http only to loopback with the dev switch). It needs no object store,
no parser network, no tailnet and no model provider: it reads only its tables and the webhook secrets.

In code, every attempt resolves the host, refuses any address that is not global unicast (private, loopback unless
the dev switch allows it, link-local and cloud metadata, CGNAT and Tailscale's 100.64/10, multicast, and IPv4 carried
in IPv6), connects only to the addresses it checked, and never follows a redirect (`deliver.check_url`,
`address_allowed`; tests in `apps/api/tests/test_deliver.py`, threat model §3.8). Run natively, that check is the
only egress limit: the worker shares the host's network, so a bug in it would reach everything the host reaches.

### The opt-in Compose service

The native worker above is the default. The Compose service `deliver` (follow-up 78) is **opt-in**: it is behind the
profile `deliver`, so a plain `docker compose up` never starts it; start it with
`docker compose --profile deliver up -d deliver` (repo root, after building `intake-api:dev`). It puts a network
limit under the SSRF check. It is on two networks of its own and not on `default`:

| Network | Kind | Members | What deliver uses it for |
|---|---|---|---|
| `deliver-db` | `internal: true`, no bridge address (`inhibit_ipv4`, as `parse`) | `db`, `deliver`, `sheets-exporter` | Postgres as `deliver` |
| `deliver-egress` | an ordinary bridge (outbound NAT) | `deliver`, `sheets-exporter` | DNS (Docker's resolver) and the receivers |

The Sheets exporter is the deliver service's second process (ADR 0025) and needs the same two things (Postgres and
Google), so it moved off `default` onto the same pair. `db` is on `default` too, for the parse driver and the API's
pollers. The service mounts only `credentials/deliver/intake_database_password` (`devsetup.DELIVER_WORKER_FILES`):
no object-store keys, not the deliver folder's OAuth client file. Tests read the layout from `compose.yaml` and from
`docker compose config` (`apps/api/tests/test_compose_config.py`: every network's members, `parse` kept to the parser
and its driver, `db` on `default` and `deliver-db` only, with negatives).

**Run one deliver worker, native or container, not both.** Both take jobs from the same `deliver` queue, so each
document's delivery goes to whichever worker claims it first:

- the network limit holds only for the jobs the container takes; the native worker's share has the SSRF check alone;
- the two read their settings separately: a loopback receiver (`INTAKE_WEBHOOK_ALLOW_LOOPBACK` on the host) is the
  container itself inside it, so the same endpoint is delivered or refused depending on which worker took the job;
- the container runs the code the `intake-api:dev` image was built from, the native worker the checkout's code.

Stop the native worker before starting the container (and the other way round).

### What the networks stop, and what they don't

`deliver` has no Compose-network route to any other service: the object store, the parse driver, the parser and the
pollers are not on its networks, their names don't resolve there, and their addresses don't answer.
`scripts/probe_deliver_network.py` checks that and records it (`docs/runs/deliver-network-*.json`): it starts the
stack in a project of its own (`intake-deliver-netprobe`, never `intake`) with the published ports removed and the
parse driver and deliver running a sleep, probes from inside `deliver` (TCP connects closed at once, name lookups; no
byte sent), and removes everything it started. Checks: the networks' members, `db:5432` connects, `objects`, `s3`,
`parser` and `parse-driver` don't resolve, the others' `default`- and `parse`-network addresses don't connect,
exactly one default route via `deliver-egress`, and a public address connects. Run it from the repo root once
`intake-api:dev` and `intake-parser:dev` are built: `python scripts/probe_deliver_network.py` (add
`--ollama-url`, or set `INTAKE_OLLAMA_URL`, to record whether Ollama answers; only the address's class is recorded).
No record from a clean commit exists yet.

It is not "egress to the internet only". `deliver-egress` NATs to whatever the Docker host can route to: the host
itself, the LAN and the tailnet. What deliver reaches outside Compose is recorded as facts, never as a pass. A run of
the probe on a dirty tree on Docker Desktop (2026-12-30; not a record) connected, with no credential, through
`host.docker.internal` (a private address) to:

| Port | Whose port (what listened was not looked at) | What stands between deliver and it |
|---|---|---|
| 8000 | the native API's, on 127.0.0.1; the API serves the `local-dev` tenant without a key to a loopback caller (whether Docker Desktop's forwarding makes the container's connection look like one was not checked) | the SSRF check alone |
| 3000 | the web app's | the SSRF check alone |
| 5432, 8333 | the dev stack's published database and object store | the SSRF check, then a role's password or a key pair (deliver holds only its own role's password) |

The egress network's gateway address answered all four ports with a refusal (no listener there). Ollama on the tailnet was not probed in that run. Only the SSRF
check keeps deliver from those addresses (all private, loopback or CGNAT). Closing the gap at the network layer
needs host firewall rules (Docker's `DOCKER-USER` chain on a Linux host) or the egress proxy ADR 0018 plans for a
deployed backend.

## Not covered

- Only the parse driver and, opt-in, the deliver worker run as Compose services: on this machine the other stage
  workers run on the host and stop with the terminal. The Drive poller (`drive-poller`, profile `drive`) and the
  Sheets exporter (`sheets-exporter`, profile `sheets`) are opt-in Compose services (`google-drive.md`,
  `google-sheets.md`).
- No supervisor restarts a crashed host worker.
