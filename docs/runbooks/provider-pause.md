# Runbook: a provider pause (inspect, clear)

The extract stage pauses a model provider that keeps failing, so documents wait instead of burning attempts
(ADR 0015 §2.3). Code: `apps/api/src/intake_api/containment.py` (`ProviderPauses`); state: the `provider_pauses`
table (migration 0014), one row per provider (`ollama`, `gemini`; `providers.load_providers`). All numbers below are
first values, not measured.

## What starts and ends a pause

- 3 transient failures in a row (`PAUSE_AFTER_FAILURES`: timeouts, connection errors, 5xx, 408, 429) pause the
  provider for 60 s, doubling with each pause in a row, capped at 1 h (`PAUSE_BASE_S`, `PAUSE_CAP_S`). The count
  starts again after 10 min without a failure (`FAILURE_WINDOW_S`).
- `INTAKE_EXTRACT_PAUSE_ON_QUOTA` (on by default since the maintainer's decision of 2026-12-27, ADR 0015
  amendment; `settings.extract_pause_on_quota`): one HTTP 429 whose body names a per-day quota
  (`containment.is_daily_quota`) pauses the provider at once, for the longer of its Retry-After and its `RetryInfo`
  delay, kept within 15 min to 24 h (`quota_pause_s`). One such 429 stops every tenant's extraction on that provider
  until the quota resets. Any other 429 counts as one failure in a row, like a 5xx. Set it to `false` to count a
  daily-quota 429 as one failure too; the extract worker reads it at start, so restart the worker after changing it.
- While paused, a document at `parsed` defers (`ProviderPaused`) to the pause's end plus 0 to 60 s, makes no call and
  uses no attempt: `GET /documents/{id}` shows `stage_status` `waiting`, and `GET /runs/stages?outcome=deferred`
  lists the deferred runs.
- After the pause, one caller takes the probe lease (at most 300 s) and calls; the others defer to the lease's end
  plus 0 to 15 s. The probe's success ends the pause and brings the waiting documents' extract jobs forward
  (staggered, at most 50; "Waking" in `containment.py`); its failure pauses again, longer.
- `INTAKE_EXTRACT_FREE_PROBES` (`settings.extract_free_probes`, 0 to 50, **0 by default**: ADR 0015 as accepted;
  above 0 is the proposed ADR 0015 amendment of 2026-12-29, follow-ups 118 and 640, not yet chosen by the
  maintainer): with 0 a failed probe uses one of the probing document's attempts. Above 0, a probe whose call fails
  transiently (not a 429) defers its document to the new pause's end plus 0 to 60 s with the waiting reason
  `ProviderProbeFailed` instead of using an attempt, at most that many times per generation since the document's
  last dead mark (a manual retry of a dead stage gives a fresh set); past that a failed probe is an attempt again.
  The call is still made and recorded, and the pause still backs off. `GET /documents` shows `ProviderProbeFailed`
  as `waiting_reason` (the web has no label for it, as for `ProviderPaused`); the extract worker logs
  `probe failed: free probe <n> of <N>` (info) or `probe failed and the document's <N> free probe(s) are used up:
  an attempt` (warning). Read at worker start: restart the extract worker after changing it.
- A paused provider does not stop the other provider or the rules baseline. There is no failover.
- A document that keeps deferring for 7 days goes `dead` with `DeferralLimitReached` (`queue.MAX_DEFERRED_WAIT`).

## Inspect

`GET /healthz/ready` (no credential) and `GET /runs/summary` carry `providers`: each provider whose pause no success
has cleared yet, with `state` `paused`, `probing` or `pause_ended`, `paused_until` and `reason`. A `paused` or
`probing` provider makes readiness `"status": "degraded"` with HTTP 200 (`health.py`); the `/runs` screen shows the
same list as text. The extract worker logs it (JSON lines, with `provider`):

- `provider paused until <time> (failures|quota|probe failed; <n> failure(s) in a row, pause <n>)` (warning);
- `provider pause over: probing`, then `provider resumed after <n> pause(s)` (info).

The table, from the repo root (the superuser over the db container's trusted unix socket; read-only):

```sh
docker compose exec -T db psql -U intake -d intake -c \
  "SELECT provider, consecutive_failures, pauses, paused_until, reason, last_status, probe_until, now() FROM provider_pauses"
```

`paused_until` in the future: paused. `probe_until` set: a probe is in flight. `reason` is an error class and
status, never a provider message.

## Clear

Usually do nothing: the pause ends by itself, and clearing it early against a provider that is still down only
spends 3 more calls before it pauses again. Clear it by hand only when the provider is known to be back (for
example, a quota pause that was set for hours and the quota was raised). The same reset the code does on a success
(`containment._RESET`; `pause_epoch` is kept on purpose):

```sh
docker compose exec -T db psql -U intake -d intake -c \
  "UPDATE provider_pauses SET consecutive_failures = 0, pauses = 0, paused_until = NULL, reason = NULL,
   last_status = NULL, probe_token = NULL, probe_until = NULL, updated_at = now() WHERE provider = 'gemini'"
```

It prints `UPDATE 1` (`UPDATE 0`: no row for that provider, nothing changed). Then `GET /healthz/ready` no longer
lists the provider and is `ok` again (unless the object store is down), and a new document calls the provider at
once.

Clearing the row does not wake documents that already deferred: each keeps its scheduled time (the pause's end plus
jitter, as it was when it deferred). Nor does the next successful call: a success wakes the waiting documents only
when it clears a pause itself (`containment.ProviderPauses.answered`), and after a clear by hand there is none left.
There is no command to bring them forward; they run then.

## Not covered

- Drilled against fakes only (latest `fault-drill-20261229-131242`, clean 7a016e5, `docs/incidents/`): refused
  connections and a tarpit (the pause started after 3 failures, the document recovered on its own), Google-style
  quota 429s from the fake with `INTAKE_EXTRACT_PAUSE_ON_QUOTA` on (the pause's end brought forward on the scratch
  database, not waited out), and a pause outlasting a document's attempts: with free probes off the document went
  `dead`, with `INTAKE_EXTRACT_FREE_PROBES=3` it waited and was delivered (follow-up 118). Not drilled: a real
  Ollama stopped over Tailscale, a real 429 (follow-up 84).
- The runbook drill script runs Inspect and Clear as written (`scripts/runbook_drill.py`, step
  `provider-pause-clear`; `runbook-drill.md`) against a live pause from refused connections (a fake Ollama), on a
  scratch database: readiness `degraded` with the provider `paused`, the UPDATE, readiness `ok`, a new document
  extracted with no deferral, the deferred one left at its schedule. Recorded run `runbook-drill-20261228-155604-543-f183`; not
  against a quota pause or a real provider.
- With `INTAKE_EXTRACT_FREE_PROBES` at 0 (the default) each failed probe uses one of the probing document's 5
  attempts (follow-up 118); the free-probe bound counts per generation since the last dead mark, not per outage
  (follow-up 640).
- The `/runs` screen's provider line has not been seen in a browser with a provider paused (follow-up 105); no
  alert other than the log warning and readiness.
