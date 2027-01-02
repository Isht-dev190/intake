# 0017 Tenant isolation: Postgres row-level security from the first migration

Status: accepted (2026-12-21). Amended the same day after review:
- one database role per service;
- a fail-closed policy expression that tolerates an unset tenant;
- the tenant set through a bound parameter;
- a tenant-by-tenant path for cross-tenant maintenance;
- `importer` and `maintenance` roles, and enqueue-only rights for the API;
- tenant IDs inside API keys;
- a generated `is_public_sample` column;
- later rounds: the tenant set on every transaction, the key lookup in its own transaction, enqueue rights for
  `importer`, and an INSERT policy so that only `importer` creates documents in `public-samples`.

## Context
- **CLAUDE.md §6:** every tenant-owned row carries a `tenant_id` from the first migration. This ADR decides whether
  Postgres enforces it (D20).
- **RLS facts** (`docs/research/2026-12-19-intake-architecture-options.md` §5; PostgreSQL docs):
  - superusers and `BYPASSRLS` roles always bypass RLS;
  - table owners bypass it unless the table has `FORCE ROW LEVEL SECURITY`;
  - with RLS enabled and no policy, access is denied.
- **In practice** (vendor articles, medium confidence):
  - connect as a non-owner role;
  - set the tenant inside an explicit transaction;
  - a transaction-local setting does nothing in autocommit mode;
  - a plain `SET` can leak to the next request on a pooled connection.
- **`current_setting('app.tenant_id')`** (general knowledge, high confidence; to be confirmed by a psql test in 1.1):
  - it raises an error when the setting was never set on the connection;
  - after a transaction that set it locally, it can return an empty string instead.
- **Cross-tenant rows and tasks:**
  - Procrastinate's tables (ADR 0011) hold jobs for every tenant, and every worker must read and update them.
  - Maintenance tasks, such as the ADR 0011 sweeper and the dataset importer, need documents from every tenant.

## Options
1. **Do nothing / simplest:** `tenant_id` columns, with every query adding `WHERE tenant_id = ...` by hand. One
   forgotten filter leaks data, and nothing catches it.
2. **RLS from the first migration.**
3. RLS added later, in S5. Retrofitting means a migration on every table and retesting every query.
4. A schema per tenant.
5. A database per tenant.

## Decision
Option 2.

**Policies**
- Every tenant-owned table has RLS enabled and forced, with a policy on
  `tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid`.
  - The `true` argument returns NULL instead of an error when the setting is missing.
  - `NULLIF` turns an empty value into NULL.
  - With no tenant set, every comparison is NULL, so no row matches and no error is raised.
- A catalog test fails if any table with a `tenant_id` column lacks `relrowsecurity` or `relforcerowsecurity`.

**Roles: one per service**
- **`migrator`:** owns every table and runs Alembic (ADR 0009). No running service ever uses it.
- **`api`, `parse_driver`, `extract`, `validate`, `deliver`, `importer`, `maintenance`:**
  - one login per service or task, each in its own env file (ADR 0006);
  - none owns a table, and none has `BYPASSRLS`;
  - each is granted only the tables and columns its work uses. The list is written in 1.1 and extended with each
    stage;
  - `importer` loads public datasets into the `public-samples` tenant; `maintenance` runs the sweeper and the other
    periodic tasks (ADR 0011);
  - `importer` and `maintenance` can also enqueue jobs: the importer creates the first parse job for each document it
    imports.
- **Logins for people** (Better Auth, S5) are decided at the S5 gate, under the same rule: no bypass role. The options
  are a `web` role with a user-scoped policy on `app.user_id`, or authentication through the API.
- **The exceptions:**
  - Every worker role and `maintenance` can read and update Procrastinate's tables, which hold every tenant's jobs
    and have no tenant policies. `maintenance` can also delete finished jobs (ADR 0011).
  - `api` and `importer` can only enqueue (`api`: the first parse job, manual retry, reprocess; `importer`: the first
    parse job of each imported document), with no read access to those tables. The exact grants are checked in 1.3.
  - `maintenance` can read the `tenants` table, which has no tenant policy.
  - Job arguments hold IDs and the document's generation only, never document content. The UI reads job history from our own tenant-scoped
    `stage_runs` table (one row per stage attempt), never from Procrastinate's.
- **Grants test:** CI compares the actual grants with a committed list. It also checks that no app role owns a table or
  has `BYPASSRLS`.
