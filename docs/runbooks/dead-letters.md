# Runbook: recover dead-lettered documents

A stage goes `dead` when its error is permanent, or when a transient error has used all of the stage's attempts
(`queue.retry_policy`, full jitter; first values, not measured): parse, extract and validate 5 attempts, 2 s base, cap
300 s (at most 30 s of waits); deliver 10 attempts, 5 s base, cap 30 min (at most about 43 min of waits; ADR 0015
amendment 2026-12-27). The stage workers, the stalled-job handler and the sweeper all use these per-stage numbers.
The document then stays at its position with `stage_status = dead` and `failed_stage` set, and only an operator moves it again
(ADR 0012). The UI shows it as `Failed` (`documents.status_label`). A `waiting` document (deferred by a spend cap, a
provider quota or a provider pause) is not dead: it resumes on its own.

The examples use the local API (`uv run intake-api`, port 8000) and an API key in `$KEY`
(`uv run intake-keys create --tenant <id>`; from a loopback client the local dev tenant needs no header).

## 1. Find them

```sh
curl -s -H "Authorization: Bearer $KEY" "http://127.0.0.1:8000/runs/stages?outcome=dead&limit=200"
```

Each item has `document_id`, `generation`, `stage`, `attempt` and `error_class` (`runs.list_stage_runs`). For one
document: `GET /documents/{id}` (its `position`, `stage_status`, `failed_stage`, `generation`) and, for a dead
delivery, `GET /documents/{id}/deliveries` (`status`, `attempts`, `last_status_code`, `last_error_class`;
`webhooks.list_deliveries`).

## 2. Fix the cause first

Read `error_class` before retrying: a retry of a document whose cause is still there spends a full set of attempts
again and goes `dead` again. Attempts count from the stage's last `dead` run, so a retry always starts at attempt 1:
every path that ends a stage dead leaves that mark (the runner, the stalled-job handler and the sweeper).

| `error_class` (examples) | Usually means | Then |
|---|---|---|
| `ProviderUnavailableError` | the model provider was down, timed out or answered 5xx for longer than the provider pause could bridge (each failed probe uses an attempt; follow-up 118) | check the provider (and `docs/runbooks/provider-pause.md`), then retry |
| `DeliveryFailed` at `accepted`, deliveries `last_status_code` 5xx or a connection error | the receiver was down | check the receiver, then retry |
| `WorkerLost` on a `retrying` run, then `dead` | a worker died on this document every time | look at the worker logs for this `document_id` before any retry |
| `SweptDead` on the last run | a marker run: the sweeper (or the stalled-job handler) ended the stage while its last attempt had ended `succeeded`, `duplicate` or `superseded` without that result reaching the document; the run before the marker keeps its own outcome | look for a lost or hand-deleted job, then retry |
| `PermanentError` at `accepted` (a receiver 4xx or redirect, a refused URL) | the receiver or the endpoint | fix the receiver, then retry: a retry sends `dead` delivery rows again (`deliver.DeliverStage`) |
| `ContextLimit` at `parsed` (the model call's `extraction_runs` row is `invalid` with the same class) | the model's reply reached 95 % of the context window it was sent with (`context_tokens`, Ollama's `num_ctx`), so the prompt may have been cut; permanent, so no queue retry | raise `INTAKE_OLLAMA_NUM_CTX` for the extract worker and restart it, then retry: a retry with the same window fails the same way |
| `OutputLimit` at `parsed` | the reply was cut by the output limit and failed the schema, and so did its repair | raise `INTAKE_OLLAMA_MAX_OUTPUT_TOKENS` (or `INTAKE_GEMINI_MAX_OUTPUT_TOKENS`) and restart the extract worker, then retry; or reprocess after a prompt or schema change |
| `ProviderBadResponseError`, `ProviderRefusedError`, `DataGuardRefusal` at `parsed` | the model's reply, or the data guard (ADR 0004) | a retry repeats the same call; change the configuration or the code, then reprocess |

## 3a. Retry: run the dead stage again (same generation)

```sh
curl -s -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"generation": 1}' http://127.0.0.1:8000/documents/<document id>/retry
```

`generation` is the document's current one, from `GET /documents/{id}`. The API sets the stage back to `ok` and
enqueues it in the same transaction (`documents.retry_stage`). 409 with "no failed stage at that generation" means
the document is not dead at that generation (already retried, reprocessed, or `waiting`); 404 means no such document
for this tenant. 409 with "a job for that stage is already queued" means a queue retry of that stage and generation,
left from before the stage went dead, is still `todo` in the queue, and nothing was changed (follow-up 22): wait until
that job has run (it ends skipped, since the stage is dead, or failed; `procrastinate_jobs` for the document ID),
then retry, or reprocess (3b), which supersedes the old generation's job. A retried
delivery sends the same `webhook-id` to the same endpoints as before, so receivers can deduplicate (ADR 0018); rows
already `delivered` are not sent again (`deliver._outbox`).

## 3b. Reprocess: a new generation from `received` or `parsed`

```sh
curl -s -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"from_position": "parsed", "generation": 1}' http://127.0.0.1:8000/documents/<document id>/reprocess
```

- `received` parses again; `parsed` extracts again from the current parse output (only a document that was parsed).
- The generation goes up by one; jobs of the old generation become `superseded` and store nothing, and an open
  review task of an older generation is closed as `superseded` (`documents.reprocess`).
- Reprocessing from `parsed` or `received` makes a new model call in a model extract mode: it is not free when the
  provider is paid.
- The new generation has a new event ID, so receivers see a new `webhook-id`, and its deliveries go to the endpoints
  enabled when its deliver stage first runs.

## 4. Check

`GET /documents/{id}` until `position` moves on and `stage_status` is `ok`; `GET /runs/stages?outcome=dead` no longer
lists the new attempt. In drill `fault-drill-20261224-203321` both recoveries were done this way (provider down, then
webhook 500) and each document was delivered once; in `fault-drill-20261225-062043` the webhook-500 one was. The
runbook drill (`scripts/runbook_drill.py`, step `dead-letter-retry`; `runbook-drill.md`) runs sections 1, 2, 3a and
4 as written for a receiver's 410 at deliver (`PermanentError`), including the 409 of a second retry; recorded run
`runbook-drill-20261228-155604-543-f183`.

## Limits

- One request per document: there is no bulk retry. With the 1.3 policy, a receiver down for about a minute sent
  every document reaching deliver `dead` (drills `fault-drill-20261224-203321` and `fault-drill-20261227-084148`);
  the longer deliver schedule now in effect is meant to remove most of these, which no drill has shown yet
  (follow-up 93).
- The document page has Retry and Reprocess buttons with an inline confirm (`app/documents/[id]/result-actions.tsx`,
  forwarded to the same two routes); this runbook and its drill use the API, not the buttons.
