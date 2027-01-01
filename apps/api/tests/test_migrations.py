"""Migration round trip (follow-up 77): head, base, head again on a scratch database.

Every downgrade runs, and the second upgrade must rebuild the same catalog as the first: tables
and columns, constraints, indexes, RLS flags, policies, functions, triggers, types, grants and
default privileges. Roles are cluster-wide and left in place by design (migration 0001), so they
are not part of the comparison.
"""

from collections.abc import Iterator
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg import sql
from pydantic import SecretStr

from intake_api.dbadmin import (
    ALEMBIC_INI,
    AdminSettings,
    bootstrap,
    libpq_dsn,
    local_role_passwords,
    set_role_passwords,
    with_database,
)
from intake_api.devsetup import database_password
from intake_api.settings import with_password
from tests.conftest import TEST_DATABASE

SCRATCH = f"{TEST_DATABASE}_migrations"

# Each query returns rows that describe one part of the schema, sorted, with no OIDs in them.
CATALOG: dict[str, str] = {
    "columns": """
        SELECT table_name, column_name, data_type, is_nullable, column_default
        FROM information_schema.columns WHERE table_schema = 'public'
    """,
    "constraints": """
        SELECT c.conrelid::regclass::text, c.conname, pg_get_constraintdef(c.oid)
        FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace
        WHERE n.nspname = 'public'
    """,
    "indexes": "SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'",
    "rls": """
        SELECT c.relname, c.relkind::text, c.relrowsecurity, c.relforcerowsecurity
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'S')
    """,
    "policies": """
        SELECT tablename, policyname, permissive, roles::text, cmd, qual, with_check
        FROM pg_policies WHERE schemaname = 'public'
    """,
    "functions": """
        SELECT p.oid::regprocedure::text, pg_get_functiondef(p.oid), p.prosecdef,
               coalesce(p.proconfig::text, '')
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
    """,
    "triggers": """
        SELECT t.tgrelid::regclass::text, t.tgname, pg_get_triggerdef(t.oid)
        FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND NOT t.tgisinternal
    """,
    "types": """
        SELECT t.typname, t.typtype::text,
               coalesce(string_agg(e.enumlabel, ',' ORDER BY e.enumsortorder), '')
        FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
        LEFT JOIN pg_enum e ON e.enumtypid = t.oid
        WHERE n.nspname = 'public' AND t.typtype IN ('e', 'c', 'd')
          AND (t.typrelid = 0 OR (SELECT relkind FROM pg_class WHERE oid = t.typrelid) = 'c')
        GROUP BY t.typname, t.typtype
    """,
    # Grants on tables, sequences and views, column grants included, by grantee.
    "relation_grants": """
        SELECT c.relname, a.grantee::regrole::text, a.privilege_type, a.is_grantable
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
             aclexplode(c.relacl) a
        WHERE n.nspname = 'public' AND a.grantee <> 0
    """,
    "column_grants": """
        SELECT table_name, column_name, grantee, privilege_type
        FROM information_schema.column_privileges
        WHERE table_schema = 'public' AND grantee NOT IN ('migrator', 'PUBLIC')
    """,
    "function_grants": """
        SELECT p.oid::regprocedure::text,
               CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END,
               a.privilege_type
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace,
             aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
        WHERE n.nspname = 'public'
    """,
    "schema_and_database_grants": """
        SELECT 'schema', CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END,
               a.privilege_type
        FROM pg_namespace n, aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
        WHERE n.nspname = 'public'
        UNION ALL
        SELECT 'database', CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END,
               a.privilege_type
        FROM pg_database d, aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
        WHERE d.datname = current_database()
    """,
    "default_privileges": """
        SELECT d.defaclrole::regrole::text, coalesce(d.defaclnamespace::regnamespace::text, ''),
               d.defaclobjtype::text, d.defaclacl::text
        FROM pg_default_acl d
    """,
}


