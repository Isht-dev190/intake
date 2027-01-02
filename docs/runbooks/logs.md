# Runbook: reading the logs

The API and every worker write their logs to stderr, one record per line (S7.2, `intake_api.logs`). Errors and traces
also go to Sentry when a DSN is set (S7.1, D24, `intake_api.observability`): scrubbed, tagged with the same
correlation fields, and never the log lines themselves; see [sentry.md](sentry.md).

## Format

`INTAKE_LOG_FORMAT` picks the format (validated in `Settings.log_format`):

- `json` (the default): one JSON object per line.
- `text`: `<time> <LEVEL> <logger> <message> [<context fields>]`, for reading in a local terminal.

Each JSON line holds, in this order:

| Field | Always | Meaning |
|---|---|---|
| `ts` | yes | when the record was made, UTC, ISO 8601 with milliseconds and `Z` |
| `level` | yes | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL` |
| `logger` | yes | the module that logged it (`intake_api.stages`, `procrastinate.worker`, `uvicorn.access`, ...) |
| `message` | yes | the message, arguments filled in |
| `request_id` | in an API request | the request's id (below) |
| `tenant_id` | in a stage job | the job's tenant |
| `document_id` | in a stage job, or an API route with `{document_id}` in its path | the document: the correlation id |
| `stage` | in a stage job | `parse`, `extract`, `validate` or `deliver` |
| `job_id` | in a queued stage job | the Procrastinate job id |
| `run_id` | in a stage job, once its attempt is recorded | the attempt's `stage_runs.id` |
| others | when the call passes `extra=` | for example `generation`, `queue`, `error_class` |
| `exc`, `stack` | when there is one | the traceback or stack, in the same line |

Context values are strings. A field the call passes in `extra=` wins over the bound context of the same name.

## Following one document

Every line logged while a stage job runs carries its `document_id`, including lines from code the job calls (the
provider call in extract, the parser client, the webhook sender), across `await`, tasks and `asyncio.to_thread`. So:

```sh
uv run intake-worker extract 2>&1 | jq -c 'select(.document_id == "<id>")'
```

Then the run that failed: `select(.run_id == "<stage_runs id>")`, and the same id in `GET /runs/stages`.

Not covered yet: the upload route (the new document's id is not in its path), the API's `tenant_id`, and work handed to
an executor with `loop.run_in_executor` (which does not copy the context; `asyncio.to_thread` does). `logs.bind` adds
a field inside a request or job when a route learns one.

## Request ids

The API reads `X-Request-ID` from the request. A value of 1 to 64 characters from `A-Z a-z 0-9 . _ -` is kept, so an
upstream proxy's id carries through; anything else is replaced by a new random id, so a client cannot write arbitrary
text into the logs. The id is sent back in the `X-Request-ID` response header, on every response including refusals:
quote it when reporting a failed request.

## Redaction

Code must not log secrets. As a backstop, every line is passed through `logs.redact` before it is written, which
replaces these shapes with `[redacted]` (the prefix stays, so the line still shows what kind of value nearly leaked):
webhook signing secrets (`whsec_`), API keys (`intk_`), web session tokens (`ises_`), `Bearer` tokens, Google API keys
(`AIza...` and the `AQ.` form), Google OAuth access (`ya29.`) and refresh (`1//`) tokens, the password in a
`scheme://user:password@host` URL, and the value of credential-named query parameters (`token`, `access_token`,
`refresh_token`, `api_key`, `key`, `secret`, `password`, `sig`, `code`, `state`). If a redacted value shows up in the
logs, treat it as a bug in the line that logged it: find it by `logger` and fix the call; do not widen the patterns
instead.

uvicorn's access line (`logger` `uvicorn.access`) keeps the client, method, path and status but never the query
string (`logs.AccessQueryFilter`): the Google Drive callback's carries an authorization code and its state, and
`GET /documents?q=` a person's search text.

Document contents and extracted values are never logged on purpose either (CLAUDE.md §8); redaction does not look for
them.
