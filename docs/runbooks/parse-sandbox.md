# Runbook: parse sandbox health

Two Compose services do the parsing (ADR 0010): `parser`, the untrusted Docling parser on the internal `parse`
network only, and `parse-driver`, the trusted parse-stage worker (`intake-worker parse`) on both networks. Config:
`compose.yaml`; the parser's supervisor: `apps/parser/src/intake_parser/supervisor.py`. Run the commands from the
repo root.

## Is it up?

1. `docker compose ps parser parse-driver`: `parser` should be `Up ... (healthy)`. Its healthcheck calls its own
   `GET /healthz` every 10 s (`compose.yaml`). `parse-driver` has no healthcheck; `Up` is all Compose shows.
2. The driver can reach the parser (the only peer it is allowed):
   ```sh
   docker compose exec -T parse-driver python -c "import urllib.request as u; print(u.urlopen('http://parser:8080/healthz', timeout=5).read().decode())"
   ```
   prints `{"status":"ok"}` (the same check as `test_the_parser_answers_its_driver`). `GET /ready` answers 503 while
   a document is being parsed (one at a time) and 200 when idle.
3. Restarts: `docker inspect -f '{{.RestartCount}} {{.State.StartedAt}}' intake-parser-1`. The supervisor exits
   on purpose when the cleanup after a document fails or finds anything left (fail closed), and Compose restarts it
   (`restart: unless-stopped`). A rising count means documents are leaving something behind: read
   `docker compose logs --tail 200 parser`.
4. Documents stuck at `received`: `GET /runs/stages?stage=parse` (their runs and `error_class`) and
   `docker compose logs --tail 200 parse-driver`.

## Is it still locked down?

`cd apps/api && uv run --no-sync pytest tests/test_parse_sandbox.py -q` checks the running containers from the
outside (skipped when the parser is not running): the parser runs read-only, non-root children, only SETUID, SETGID
and KILL for the supervisor, no network but the internal one, no route to the host, no outside DNS, no IPv6, the
committed environment allowlist, and the driver as its only peer, listening on no port. It also fails when the
parse-driver image is older than the `intake_api` source (`test_the_driver_runs_the_current_source`).

The parser's own tests run inside its image, as CI does (`.github/workflows/ci.yml`, job `parser`):
`docker build -f apps/parser/Dockerfile --target test -t intake-parser:test .`, then the `docker run` line of that
job (network off, the Compose restrictions).

## Why did a parse fail?

Each failure the driver can tell apart has its own class (`intake_api.parse`, follow-up 144). The class is the stage
run's `error_class` (`GET /runs/stages?stage=parse`), and the driver logs one line per failed attempt:

```sh
docker compose logs --no-color parse-driver | grep '"parse failed:'
```

with `error_class`, `parse_detail` (bounded, content-free: fixed text, numbers and schema field names), `parser_status`
(the parser's HTTP status, or null) and `parse_elapsed_ms`, plus the usual `document_id`, `stage` and `run_id`. The
parser's own reply text is never logged or stored: it is untrusted and could quote the document. Runs before this change
recorded only `PermanentError` or `RuntimeError`; the job's `job_error` line from Procrastinate carries the message.

| `error_class` | Meaning | Retried | Do |
|---|---|---|---|
| `UploadUnreadable`, `UploadHashMismatch` | the stored upload is missing, corrupt or not this document's | no | `docs/runbooks/dead-letters.md` |
| `ParseInputTooLarge` | 413: empty, or over `INTAKE_PARSER_MAX_BYTES` | no | leave dead |
| `ParseUnsupportedType` | 415, or 422 from a child with no reader for the type | no | leave dead |
| `ParseUnreadableDocument` | 422: Docling could not convert it, or it has no pages (`parse_detail` says which) | no | leave dead; keep the file for a bug report, unopened on the host |
| `ParseRefused` | 422 with a reason the driver doesn't know | no | compare the parser's and driver's versions (the child's reasons are listed in `parse.py`) |
| `ParseOutputInvalid` | the reply failed the schema; `parse_detail` names the error types and fields (`?` is an unknown key) | no | a parser bug or a bound too tight: compare with `parse.py`'s bounds |
| `ParsePageImageTooLarge` | the reply was refused only because page images exceed `MAX_IMAGE_B64_CHARS` | no | see below |
| `ParsePageImageInvalid`, `ParseOutputTooLarge`, `ParseOutputMalformed`, `ParserRedirected` | the reply broke the driver's bounds or framing; a redirect is also logged as an error | no | a redirect means the parser is not the code we built: treat as an incident |
| `ParseTimedOut` | 504: the supervisor killed the child at `INTAKE_PARSER_TIMEOUT_S` | yes | the table below |
| `ParseChildKilled` | 500, the child died of SIGKILL during the parse: the supervisor never sends it then, so usually the kernel's OOM killer at the parser's `mem_limit` | yes | `docker events --since 2h --filter container=intake-parser-1 --filter event=oom` confirms an OOM kill |
| `ParseChildFailed` | 500, another exit code or signal (`parse_detail`) | yes | `docker compose logs parser` (stderr is withheld; only its size is logged) |
| `ParseChildOutputTooLarge`, `ParserRecycling`, `ParserHttpError`, `ParserConnectionLost` | 502 output over the supervisor's cap; 502 cleanup failed; any other status; the connection broke (container restart) | yes | check the restart count (above) |
| `ParseDriverTimedOut` | the driver's own bound on one parse (`INTAKE_PARSER_TIMEOUT_S` of the driver, `ParserClient.timeout_s`) | yes | the parser is slower than the driver allows |
| `ParserNotReadyError` | the parser stayed busy or down: a deferral, not an attempt | deferred | the parser's health, above |

Seen so far (`eval-20261226-081234-447-91ec`, read back from the container logs on 2026-12-26): its three dead
documents were not a time or memory limit. The only three dead parse jobs of that run (jobs 402, 405 and 408, 08:05 to
08:08 UTC; matched to the run by time and count, not by document ID) ended in `PermanentError: parser response failed
validation: 1 errors (string_too_long)`, and the parser's log shows it had answered each (`parsed in 82621 ms`, 69536
and 52474 ms, with 23146402, 20065362 and 18641612 bytes out; the 27 other replies of that window, 575909 to 16521643
bytes, passed). The old message did not name the field; replies that size point at a page image over
`MAX_IMAGE_B64_CHARS` (16777216 characters), which now shows as `ParsePageImageTooLarge`. A re-run would confirm it.
Follow-up 144 has the options.

## Fix

| Seen | Do |
|---|---|
| `parse-driver` image stale (the test above fails) | `MSYS_NO_PATHCONV=1 docker compose up -d --build parse-driver` (Git Bash on Windows needs the variable) |
| driver logs `password authentication failed` or `no password supplied` | `docs/runbooks/local-db-auth.md`; the image must be rebuilt after the password change (run `parse-soak-20261224-090005` failed this way) |
| `parser` unhealthy or restarting in a loop | `docker compose logs parser`; `docker compose up -d --force-recreate parser`. Never relax its `compose.yaml` restrictions to make it start |
| a document makes the parser time out every time | it goes `dead` at `received` after its attempts; leave it dead (`docs/runbooks/dead-letters.md`) and keep the file for a bug report, without opening it on the host |

Never mount the Docker socket into either service, and never give the parser a second network (CLAUDE.md §8).

## Measured so far

Parse latency on this machine: runs `parse-soak-20261224-054907` and `parse-soak-20261224-103349` in the results
registry (`docs/PROJECT.md` §12); quote the numbers from there.
