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