- **Timeouts:** `statement_timeout` and `idle_in_transaction_session_timeout` are set per role (ADR 0015).

**Setting the tenant**
- A SQLAlchemy hook on the start of every transaction (`after_begin`), not just every session, makes this the first
  statement: `SELECT set_config('app.tenant_id', :tenant_id, true)`. A job's second, write transaction therefore sets
  it again (ADR 0009). Details:
  - the value is bound as a parameter, after being parsed as a UUID;
  - the `true` makes the setting transaction-local;
  - `SET LOCAL` is avoided because it can't take bind parameters, which invites string formatting and SQL injection.
- **Workers:**
  - take the tenant ID from the job's arguments, set it the same way, then load the document;
  - if the document isn't found under that tenant, the job fails permanently and changes no rows.

**Finding the tenant for an API key (S5.4)**
- Keys have the form `intk_<tenant-id>_<secret>`. The API reads the tenant ID from the key, sets it, and only then
  looks up the hash of the secret under normal RLS.
- There is no cross-tenant key lookup. The tenant ID in a key is not secret; only the secret part is.
- The lookup runs alone in its own transaction, before any other query under that tenant. An unknown tenant and a
  wrong secret get the same response, so the caller learns nothing about which tenants exist.
- No API key is ever issued for the `public-samples` tenant (a check constraint enforces it).

**Cross-tenant maintenance: tenant by tenant**
- The `tenants` table has no tenant policy. Only `maintenance` can read it.
- The sweeper (ADR 0011) and similar tasks:
  - read the tenant list;
  - set each tenant in turn;
  - run the normal tenant-scoped query for it.
- No role bypasses RLS. The only cross-tenant reads are the tenant list and Procrastinate's job table, both named
  exceptions above.
- **Public dataset documents** (CORD) belong to a dedicated `public-samples` tenant, created by a migration. The
  `importer` role runs as that tenant.
- `is_public_sample` (ADR 0004) is a generated column, true exactly when the tenant is `public-samples`. Nobody can
  write it, the API included, so there is one source of truth, and ADR 0004's "never through the API" is enforced by
  the schema.
- Only `importer` can create documents in `public-samples`. A restrictive INSERT policy on `documents` for every other
  role requires `tenant_id <> '<public-samples id>'`, so the rule holds for every intake path, including the future
  login, email and Drive paths.

**Negative tests (1.1, extended in 5.3)**
- With no tenant set, queries return zero rows and raise no error. Tested on a fresh connection and on a reused pooled
  connection.
- Tenant A cannot read or write tenant B's rows.
- The tenant setting does not survive into the next transaction on a pooled connection.
- A job whose tenant and document don't match fails and changes nothing.
- Every RLS and grants test connects as the service role it tests, and asserts that the role is neither a superuser
  nor `BYPASSRLS` (ADR 0009).
- A job's second (write) transaction still sees its rows.
- A key whose tenant part doesn't match its secret authenticates nothing.
- As `api`, with the tenant set to `public-samples`, a document insert fails.
- The grants test and the catalog test above.

## Consequences
- **Easier:**
  - The database enforces isolation even when a query is buggy.
  - It fails closed: with no tenant set, queries return nothing instead of everything.
  - Tenant isolation is shown, not claimed.
- **Harder:**
  - Every test and script must set a tenant.
  - Debugging "missing" rows means checking the tenant setting first.
  - Each service needs its own login, and the grants list changes with every new table.
- **Known exception:** Procrastinate's job tables are not tenant-isolated. A compromised worker could read, forge or
  cancel other tenants' job rows, and so trigger, delay or cancel any tenant's stage work. The rows hold IDs, the
  document's generation and stage names, not document content. Recorded for the S5 threat model.
- **Regret risk in 12 months:** a connection pooler in transaction mode, or a code path outside the transaction hook,
  silently skips the tenant setting. Mitigation: fail-closed policies, plus the pooled-connection test.

## Cost
- $0 in licences at every scale.
- Policy checks add per-query overhead, not measured; it is benchmarked in 5.3.
- 100x needs a deployed backend, which is not costed here.

## Revisit when
- Measured RLS overhead exceeds 10% on the hottest query (a planning threshold).
- A connection pooler is introduced.
- A tenant needs physical separation (option 4 or 5).

## Outcome of 1.3 (2026-12-24): enqueue-only rights
- Follow-up 6 confirmed that plain grants can't give enqueue-only rights: Procrastinate's defer inserts with
  `RETURNING id` (needs SELECT) and its triggers write `procrastinate_events`.