def _snapshot(conn: psycopg.Connection) -> dict[str, list[tuple[object, ...]]]:
    return {
        part: sorted(tuple(row) for row in conn.execute(query).fetchall())
        for part, query in CATALOG.items()
    }


@pytest.fixture
def scratch() -> Iterator[tuple[Config, str]]:
    """An empty scratch database owned by `migrator`, built like the test database is."""
    admin_url = AdminSettings().admin_database_url
    bootstrap(admin_url, SCRATCH, recreate=True)
    set_role_passwords(admin_url, local_role_passwords())
    password = database_password("migrator")
    migrator = with_database(admin_url, user="migrator", database=SCRATCH)
    if password:
        migrator = with_password(migrator, SecretStr(password))
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", migrator.replace("%", "%%"))
    try:
        yield cfg, with_database(admin_url, database=SCRATCH)
    finally:
        with psycopg.connect(libpq_dsn(admin_url), autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(SCRATCH))
            )


def test_every_downgrade_runs_and_a_second_upgrade_rebuilds_the_same_catalog(
    scratch: tuple[Config, str],
) -> None:
    cfg, admin = scratch
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:
        empty = _snapshot(conn)

        command.upgrade(cfg, "head")
        first = _snapshot(conn)
        assert first["policies"], "the upgrade built no policies"
        assert first["functions"], "the upgrade built no functions"

        command.downgrade(cfg, "base")
        base = _snapshot(conn)
        # alembic_version stays behind (empty); nothing else from the migrations does.
        leftover = {
            part: [r for r in rows if "alembic_version" not in str(r)]
            for part, rows in base.items()
        }
        assert leftover == {
            part: [r for r in rows if "alembic_version" not in str(r)]
            for part, rows in empty.items()
        }
        assert conn.execute("SELECT count(*) FROM alembic_version").fetchone() == (0,)

        command.upgrade(cfg, "head")
        second = _snapshot(conn)

    for part in CATALOG:
        assert second[part] == first[part], f"{part} differ after the round trip"


def test_a_downgrade_past_base_is_refused(scratch: tuple[Config, str]) -> None:
    """Negative case: a revision that doesn't exist changes nothing and raises."""
    cfg, admin = scratch
    command.upgrade(cfg, "head")
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:
        before = _snapshot(conn)
        with pytest.raises(Exception, match="no-such-revision"):
            command.downgrade(cfg, "no-such-revision")
        assert _snapshot(conn) == before


# -- 0010 downgrade with data (review finding: the round trip above runs on zero rows) ---------


def _seed_superseded_task(conn: psycopg.Connection) -> tuple[object, object]:
    """One tenant's document with an Idempotency-Key and a claimed task closed as `superseded`,
    inserted as the admin (no RLS). Returns (document id, task id)."""
    tenant = uuid4()
    conn.execute(
        "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, 'm0010')",
        (tenant, f"m0010-{tenant.hex[:12]}"),
    )
    doc = conn.execute(
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key, idempotency_key) VALUES (%s, 'upload', 'r.pdf', 'application/pdf', 1,"
        " %s, %s, 'upload-1') RETURNING id",
        (tenant, "0" * 64, f"{tenant}/{'0' * 64}"),
    ).fetchone()
    assert doc is not None
    run = conn.execute(
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt)"
        " VALUES (%s, %s, 1, 'validate', 1) RETURNING id",
        (tenant, doc[0]),
    ).fetchone()
    assert run is not None
    extraction = conn.execute(
        "INSERT INTO extraction_runs (tenant_id, document_id, generation, stage_run_id,"
        " provider, model_requested, input_mode, thinking, prompt_hash, schema_version,"
        " pipeline_version, outcome) VALUES (%s, %s, 1, %s, 'scripted', 'm', 'text', false,"
        " %s, 's', 'p', 'error') RETURNING id",
        (tenant, doc[0], run[0], "0" * 64),
    ).fetchone()
    assert extraction is not None
    result = conn.execute(
        "INSERT INTO validation_results (tenant_id, document_id, generation, stage_run_id,"
        " extraction_run_id, rules_version, decision, verdict)"
        " VALUES (%s, %s, 1, %s, %s, 'r', 'needs_review', '{}') RETURNING id",
        (tenant, doc[0], run[0], extraction[0]),
    ).fetchone()
    assert result is not None
    task = conn.execute(
        "INSERT INTO review_tasks (tenant_id, document_id, generation, stage_run_id,"
        " validation_result_id, status, claimed_by, claimed_at, decided_at, reason)"
        " VALUES (%s, %s, 1, %s, %s, 'superseded', 'rev-a', now(), now(), 'reprocessed')"
        " RETURNING id",
        (tenant, doc[0], run[0], result[0]),
    ).fetchone()
    assert task is not None
    return doc[0], task[0]


