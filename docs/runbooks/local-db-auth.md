# Local Postgres: password logins

The Compose `db` service accepts TCP logins only with the role's password (SCRAM-SHA-256), from the host and from
every container alike (`infra/postgres/pg_hba.conf`). Only the unix socket inside the db container is trusted; it is
used once, to set the superuser's password on a volume first created without one. This closes review follow-up 28:
before, the database trusted every connection, so any container on the default network could log in as the `intake`
superuser.

Where the passwords live (all gitignored, written by `uv run intake-dev credentials`, never printed):
- the superuser `intake`: `infra/local/postgres.env` (`POSTGRES_PASSWORD`), which Compose passes to the db container
  and `intake-db` reads for its admin login;
- each role (`migrator`, `api`, `parse_driver`, `extract`, `validate`, `deliver`, `importer`, `maintenance`):
  `infra/local/credentials/<role>/intake_database_password`, read by the service as `INTAKE_DATABASE_PASSWORD` (the
  same secrets-file layout as its object-store keys). `uv run intake-db setup` sets each role's password from it,
  sending the server a SCRAM verifier, not the password.

These files are read only by a copy of `intake_api` that runs from a checkout (`settings.local_dir`; follow-up 790).
An installed copy (a wheel, a non-editable install) reads none of them: `intake-db`, `intake-keys`, `intake-users`
and `intake-tenants` then need `INTAKE_ADMIN_DATABASE_PASSWORD` (or `POSTGRES_PASSWORD`) and
`INTAKE_MIGRATOR_DATABASE_PASSWORD` set in the environment, or passwords in `INTAKE_ADMIN_DATABASE_URL` and
`INTAKE_MIGRATOR_DATABASE_URL`, and `intake-db setup` sets no service-role password (it prints them as missing).

Run the commands from the repo root unless they start with `cd`.

## Fresh clone (or a new, empty volume)

1. `(cd apps/api && uv run intake-dev credentials)`
2. `docker compose up -d --build` (the first start sets the superuser password from `postgres.env`)
3. `cd apps/api && uv run intake-db setup` (it prints `set passwords for roles: migrator, api, ...`)

## Existing volume, created with trust auth (one-time switch; keeps all data)

Every step can be re-run safely; role passwords that are already set are set again to the same values.

1. `(cd apps/api && uv run intake-dev credentials)`: writes `postgres.env` and any missing role password file, and
   keeps the existing ones and the object-store keys.
2. `(cd apps/api && uv run intake-db setup)` while the database still trusts connections: sets every role's password
   (check that the printed list names all eight roles), so the services keep working after the switch.
3. `docker compose up -d db`: recreates the db container with the password-only rules; the volume is kept.
4. `(cd apps/api && uv run intake-dev set-db-superuser-password)`: computes the SCRAM verifier of `postgres.env`'s
   `POSTGRES_PASSWORD` and sends only that, on stdin to psql over the container's unix socket, so the password never
   reaches the server, an argument list or the screen. It prints
   `superuser password set from POSTGRES_PASSWORD in postgres.env, as a verifier`. Safe to re-run.
5. `docker compose up -d --build` (`--build`: the parse-driver image carries `intake_api`, and an image from before the password change sends no password), then restart any API or worker you run on the host: a service reads its password file
   when it starts.
6. Check: `(cd apps/api && uv run pytest tests/test_db_auth.py -rs)` passes with no skips (a skip with "this Postgres
   trusts TCP logins" means step 3 did not apply), and
   `docker compose exec -T db psql -U intake -d intake -Atc "SELECT type, auth_method FROM pg_hba_file_rules"`
   lists `local|trust` and two `host|scram-sha-256` lines only.

## Rotating the passwords

1. `(cd apps/api && uv run intake-dev credentials --rotate-db)` (`--rotate` alone rotates only the object-store keys).
2. `docker compose up -d db` (the changed env file recreates the container).
3. `(cd apps/api && uv run intake-dev set-db-superuser-password)`: the admin login needs the new superuser password
   before the next step can run.
4. `(cd apps/api && uv run intake-db setup)`, then `docker compose up -d --force-recreate parse-driver` and restart any
   API or worker on the host.
5. Recreate the opt-in services you run, so each reads its new password file: of `deliver`, `sheets-exporter`,
   `drive-poller` and `imap-poller`, name the running ones (naming one that is not running would start it), for
   example `docker compose --profile deliver --profile sheets --profile drive --profile imap up -d --force-recreate
   --no-deps deliver sheets-exporter`. `docker compose ps` lists what runs.

## When a login fails

- `password authentication failed for user "intake"` from `intake-db`: the volume predates passwords or the env file
  was rotated; run step 4.
- The same for a service role: run `uv run intake-db setup` (from `apps/api`), then restart that service.
- `env file ... postgres.env not found` from Compose: run `uv run intake-dev credentials`.

CI runs the same Compose `db` service with fresh passwords per run, so the negative login tests run there too.