- Instead, `api` and `importer` hold no rights at all on Procrastinate's tables and functions. They can only execute
  `intake_enqueue_stage`, a `SECURITY DEFINER` function owned by `migrator`. It enqueues only for a document that
  exists at that generation under the tenant the caller set, and writes that tenant into the job's arguments
  itself. The tenant is a setting any caller can choose, so this is a consistency check, not a boundary against a
  compromised role. The same holds for RLS as a whole: `app.tenant_id` is set by the service itself, so RLS stops a
  buggy query from crossing tenants, not an attacker who can run SQL as a service role (that needs per-tenant
  credentials, out of scope for the MVP).
- Definer-rights hygiene (review 1.3, H1, reproduced before the fix: as `api`, a temporary table named
  `documents` made the function enqueue a job for a document that does not exist): the function's search path ends
  in `pg_temp`, every name in it is schema-qualified, and PUBLIC loses `TEMPORARY` on the database and, by default,
  `EXECUTE` on new functions. `test_catalog.py` and `test_queue.py` check all of it.
- This narrows the known exception: only the worker roles and `maintenance` can read or change job rows. Tested in
  `test_catalog.py` (grants and function rights) and `test_queue.py` (refusals as `api` and `importer`).

## Amendment 2026-12-24: `api` never acts for `public-samples` (migration 0009)

The review of 5.3 showed that `api` could set the `public-samples` tenant (the known limit above) and then
read, change or enqueue work on dataset documents, where enqueueing extract is a model call per document.
The API never does that; migration 0009 makes the database refuse it too:

- a restrictive policy `api_not_public_samples` for `api` on every tenant table, for all commands
  (`tenant_id <> '<public-samples id>'`), ANDed with the tenant policy;
- a check in `intake_enqueue_stage`, which runs as its owner so a policy for `api` doesn't reach inside it: it
  refuses when the login role is, or is a member of, `api` and the tenant is `public-samples`.

Other roles are unchanged: `importer` still creates and reads public samples, the stage roles still process them.
A tenant table added later needs the same policy in its own migration; `tests/test_rls_matrix.py` fails without it.
The general limit (any role can set any ordinary tenant) stays open as follow-up 65.

## Amendment 2026-12-27: global tables that hold no tenant data (accepted 2026-12-27 by the maintainer)

The exceptions above named only Procrastinate's tables and `tenants`. Four later tables have no `tenant_id` and no
RLS, because each holds one fact for the whole project, the same for every tenant, and no document, receipt, address,
filename or text from a document. `tests/test_rls_matrix.py` (`NON_TENANT_TABLES`) lists them with this amendment as
the reason, and fails on any other table without forced RLS.

| Table | Migration | What a row is | Grants (no other service role has any) |
|---|---|---|---|
| `provider_pauses` | 0014, 0022 | one model provider's health: failures in a row, the pause's end, an error class | `extract`: SELECT, INSERT, UPDATE on every column but the key; `api`: SELECT on `provider`, `paused_until`, `reason`, `probe_until` |
| `provider_slots` | 0022 | one lease of the per-provider bulkhead (provider, slot number, lease token and end) | `extract`: SELECT, INSERT, UPDATE on the lease columns only |
| `model_spend_reservations` | 0022 | a hold on the global per-day model-spend cap (an estimate and its expiry) | none directly; `extract` reaches it only through the `SECURITY DEFINER` functions `intake_reserve_model_spend` and `intake_settle_model_spend` |
| `eval_results` | 0024, 0025 | a published eval summary of a public-dataset run (run ID, hashes, versions, counts, rates), and whether it was withdrawn | `importer`: SELECT, INSERT, and UPDATE of `withdrawn_at` and `withdrawn_reason` only (0025, see below); `api`: SELECT (every tenant's caller reads the same rows); no role may DELETE, and no role may change a published value |

Options considered: a `tenant_id` on each with a policy that every tenant may read (it would hold no real tenant, and
the policy would be a bypass under another name); putting them in the `public-samples` tenant (the API may never read
that tenant, migration 0009; follow-up 123 is the open read-path decision); naming them as global here (chosen). A new
table belongs here only if it holds no tenant data; anything with a row per tenant or per document gets RLS from its
first migration.

**Consequence:** a tenant's API caller learns provider health (also on the unauthenticated `/healthz/ready`, follow-up
180) and the published eval results, both of which are project facts. Revisit when a global table would need a tenant's
data. (The other trigger, a withdrawal for `eval_results`, came with migration 0025; revisited below.)