def test_the_0010_downgrade_reopens_a_superseded_task(scratch: tuple[Config, str]) -> None:
    """At 0010 with a claimed superseded task and a keyed document, a downgrade to 0009 reopens
    the task (decided_at and reason cleared, the claim kept), restores 0006's CHECKs, which
    then hold on the row, and turns FORCE back on. Upgrades and downgrades through 0011 then run
    on the same linked rows."""
    cfg, admin = scratch
    command.upgrade(cfg, "0010")
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:  # a superuser: no RLS
        doc_id, task_id = _seed_superseded_task(conn)

        command.downgrade(cfg, "0009")

        task = conn.execute(
            "SELECT status, decided_by, decided_at, reason, claimed_by, claimed_at IS NOT NULL"
            " FROM review_tasks WHERE id = %s",
            (task_id,),
        ).fetchone()
        assert task == ("open", None, None, None, "rev-a", True)
        checks = conn.execute(
            "SELECT conname, convalidated FROM pg_constraint"
            " WHERE conrelid = 'review_tasks'::regclass AND contype = 'c' ORDER BY conname"
        ).fetchall()
        names = {name for name, _ in checks}
        assert {"review_tasks_status_check", "review_tasks_check2", "review_tasks_check3"} <= names
        assert not names & {"review_tasks_decided_by_set", "review_tasks_reason_set"}
        assert all(valid for _, valid in checks)
        with pytest.raises(psycopg.errors.CheckViolation):  # 0006's status list is back
            conn.execute("UPDATE review_tasks SET status = 'superseded' WHERE id = %s", (task_id,))
        forced = conn.execute(
            "SELECT relforcerowsecurity FROM pg_class WHERE relname = 'review_tasks'"
        ).fetchone()
        assert forced == (True,)
        column = conn.execute(
            "SELECT count(*) FROM information_schema.columns"
            " WHERE table_name = 'documents' AND column_name = 'idempotency_key'"
        ).fetchone()
        assert column == (0,)
        assert conn.execute(
            "SELECT count(*) FROM documents WHERE id = %s", (doc_id,)
        ).fetchone() == (1,)

        # Up and down through 0011 with linked rows: its key changes validate existing data.
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "0010")
        command.upgrade(cfg, "head")
        again = conn.execute("SELECT status FROM review_tasks WHERE id = %s", (task_id,)).fetchone()
        assert again == ("open",)
        forced = conn.execute(
            "SELECT bool_and(relforcerowsecurity) FROM pg_class WHERE relname = ANY(%s)",
            (["extraction_runs", "validation_results", "review_tasks", "stage_runs"],),
        ).fetchone()
        assert forced == (True,)


# -- 0020: a database already at 0019 upgrades in place (review of 2026-12-26, Medium) ---------


