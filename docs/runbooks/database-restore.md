# Runbook: back up and restore the database (pg_dump)

There is no scheduled backup yet: this is the manual procedure for the local Compose `db` (Postgres 17). A backup
holds everything in the database, webhook signing secrets in plaintext included (ADR 0018, until D34), so it is
handled like a secret: never committed, never uploaded, deleted when done. Run the commands from the repo root.
In Git Bash on Windows, `export MSYS_NO_PATHCONV=1` first: otherwise `/tmp/...` is rewritten to a Windows path
before it reaches the container, and `pg_dump` fails with `could not open output file "C:/Users/..."`.

What a dump does not hold:
- **Roles and their passwords** (cluster-wide, not in a database dump). `uv run intake-db setup` (from `apps/api`)
  creates `migrator` and the service roles and sets their passwords from `infra/local/credentials/` (`dbadmin.py`).
- **Objects** (uploads, artefacts) live in SeaweedFS (ADR 0013), not in Postgres; a restored database points at
  object keys that must still exist. Backing up the object store is not covered here.

## Back up

```sh
docker compose exec -T db pg_dump -U intake -d intake -Fc -f /tmp/intake.dump
docker compose cp db:/tmp/intake.dump ./intake-backup.dump   # only if it must leave the container
```

`pg_dump` runs inside the container as the superuser over the trusted unix socket (`infra/postgres/pg_hba.conf`),
so no password is typed. `-Fc` (custom format) keeps ownership, grants, row-level security policies and the
Procrastinate tables and functions. It reads a consistent snapshot while the services keep running. Keep the file
outside the repo; `*.dump` is not in `.gitignore`.

## Restore into a new database (safe: the live one is untouched)

```sh
docker compose exec -T db createdb -U intake -O migrator intake_restore
docker compose exec -T db pg_restore -U intake -d intake_restore --exit-on-error /tmp/intake.dump
```

The roles must exist first (`intake-db setup`), or ownership and grants fail. A `pg_restore` without `--create`
does not restore the database's own ACL, so the new database starts with Postgres's default one, in which PUBLIC
may create temporary tables; migration 0002 revoked that. Put it back (prints `REVOKE`):

```sh
docker compose exec -T db psql -U intake -d intake_restore -c "REVOKE TEMPORARY ON DATABASE intake_restore FROM PUBLIC"
```

Then check:

```sh
docker compose exec -T db psql -U intake -d intake_restore -Atc \
  "SELECT count(*) FILTER (WHERE relrowsecurity AND relforcerowsecurity), count(*) FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace"
docker compose exec -T db psql -U intake -d intake_restore -Atc "SELECT version_num FROM alembic_version"
```

Compare both with the source database, and the row counts of `documents`, `stage_runs` and `procrastinate_jobs`.

Checked on 2026-12-25 with a test database built from the migrations (revision `0016` of the working tree), not
with the dev database: dump, `createdb`, `pg_restore --exit-on-error` (exit 0), then the source and the copy
matched on tables with RLS enabled and forced, the Alembic revision, `pg_policies`, the service roles' table
grants, table owners (`migrator` for every table) and the Procrastinate functions. The check's output was not
kept, so no counts are quoted here; both databases and the dump were removed afterwards. That check did not
compare the database's own ACL: a trial of the runbook drill on 2026-12-28 (dirty tree, record not kept) found
`TEMPORARY` granted to PUBLIC again on the copy right after `pg_restore`, hence the `REVOKE` step above. The drill
(`scripts/runbook_drill.py`, step `database-restore`; `runbook-drill.md`) runs this section and Clean up as written
and compares the database ACL too; recorded run `runbook-drill-20261228-155604-543-f183`.

## Replace the live database (destructive; maintainer only)

Not run while writing this runbook. Only with the maintainer's go-ahead (CLAUDE.md §3: deleting data):

1. Stop the API, every host worker and `docker compose stop parse-driver`, so nothing writes or holds a connection.
2. Take a fresh dump of the current database first, as above, under another file name.
3. `docker compose exec -T db dropdb -U intake --force intake`, then
   `docker compose exec -T db createdb -U intake -O migrator intake`, the `pg_restore` line with `-d intake` and
   the `REVOKE TEMPORARY` line with `intake` in both places.
4. `cd apps/api && uv run intake-db setup`: role passwords, and Alembic brings the schema up to `head` if the dump
   is older (it never edits a shipped migration). Then start the services again.
5. Jobs that were `doing` at dump time are still `doing`: the maintenance worker's stalled check retries them
   after 120 s (`queue.STALLED_AFTER_S`). Documents whose objects are missing go `dead` at their stage.

## Clean up

`docker compose exec -T db rm /tmp/intake.dump`, delete any copy taken out of the container, and
`docker compose exec -T db dropdb -U intake intake_restore`.

## After a Postgres major upgrade, a restore onto another server, or a collation change

The unique index on tenant names (`tenants_name_key_unique`, migration 0032) is an expression index over
`normalize(name, NFKC)` and `lower(...)`: its keys depend on the server's Unicode tables and on the database's
collation (with `C` or `POSIX`, `lower()` folds ASCII only). After a Postgres major upgrade, a restore onto a server
with another collation or ICU version, or a collation change, rebuild it; a clash it then reports means two tenants'
names now share a key (list them as migration 0032's refusal message says):

```sh
docker compose exec -T db psql -U intake -d intake -c "REINDEX INDEX tenants_name_key_unique"
```

Not run while writing this section (no upgrade has happened); the index needs a `UTF8` server encoding, which the
Compose `db` has.