## Amendment 2026-12-27: `eval_results` withdrawal (migration 0025, follow-up 204; proposed, awaiting the maintainer)

The amendment above said no role may UPDATE `eval_results`, and named a withdrawal as its revisit trigger. Migration
0025 adds one, so this changes a grant this ADR records:

- `eval_results` gains `withdrawn_at` and `withdrawn_reason` (both set or both NULL, the reason bounded plain text).
- `importer`, the role the publish CLI runs as, gets `UPDATE (withdrawn_at, withdrawn_reason)`: a column grant, so the
  published values (run ID, hashes, versions, counts, rates, `published_at`) still can't change. No other role gets
  any UPDATE, and no role gets DELETE.
- A trigger refuses any update of a row already withdrawn, so a withdrawal and its reason are final; a downgrade of
  0025 is refused while any row is withdrawn.
- `GET /runs/evals` hides withdrawn rows unless asked for them. The table stays global: a withdrawal is a project
  fact like the result itself, and holds no tenant data.

Options considered: no withdrawal (a wrong result stays on the page until `migrator` deletes it by hand, which loses
the record that it was ever published); DELETE for `importer` (the same loss, by a service role); a separate
append-only `eval_withdrawals` table that `importer` inserts into (no UPDATE at all, at the cost of a join on every
read); column UPDATE with a final-state trigger (chosen by the track that built it). The maintainer may still prefer
the separate table, which keeps the earlier invariant that no role updates `eval_results`.

**Consequence:** "no role may UPDATE `eval_results`" no longer holds; the invariant is now "no role may change a
published value, and a withdrawal is final". `tests/test_catalog.py` checks the column grant, `tests/test_eval_results.py`
the trigger. Migration 0024's docstring still says the table is append-only: a shipped migration is never edited, so
0025's docstring and this amendment supersede it.

## Amendment 2026-12-27: the `exporter` role, the caller's tenant name, sweep records (migration 0026)

Three changes to the roles and grants above, from the maintainer's decisions of 2026-12-27.

**A read-only `exporter` role** (decision A13, follow-up 123), the read path for the showcase export of
`public-samples` (ADR 0023). It logs in, is not a superuser, does not bypass RLS, owns nothing and may not create
temporary tables. It holds SELECT only, and only on what the export's read routes select: column grants on `documents`
(no `object_key`, no `idempotency_key`) and `deliveries` (no request or response bodies), whole-table SELECT on
`stage_runs`, `extraction_runs`, `validation_results`, `review_tasks` and `review_edits`, and the four
`provider_pauses` columns `api` reads (a global table, amendment above). Each of the seven tenant tables also gets a
restrictive policy `exporter_public_samples_only` (SELECT, `tenant_id` = public-samples), so naming any other tenant in
`app.tenant_id` shows it nothing; the tenant policy still applies as well. It may execute no function (no enqueue, no
definer). Its password is generated by `intake-dev credentials` into its own credentials folder and set by `intake-db
setup` like every role's; it gets no object-store keys. `tests/test_catalog.py` checks the grants and the absence of
any function right, `tests/test_rls_matrix.py` (`test_the_exporter_reads_public_samples_only_and_writes_nothing`) that it
sees public-samples rows only and that every write is refused. Options considered: an importer export mode (the
importer can write public samples, so a bug in the export could change them); letting `api` read public-samples for
one route (undoes migration 0009); a definer function per read (a second copy of every read query); a role with
SELECT and a restrictive policy (chosen).

**`intake_current_tenant_name()`** (follow-up 273): a `SECURITY DEFINER` function that returns the `tenants.name` of
the tenant set in `app.tenant_id`, and NULL for no tenant or for public-samples. Only `api` may execute it (`GET
/whoami` answers `tenant_name`); `api` still has no SELECT on `tenants`. It is as wide as RLS, no wider: a role that
can set any tenant can read that tenant's name (the known limit above).

**`swept_objects`** (decision A12, follow-up 18; ADR 0013 amendment): the orphan sweep's tombstones, a tenant table
with forced RLS, the tenant policy and `api_not_public_samples`. `maintenance` may SELECT, INSERT, DELETE and update
`swept_at`; `api`, `importer` and `parse_driver` may SELECT, because the insert guard trigger on `documents` and
`artefacts` (not a definer) reads it under the writer's own tenant. Also: `drive_connections.folder_name` (a display
name, bounded plain text), which `api` may update.