def test_a_database_at_0019_upgrades_in_place_and_keeps_its_drive_connection(
    scratch: tuple[Config, str],
) -> None:
    """Migration 0019 had been pushed when Drive's revoke was added, so the revoke is its own
    migration (CLAUDE.md §6): a database at 0019 (the dev `intake` was) upgrades with no
    downgrade, its connection rows kept, and the revoke column and its CHECKs then hold."""
    cfg, admin = scratch
    command.upgrade(cfg, "0019")
    tenant = uuid4()
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, 'm0020')",
            (tenant, f"m0020-{tenant.hex[:12]}"),
        )
        row = conn.execute(
            "INSERT INTO drive_connections (tenant_id, status, scope, connected_by,"
            " disconnected_at) VALUES (%s, 'disconnected',"
            " 'https://www.googleapis.com/auth/drive.readonly', 'dev', now()) RETURNING id",
            (tenant,),
        ).fetchone()
        assert row is not None
        command.upgrade(cfg, "head")
        assert conn.execute(
            "SELECT status, revoke_status FROM drive_connections WHERE id = %s", (row[0],)
        ).fetchone() == ("disconnected", None)
        conn.execute(
            "UPDATE drive_connections SET revoke_status = 'skipped_shared' WHERE id = %s",
            (row[0],),
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "UPDATE drive_connections SET revoke_status = 'later' WHERE id = %s", (row[0],)
            )
        with pytest.raises(psycopg.errors.CheckViolation):  # connected rows have no revoke
            conn.execute(
                "INSERT INTO drive_connections (tenant_id, scope, connected_by, revoke_status)"
                " VALUES (%s, 'https://www.googleapis.com/auth/drive.readonly', 'dev',"
                " 'pending')",
                (tenant,),
            )
        # The script's own head, never a literal: each new migration would break a literal.
        heads = ScriptDirectory.from_config(cfg).get_heads()
        assert len(heads) == 1
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (heads[0],)


# -- 0025 downgrade with data (follow-ups 200 and 204) ------------------------------------------


def _m0025_objects(conn: psycopg.Connection) -> tuple[bool, ...]:
    """Whether each object migration 0025 adds exists: two columns, both definer functions, the
    owner's read policy and `maintenance`'s INSERT on `stage_runs`."""
    row = conn.execute(
        "SELECT"
        " EXISTS (SELECT 1 FROM information_schema.columns"
        "   WHERE table_name = 'extraction_runs' AND column_name = 'context_tokens'),"
        " EXISTS (SELECT 1 FROM information_schema.columns"
        "   WHERE table_name = 'imap_messages' AND column_name = 'header_hash'),"
        " to_regprocedure('intake_imap_due_age()') IS NOT NULL,"
        " to_regprocedure('intake_sheets_pending_age()') IS NOT NULL,"
        " EXISTS (SELECT 1 FROM pg_policies"
        "   WHERE tablename = 'imap_mailboxes' AND policyname = 'owner_reads_due_age'),"
        " has_table_privilege('maintenance', 'stage_runs', 'INSERT')"
    ).fetchone()
    assert row is not None
    return tuple(row)


