# Runbook: a provider pause (inspect, clear)

The extract stage pauses a model provider that keeps failing, so documents wait instead of burning attempts
(ADR 0015 §2.3). Code: `apps/api/src/intake_api/containment.py` (`ProviderPauses`); state: the `provider_pauses`
table (migration 0014), one row per provider (`ollama`, `gemini`; `providers.load_providers`). All numbers below are
first values, not measured.

## What starts and ends a pause

- 3 transient failures in a row (`PAUSE_AFTER_FAILURES`: timeouts, connection errors, 5xx, 408, 429) pause the
  provider for 60 s, doubling with each pause in a row, capped at 1 h (`PAUSE_BASE_S`, `PAUSE_CAP_S`). The count
  starts again after 10 min without a failure (`FAILURE_WINDOW_S`).
- With `INTAKE_EXTRACT_PAUSE_ON_QUOTA=true` (off by default; `settings.extract_pause_on_quota`), one HTTP 429 pauses
  the provider at once for its Retry-After, kept within 30 s to 24 h (15 min without one). This is a proposed
  deviation from ADR 0015 awaiting the maintainer (follow-up 113): with it on, one daily-quota 429 stops every
  tenant's extraction on that provider for up to a day. It is read by the extract worker at start; restart the
  worker after changing it.
- While paused, a document at `parsed` defers (`ProviderPaused`) to the pause's end plus 0 to 60 s, makes no call and
  uses no attempt: `GET /documents/{id}` shows `stage_status` `waiting`, and `GET /runs/stages?outcome=deferred`
  lists the deferred runs.
- After the pause, one caller takes the probe lease (300 s) and calls; the others re-check every 30 to 45 s. The
  probe's success ends the pause; its failure pauses again, longer.
- A paused provider does not stop the other provider or the rules baseline. There is no failover.
- A document that keeps deferring for 7 days goes `dead` with `DeferralLimitReached` (`queue.MAX_DEFERRED_WAIT`).

## Inspect

Nothing in the API or the UI shows a pause yet (follow-up 105). The extract worker logs it (JSON lines, with
`provider`):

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

Clearing the row does not wake documents that already deferred: each keeps its scheduled time (the pause's end plus
jitter, as it was when it deferred). There is no command to bring them forward; they run then.

## Not covered

- Drilled with refused connections only (runs `fault-drill-20261225-060606` and `fault-drill-20261225-062043`,
  `docs/incidents/`): the pause started after 3 failures and the document recovered on its own. Not drilled: a 429,
  `INTAKE_EXTRACT_PAUSE_ON_QUOTA`, a pause outlasting a document's attempts (follow-ups 84, 118), and clearing by
  hand (the SQL above is the code's reset, not run against a live pause).
- Each failed probe uses one of the probing document's 5 attempts (follow-up 118).
- No pause state in `/healthz/ready` or the UI (follow-up 105); no alert other than the log warning until Sentry
  (S7.1).