def test_the_0025_downgrade_keeps_withdrawals_and_drops_only_mailbox_counters(
    scratch: tuple[Config, str],
) -> None:
    """A downgrade below 0025 is refused while a published eval result is withdrawn (dropping
    the columns would show it as standing again) and changes nothing; once no row is withdrawn
    it runs, deleting the `imap:` counters the narrower CHECK refuses and keeping the others."""
    from psycopg.types.json import Jsonb

    from tests.test_eval_results import _row

    cfg, admin = scratch
    # At 0025 itself, not head: the refused downgrade must leave the database at 0025.
    command.upgrade(cfg, "0025")
    tenant = uuid4()
    published = _row(30)
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, 'm0025')",
            (tenant, f"m0025-{tenant.hex[:12]}"),
        )
        for scope in ("tenant", "imap:receipts"):
            conn.execute(
                "INSERT INTO rate_limits (tenant_id, scope, window_start, hits)"
                " VALUES (%s, %s, now(), 1)",
                (tenant, scope),
            )
        values = {
            k: Jsonb(v) if isinstance(v, dict) or k == "field_accuracy_per_repeat" else v
            for k, v in published.items()
        }
        conn.execute(
            sql.SQL("INSERT INTO eval_results ({}) VALUES ({})").format(
                sql.SQL(", ").join(map(sql.Identifier, values)),
                sql.SQL(", ").join(sql.Placeholder() * len(values)),
            ),
            list(values.values()),
        )
        conn.execute(
            "UPDATE eval_results SET withdrawn_at = now(), withdrawn_reason = 'found wrong'"
            " WHERE run_id = %s",
            (published["run_id"],),
        )
        with pytest.raises(Exception, match="withdrawn rows"):
            command.downgrade(cfg, "0024")
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0025",)
        assert conn.execute(
            "SELECT withdrawn_reason FROM eval_results WHERE run_id = %s", (published["run_id"],)
        ).fetchone() == ("found wrong",)
        # Nothing else of 0025 was dropped either: the check comes first in the downgrade, so
        # this holds without relying on env.py running every migration in one transaction.
        assert _m0025_objects(conn) == (True, True, True, True, True, True)

        conn.execute("DELETE FROM eval_results")
        command.downgrade(cfg, "0024")
        assert _m0025_objects(conn) == (False, False, False, False, False, False)
        scopes = conn.execute(
            "SELECT scope FROM rate_limits WHERE tenant_id = %s", (tenant,)
        ).fetchall()
        assert scopes == [("tenant",)]
        command.upgrade(cfg, "head")


def test_the_0030_downgrade_drops_only_read_and_callback_counters(
    scratch: tuple[Config, str],
) -> None:
    """The 0030 downgrade deletes the `read:` and `cb:` counters of every tenant (it lifts FORCE
    RLS for the DELETE, as the migrator would otherwise see no tenant's rows), keeps the others,
    puts FORCE RLS back and restores 0025's CHECK, which then refuses a read counter again."""
    cfg, admin = scratch
    command.upgrade(cfg, "0030")
    tenants = (uuid4(), uuid4())
    kept = ("tenant", "dev", "imap:receipts")
    dropped = ("read:dev", "read:tenant", f"cb:drive:{'ab' * 16}")
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:
        for tenant in tenants:
            conn.execute(
                # Names are unique once 0032 is in (the upgrade to head below).
                "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, %s)",
                (tenant, f"m0030-{tenant.hex[:12]}", f"m0030 {tenant.hex[:12]}"),
            )
            for scope in kept + dropped:
                conn.execute(
                    "INSERT INTO rate_limits (tenant_id, scope, window_start, hits)"
                    " VALUES (%s, %s, now(), 1)",
                    (tenant, scope),
                )
        command.downgrade(cfg, "0029")
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0029",)
        for tenant in tenants:
            scopes = conn.execute(
                "SELECT scope FROM rate_limits WHERE tenant_id = %s ORDER BY scope", (tenant,)
            ).fetchall()
            assert scopes == [(s,) for s in sorted(kept)]
        assert conn.execute(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class"
            " WHERE oid = 'public.rate_limits'::regclass"
        ).fetchone() == (True, True)
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO rate_limits (tenant_id, scope, window_start, hits)"
                " VALUES (%s, 'read:tenant', now(), 1)",
                (tenants[0],),
            )
        command.upgrade(cfg, "head")


def test_the_0033_downgrade_is_refused_while_a_sheets_revoke_is_pending(
    scratch: tuple[Config, str],
) -> None:
    """Review L7: dropping `sheets_revokes` while a revoke is pending would lose a token whose
    grant Google still honours, so the downgrade is refused (as 0025's is for withdrawals) and
    changes nothing; once every revoke has ended it runs."""
    cfg, admin = scratch
    command.upgrade(cfg, "0033")
    tenant = uuid4()
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, %s)",
            (tenant, f"m0033-{tenant.hex[:12]}", f"m0033 {tenant.hex[:12]}"),
        )
        conn.execute(
            "INSERT INTO sheets_revokes (tenant_id, refresh_token)"
            " VALUES (%s, 'synthetic-refresh-token')",
            (tenant,),
        )
        with pytest.raises(Exception, match="pending revokes"):
            command.downgrade(cfg, "0032")
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0033",)
        assert conn.execute("SELECT status FROM sheets_revokes").fetchall() == [("pending",)]
        assert conn.execute(
            "SELECT count(*) FROM pg_proc WHERE proname = 'intake_sheets_claim_revoke'"
        ).fetchone() == (1,)

        conn.execute(
            "UPDATE sheets_revokes SET status = 'revoked', refresh_token = NULL,"
            " finished_at = now()"
        )
        command.downgrade(cfg, "0032")
        assert conn.execute("SELECT to_regclass('public.sheets_revokes')").fetchone() == (None,)
        command.upgrade(cfg, "head")


def test_0034_backfills_pending_drive_deadlines_and_round_trips_in_place(
    scratch: tuple[Config, str],
) -> None:
    """Review M2 and follow-up 168: a database at 0033 with a pending Drive revoke, an ended
    one, and finished and pending Sheets revokes upgrades in place. The pending revoke's
    deadline is backfilled as its disconnect plus 86 400 s (the setting's default), the ended
    one gets none; the new definers and the owner's policies exist. The downgrade restores
    0033's `intake_expire_drive_revokes(integer)` and drops the column, with no row deleted
    either way; the migration itself prunes nothing."""
    cfg, admin = scratch
    command.upgrade(cfg, "0033")
    tenant = uuid4()
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, %s)",
            (tenant, f"m0034-{tenant.hex[:12]}", f"m0034 {tenant.hex[:12]}"),
        )
        ids = []
        for hours, status in ((3, "pending"), (30, "revoked")):
            row = conn.execute(
                "INSERT INTO drive_connections (tenant_id, status, scope, connected_by,"
                " disconnected_at, revoke_status)"
                " VALUES (%s, 'disconnected', 'https://www.googleapis.com/auth/drive.readonly',"
                " 'dev', now() - make_interval(hours => %s), %s) RETURNING id",
                (tenant, hours, status),
            ).fetchone()
            assert row is not None
            ids.append(row[0])
        pending, ended = ids
        conn.execute(
            "INSERT INTO sheets_revokes (tenant_id, status, created_at, finished_at)"
            " VALUES (%s, 'revoked', now() - interval '90 days', now() - interval '89 days'),"
            " (%s, 'failed', now() - interval '60 days', now() - interval '59 days')",
            (tenant, tenant),
        )
        conn.execute(
            "INSERT INTO sheets_revokes (tenant_id, refresh_token)"
            " VALUES (%s, 'synthetic-refresh-token')",
            (tenant,),
        )

        def state() -> tuple[object, ...]:
            row = conn.execute(
                "SELECT (SELECT count(*) FROM sheets_revokes),"
                " (SELECT count(*) FROM drive_connections),"
                " to_regprocedure('intake_prune_sheets_revokes(integer, integer)') IS NOT NULL,"
                " to_regprocedure('intake_expire_drive_revokes()') IS NOT NULL,"
                " to_regprocedure('intake_expire_drive_revokes(integer)') IS NOT NULL,"
                " (SELECT count(*) FROM pg_policies WHERE tablename = 'sheets_revokes'"
                "   AND policyname IN ('owner_reads_finished', 'owner_prunes_finished')),"
                " (SELECT count(*) FROM information_schema.columns"
                "   WHERE table_name = 'drive_connections' AND column_name = 'revoke_deadline_at')"
            ).fetchone()
            assert row is not None
            return tuple(row)

        def deadlines() -> dict[object, object]:
            rows = conn.execute(
                "SELECT id, extract(epoch FROM revoke_deadline_at - disconnected_at)"
                " FROM drive_connections WHERE id = ANY(%s)",
                ([pending, ended],),
            ).fetchall()
            return {r[0]: None if r[1] is None else float(r[1]) for r in rows}

        at_0033 = (3, 2, False, False, True, 0, 0)
        at_0034 = (3, 2, True, True, False, 2, 1)
        assert state() == at_0033
        command.upgrade(cfg, "0034")
        assert state() == at_0034
        assert deadlines() == {pending: 86_400.0, ended: None}
        command.downgrade(cfg, "0033")
        assert state() == at_0033
        # 0033's function is back as 0033 made it: it takes a deadline and refuses a short one.
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            conn.execute("SELECT * FROM intake_expire_drive_revokes(599)")
        command.upgrade(cfg, "head")
        assert state() == at_0034
        assert deadlines() == {pending: 86_400.0, ended: None}


# -- 0036 and 0037 downgrades with data (review of 6.6, M1 and L1) ----------------------------


def test_the_0036_downgrade_removes_every_tenants_drive_push(scratch: tuple[Config, str]) -> None:
    cfg, admin = scratch
    command.upgrade(cfg, "0036")
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:  # a superuser: no RLS
        doc_id, _ = _seed_superseded_task(conn)
        tenant = conn.execute("SELECT tenant_id FROM documents WHERE id = %s", (doc_id,)).fetchone()
        assert tenant is not None
        for kind in ("drive", "webhook"):
            conn.execute(
                "INSERT INTO exports (tenant_id, document_id, generation, destination_kind,"
                " destination_id, idempotency_key, requested_by)"
                " VALUES (%s, %s, 1, %s, gen_random_uuid(), %s, 'key:test')",
                (tenant[0], doc_id, kind, f"k-{kind}"),
            )
        command.downgrade(cfg, "0035")
        kinds = conn.execute("SELECT destination_kind FROM exports").fetchall()
        assert kinds == [("webhook",)]
        forced = conn.execute(
            "SELECT relforcerowsecurity FROM pg_class WHERE oid = 'exports'::regclass"
        ).fetchone()
        assert forced == (True,)


def test_the_0037_downgrade_refuses_while_an_mcp_key_exists(scratch: tuple[Config, str]) -> None:
    """Negative: an `mcp` key is never widened to `documents` by a downgrade."""
    cfg, admin = scratch
    command.upgrade(cfg, "0037")
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:
        doc_id, _ = _seed_superseded_task(conn)
        tenant = conn.execute("SELECT tenant_id FROM documents WHERE id = %s", (doc_id,)).fetchone()
        assert tenant is not None
        conn.execute(
            "INSERT INTO api_keys (tenant_id, prefix, key_hash, scopes, name)"
            " VALUES (%s, 'abcdefgh', %s, ARRAY['mcp'], 'mcp')",
            (tenant[0], b"\x00" * 32),
        )
        with pytest.raises(Exception, match="carry the mcp scope"):
            command.downgrade(cfg, "0036")
        assert conn.execute("SELECT scopes FROM api_keys").fetchall() == [(["mcp"],)]
        conn.execute("DELETE FROM api_keys")
        command.downgrade(cfg, "0036")


# -- 0040 (follow-up 961) ----------------------------------------------------------------------


def test_the_0040_downgrade_brings_back_the_0038_function(scratch: tuple[Config, str]) -> None:
    """A round trip with a reported export in place: the function, the column and the age
    definer go and come back, `maintenance` alone still calls both, and the 0038 body works
    without the column."""
    cfg, admin = scratch
    command.upgrade(cfg, "0039")
    source = "SELECT prosrc FROM pg_proc WHERE proname = 'intake_end_stalled_export'"
    state = (
        "SELECT to_regprocedure('intake_drive_files_pending_age()') IS NOT NULL,"
        " EXISTS (SELECT 1 FROM information_schema.columns"
        "   WHERE table_name = 'exports' AND column_name = 'reported_dead_at'),"
        " has_function_privilege('maintenance', 'intake_end_stalled_export(uuid)', 'EXECUTE'),"
        " has_function_privilege('deliver', 'intake_end_stalled_export(uuid)', 'EXECUTE')"
    )
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:  # a superuser: no RLS
        body_0038 = conn.execute(source).fetchone()
        assert conn.execute(state).fetchone() == (False, False, True, False)
        command.upgrade(cfg, "0040")
        assert conn.execute(state).fetchone() == (True, True, True, False)
        doc_id, _ = _seed_superseded_task(conn)
        row = conn.execute(
            "INSERT INTO exports (tenant_id, document_id, generation, destination_kind,"
            " destination_id, idempotency_key, requested_by, reported_dead_at)"
            " SELECT tenant_id, id, 1, 'webhook', gen_random_uuid(), 'k-0040', 'key:test', now()"
            " FROM documents WHERE id = %s RETURNING id, tenant_id",
            (doc_id,),
        ).fetchone()
        assert row is not None
        command.downgrade(cfg, "0039")
        assert conn.execute(state).fetchone() == (False, False, True, False)

        def tokens(found: tuple[object, ...] | None) -> list[str]:
            assert found is not None
            return str(found[0]).split()

        assert tokens(conn.execute(source).fetchone()) == tokens(body_0038)
        conn.execute(
            "WITH job AS (INSERT INTO procrastinate_jobs (queue_name, task_name, args, status)"
            " VALUES ('export', 'intake.export', jsonb_build_object('tenant_id', %s::text,"
            " 'export_id', %s::text), 'todo') RETURNING id) SELECT id FROM job",
            (str(row[1]), str(row[0])),
        )
        conn.execute("UPDATE procrastinate_jobs SET status = 'doing'")
        with conn.transaction():
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(row[1]),))
            ended = conn.execute("SELECT intake_end_stalled_export(%s)", (row[0],)).fetchone()
        assert ended == ("failed",)
        command.upgrade(cfg, "head")
        assert conn.execute(state).fetchone() == (True, True, True, False)


# -- 0041 (follow-ups 976, 1000) ---------------------------------------------------------------


def test_0041_leaves_older_extractions_unrecorded(scratch: tuple[Config, str]) -> None:
    """A model's text run from 0040 stays and its requested mode reads NULL (not recorded), never
    a guess; a downgrade drops the fact, and it is NULL again after a new upgrade."""
    cfg, admin = scratch
    command.upgrade(cfg, "0040")
    requested = "SELECT input_mode, input_mode_requested FROM extraction_runs"
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:  # a superuser: no RLS
        doc_id, _ = _seed_superseded_task(conn)
        conn.execute("DELETE FROM review_tasks")
        conn.execute("DELETE FROM validation_results")
        conn.execute("DELETE FROM extraction_runs")
        conn.execute(
            "INSERT INTO extraction_runs (tenant_id, document_id, generation, provider,"
            " model_requested, input_mode, thinking, prompt_hash, schema_version,"
            " pipeline_version, outcome)"
            " SELECT tenant_id, id, 1, 'ollama', 'm', 'text', false, repeat('a', 64), 'v', 'p',"
            " 'error' FROM documents WHERE id = %s",
            (doc_id,),
        )
        command.upgrade(cfg, "0041")
        assert conn.execute(requested).fetchall() == [("text", None)]
        conn.execute("UPDATE extraction_runs SET input_mode_requested = 'hybrid'")
        command.downgrade(cfg, "0040")
        command.upgrade(cfg, "0041")
        assert conn.execute(requested).fetchall() == [("text", None)]
