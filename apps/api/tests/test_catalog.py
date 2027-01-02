"""Catalog checks (ADR 0017): forced RLS everywhere, no bypass, grants match the committed list."""

from collections.abc import Iterator

import psycopg
import pytest

from intake_api.dbadmin import libpq_dsn
from tests.conftest import Db

SERVICE_ROLES = ("api", "parse_driver", "extract", "validate", "deliver", "importer", "maintenance")
# Every login but `migrator`: the service roles and the read-only `exporter` (migration 0026),
# which runs no stage, so it may not enqueue either.
ROLES = (*SERVICE_ROLES, "exporter")

# The committed grants list (migration 0001). A change to grants changes this test in the same PR.
TRANSITION = {"position", "stage_status", "failed_stage", "updated_at"}
STAGE_RUN = {"outcome", "error_class", "finished_at"}
EXPECTED_TABLE = {
    ("maintenance", "tenants", "SELECT"),
    ("api", "documents", "SELECT"),
    ("api", "documents", "INSERT"),
    ("importer", "documents", "SELECT"),
    ("importer", "documents", "INSERT"),
    *((r, "documents", "SELECT") for r in ("parse_driver", "extract", "validate", "deliver")),
    ("maintenance", "documents", "SELECT"),
    *((r, "artefacts", "SELECT") for r in ("api", "parse_driver", "extract", "validate")),
    ("parse_driver", "artefacts", "INSERT"),
    ("api", "stage_runs", "SELECT"),
    ("maintenance", "stage_runs", "SELECT"),
    *(
        (r, "stage_runs", p)
        for r in ("parse_driver", "extract", "validate", "deliver")
        for p in ("SELECT", "INSERT")
    ),
}
# Migration 0002: Procrastinate's tables (ADR 0011). `api` and `importer` have nothing here;
# they enqueue only through intake_enqueue_stage.
WORKERS = ("parse_driver", "extract", "validate", "deliver")
EXPECTED_TABLE |= {
    *((r, "procrastinate_jobs", p) for r in WORKERS for p in ("SELECT", "UPDATE")),
    *(("maintenance", "procrastinate_jobs", p) for p in ("SELECT", "INSERT", "UPDATE", "DELETE")),
    *((r, "procrastinate_events", "INSERT") for r in WORKERS),
    *(("maintenance", "procrastinate_events", p) for p in ("SELECT", "INSERT", "DELETE")),
    *(
        (r, "procrastinate_workers", p)
        for r in (*WORKERS, "maintenance")
        for p in ("SELECT", "INSERT", "UPDATE", "DELETE")
    ),
    *(
        ("maintenance", "procrastinate_periodic_defers", p)
        for p in ("SELECT", "INSERT", "UPDATE", "DELETE")
    ),
}
# Migration 0003: extraction runs (1.5). Written only by `extract`; read by the API and validate.
EXPECTED_TABLE |= {
    ("extract", "extraction_runs", "SELECT"),
    ("extract", "extraction_runs", "INSERT"),
    ("api", "extraction_runs", "SELECT"),
    ("validate", "extraction_runs", "SELECT"),
}
# Migration 0004: validation results (1.6). Written only by `validate`; read by the API.
EXPECTED_TABLE |= {
    ("validate", "validation_results", "SELECT"),
    ("validate", "validation_results", "INSERT"),
    ("api", "validation_results", "SELECT"),
}
EXPECTED_UPDATE_COLUMNS = {
    ("api", "documents"): TRANSITION | {"generation", "rejected_reason"},
    **{
        (r, "documents"): TRANSITION
        for r in ("parse_driver", "extract", "validate", "deliver", "maintenance")
    },
    **{(r, "stage_runs"): STAGE_RUN for r in ("parse_driver", "extract", "validate", "deliver")},
    ("maintenance", "stage_runs"): STAGE_RUN,
}


# Migration 0008: API keys (5.4, ADR 0019). The API reads keys and stamps their last use; only
# `migrator` (the `intake-keys` CLI) creates or revokes them.
EXPECTED_TABLE |= {("api", "api_keys", "SELECT")}
EXPECTED_UPDATE_COLUMNS[("api", "api_keys")] = {"last_used_at"}


# Migration 0006: the review queue (S4.5). Validate creates tasks; the API claims, edits and
# decides them and writes the edit log; deliver reads the corrected receipt.
EXPECTED_TABLE |= {
    ("validate", "review_tasks", "INSERT"),
    ("api", "review_tasks", "SELECT"),
    ("deliver", "review_tasks", "SELECT"),
    ("api", "review_edits", "SELECT"),
    ("api", "review_edits", "INSERT"),
}
EXPECTED_UPDATE_COLUMNS[("api", "review_tasks")] = {
    "status",
    "claimed_by",
    "claimed_at",
    "corrected_output",
    "decided_by",
    "decided_at",
    "reason",
    "updated_at",
}


# Migration 0007: delivery (6.1, ADR 0018). The API manages endpoints and inserts each secret
# without being able to read it; only `deliver` reads secrets and writes the delivery log.
EXPECTED_TABLE |= {
    ("api", "webhook_endpoints", "SELECT"),
    ("api", "webhook_endpoints", "INSERT"),
    ("api", "webhook_secrets", "INSERT"),
    ("deliver", "webhook_endpoints", "SELECT"),
    ("deliver", "webhook_secrets", "SELECT"),
    ("api", "deliveries", "SELECT"),
    ("deliver", "deliveries", "SELECT"),
    ("deliver", "deliveries", "INSERT"),
    ("deliver", "extraction_runs", "SELECT"),
    ("deliver", "validation_results", "SELECT"),
}
EXPECTED_UPDATE_COLUMNS[("api", "webhook_endpoints")] = {"enabled", "disabled_at"}
EXPECTED_UPDATE_COLUMNS[("deliver", "deliveries")] = {
    "status",
    "attempts",
    "last_status_code",
    "last_error_class",
    "last_attempt_at",
    "delivered_at",
    "updated_at",
}
FORCED_RLS_TABLES = {"review_tasks", "review_edits"}


# Migration 0014: the provider pause (S2.3, ADR 0015). Global, not tenant-owned (no RLS; listed
# in test_rls_matrix.NON_TENANT_TABLES). Only `extract`, the one service that calls a model.
EXPECTED_TABLE |= {("extract", "provider_pauses", p) for p in ("SELECT", "INSERT")}
EXPECTED_UPDATE_COLUMNS[("extract", "provider_pauses")] = {
    "consecutive_failures",
    "pauses",
    "paused_until",
    "reason",
    "last_status",
    "probe_token",
    "probe_until",
    "pause_epoch",
    "updated_at",
}


# Migration 0013: sign-in accounts and web sessions (S5.2, ADR 0021). The API reads accounts
# (it verifies passwords), creates sessions and stamps or revokes them; only `migrator` (the
# `intake-users` CLI) creates, disables or re-passwords accounts.
EXPECTED_TABLE |= {
    ("api", "users", "SELECT"),
    ("api", "web_sessions", "SELECT"),
    ("api", "web_sessions", "INSERT"),
}
EXPECTED_UPDATE_COLUMNS[("api", "web_sessions")] = {"last_seen_at", "revoked_at"}
FORCED_RLS_TABLES |= {"users", "web_sessions"}

# Migration 0015: write rate limits (follow-ups 17, 66). The API counts writes and rolls a
# window over; no role deletes a counter. `maintenance` reads two columns of artefacts for the
# orphan sweep (follow-up 18), checked in test_column_select_grants below.
EXPECTED_TABLE |= {("api", "rate_limits", "SELECT"), ("api", "rate_limits", "INSERT")}
EXPECTED_UPDATE_COLUMNS[("api", "rate_limits")] = {"window_start", "hits"}
FORCED_RLS_TABLES |= {"rate_limits"}
EXPECTED_SELECT_COLUMNS = {("maintenance", "artefacts"): {"tenant_id", "object_key"}}

# Migration 0019: Google Drive intake (S6.2, ADR 0024). Only `api` (the callback and its poller)
# has any right on these; the refresh tokens are in their own table.
EXPECTED_TABLE |= {
    ("api", "drive_connections", "SELECT"),
    ("api", "drive_connections", "INSERT"),
    *(("api", "drive_tokens", p) for p in ("SELECT", "INSERT", "DELETE")),
    *(("api", "drive_oauth_states", p) for p in ("SELECT", "INSERT", "DELETE")),
    # DELETE: `POST .../retry` forgets the download and store refusals (review of 2026-12-26).
    *(("api", "drive_skipped_files", p) for p in ("SELECT", "INSERT", "DELETE")),
}
EXPECTED_UPDATE_COLUMNS[("api", "drive_connections")] = {
    "status",
    "scope",
    "folder_id",
    "page_token",
    "next_poll_at",
    "poll_lease",
    "consecutive_failures",
    "last_error_class",
    "connected_by",
    "documents_created",
    "updated_at",
    "last_polled_at",
    "last_success_at",
    "disconnected_at",
}
EXPECTED_UPDATE_COLUMNS[("api", "drive_tokens")] = {"refresh_token", "updated_at"}
# The disconnect's queued revoke (follow-up 148).
EXPECTED_UPDATE_COLUMNS[("api", "drive_connections")].add("revoke_status")
# The revoke's deadline, fixed at the disconnect (follow-up 174, migration 0034).
EXPECTED_UPDATE_COLUMNS[("api", "drive_connections")].add("revoke_deadline_at")
EXPECTED_UPDATE_COLUMNS[("api", "drive_oauth_states")] = {"used_at"}
FORCED_RLS_TABLES |= {"drive_connections", "drive_tokens", "drive_oauth_states"}
FORCED_RLS_TABLES |= {"drive_skipped_files"}

# Migration 0021: Google Sheets export (S6.5, ADR 0025). The API inserts a refresh token and can
# never read it back; only `deliver` (the service that calls Sheets) reads tokens and sends rows.
EXPECTED_TABLE |= {
    *(("api", "sheets_targets", p) for p in ("SELECT", "INSERT", "DELETE")),
    ("api", "sheets_tokens", "INSERT"),
    *(("api", "sheets_oauth_states", p) for p in ("SELECT", "INSERT", "DELETE")),
    ("api", "sheet_exports", "SELECT"),
    ("deliver", "sheets_targets", "SELECT"),
    *(("deliver", "sheets_tokens", p) for p in ("SELECT", "DELETE")),
    *(("deliver", "sheet_exports", p) for p in ("SELECT", "INSERT")),
}
EXPECTED_UPDATE_COLUMNS[("api", "sheets_targets")] = {
    "status",
    "spreadsheet_id",
    "sheet_title",
    "header_written",
    "create_key",
    "next_run_at",
    "run_lease",
    "consecutive_failures",
    "last_error_class",
    "connected_by",
    "updated_at",
}
EXPECTED_UPDATE_COLUMNS[("api", "sheets_oauth_states")] = {"used_at"}
EXPECTED_UPDATE_COLUMNS[("deliver", "sheets_targets")] = {
    "status",
    "spreadsheet_id",
    "header_written",
    "next_run_at",
    "run_lease",
    "consecutive_failures",
    "last_error_class",
    "rows_exported",
    "updated_at",
    "last_run_at",
    "last_success_at",
}
EXPECTED_UPDATE_COLUMNS[("deliver", "sheets_tokens")] = {"refresh_token", "updated_at"}
EXPECTED_UPDATE_COLUMNS[("deliver", "sheet_exports")] = {
    "status",
    "attempts",
    "last_status_code",
    "last_error_class",
    "last_attempt_at",
    "exported_at",
    "exported_range",
    "updated_at",
}
FORCED_RLS_TABLES |= {"sheets_targets", "sheets_tokens", "sheets_oauth_states", "sheet_exports"}

# Migration 0022: provider containment across processes (S2.3; follow-ups 38, 104, 105). Global
# tables (no RLS; test_rls_matrix.NON_TENANT_TABLES). `extract` leases provider slots; nobody has
# a right on `model_spend_reservations` (only its definer functions touch it); `api` reads four
# columns of the provider pause for readiness and the runs summary.
EXPECTED_TABLE |= {("extract", "provider_slots", p) for p in ("SELECT", "INSERT")}
EXPECTED_UPDATE_COLUMNS[("extract", "provider_slots")] = {
    "lease_token",
    "lease_until",
    "updated_at",
}
EXPECTED_SELECT_COLUMNS[("api", "provider_pauses")] = {
    "provider",
    "paused_until",
    "reason",
    "probe_until",
}

# Migration 0024: published eval results (S4.6, follow-up 97). Project-level, not tenant-owned
# (no RLS; listed in test_rls_matrix.NON_TENANT_TABLES). Append-only: `importer` (the publish
# CLI) inserts, the API reads; no role updates or deletes a published row.
EXPECTED_TABLE |= {
    ("api", "eval_results", "SELECT"),
    ("importer", "eval_results", "SELECT"),
    ("importer", "eval_results", "INSERT"),
}

# Migration 0023: IMAP mailbox intake (S6.3, ADR 0022 amendment). Only `api` (its IMAP poller
# process): the cursor rows and the message records; no role deletes either.
EXPECTED_TABLE |= {
    ("api", "imap_mailboxes", "SELECT"),
    ("api", "imap_mailboxes", "INSERT"),
    ("api", "imap_messages", "SELECT"),
    ("api", "imap_messages", "INSERT"),
}
EXPECTED_UPDATE_COLUMNS[("api", "imap_mailboxes")] = {
    "source_hash",
    "uidvalidity",
    "last_uid",
    "status",
    "next_poll_at",
    "poll_lease",
    "consecutive_failures",
    "last_error_class",
    "cursor_resets",
    "messages_taken",
    "messages_refused",
    "documents_created",
    "updated_at",
    "last_polled_at",
    "last_success_at",
}
FORCED_RLS_TABLES |= {"imap_mailboxes", "imap_messages"}

# Migration 0025 (follow-up 204): `importer` withdraws a published eval result, two columns only;
# nothing else of a published row ever changes, and a withdrawal is final (a trigger).
EXPECTED_UPDATE_COLUMNS[("importer", "eval_results")] = {"withdrawn_at", "withdrawn_reason"}
# Migration 0025 (follow-up 140): the sweeper's and the stalled-job handler's `dead` marker run
# after a stale last attempt, instead of rewriting that run (`maintenance._close_run_dead`).
EXPECTED_TABLE |= {("maintenance", "stage_runs", "INSERT")}

# Migration 0026 (follow-up 123): `exporter` reads public-samples for the showcase export: whole
# tables where the API's read code selects whole rows, columns where it selects some.
EXPECTED_TABLE |= {
    ("exporter", t, "SELECT")
    for t in ("stage_runs", "extraction_runs", "validation_results", "review_tasks", "review_edits")
}
EXPECTED_SELECT_COLUMNS[("exporter", "documents")] = {
    "id",
    "tenant_id",
    "source",
    "filename",
    "content_type",
    "size_bytes",
    "sha256",
    "position",
    "stage_status",
    "failed_stage",
    "generation",
    "rejected_reason",
    "is_public_sample",
    "created_at",
    "updated_at",
}
EXPECTED_SELECT_COLUMNS[("exporter", "deliveries")] = {
    "id",
    "tenant_id",
    "document_id",
    "endpoint_id",
    "generation",
    "event_id",
    "event_type",
    "status",
    "attempts",
    "last_status_code",
    "last_error_class",
    "created_at",
    "last_attempt_at",
    "delivered_at",
}
EXPECTED_SELECT_COLUMNS[("exporter", "provider_pauses")] = {
    "provider",
    "paused_until",
    "reason",
    "probe_until",
}
# Migration 0026 (follow-up 18): the orphan sweep's records; the writers read them through the
# tenant policy in the insert trigger.
EXPECTED_TABLE |= {
    *(("maintenance", "swept_objects", p) for p in ("SELECT", "INSERT", "DELETE")),
    *((r, "swept_objects", "SELECT") for r in ("api", "importer", "parse_driver")),
}
EXPECTED_UPDATE_COLUMNS[("maintenance", "swept_objects")] = {"swept_at"}
FORCED_RLS_TABLES |= {"swept_objects"}
# Migration 0026 (S6.2): the chosen folder's display name.
EXPECTED_UPDATE_COLUMNS[("api", "drive_connections")].add("folder_name")
# Migration 0031 (follow-up 540): `maintenance` deletes ended rate-limit counters, reading the
# columns that name a row and its window only, never a count.
EXPECTED_TABLE |= {("maintenance", "rate_limits", "DELETE")}
EXPECTED_SELECT_COLUMNS[("maintenance", "rate_limits")] = {"tenant_id", "scope", "window_start"}
# Migration 0033 (follow-up 168, behind INTAKE_SHEETS_REVOKE_ON_DISCONNECT): a queued Sheets
# revoke. The API reads its status, never its token, and writes nothing (a reconnect
# supersedes through a definer); `deliver` reads every column but the token, which it gets only
# from its claim (`intake_sheets_claim_revoke`), and runs the revoke.
EXPECTED_SELECT_COLUMNS[("deliver", "sheets_revokes")] = {
    "id",
    "tenant_id",
    "status",
    "next_run_at",
    "run_lease",
    "consecutive_failures",
    "last_error_class",
    "created_at",
    "updated_at",
    "finished_at",
}
EXPECTED_SELECT_COLUMNS[("api", "sheets_revokes")] = {
    "id",
    "tenant_id",
    "status",
    "last_error_class",
    "created_at",
    "finished_at",
}
EXPECTED_UPDATE_COLUMNS[("deliver", "sheets_revokes")] = {
    "status",
    "refresh_token",
    "next_run_at",
    "run_lease",
    "consecutive_failures",
    "last_error_class",
    "updated_at",
    "finished_at",
}
FORCED_RLS_TABLES |= {"sheets_revokes"}
# Migration 0035 (6.6, ADR 0026): a push request. The API writes it and reads it back, never an
# outbox row; `deliver` hands it off and records which row, or why not.
EXPECTED_TABLE |= {
    ("api", "exports", "SELECT"),
    ("deliver", "exports", "SELECT"),
}
EXPECTED_UPDATE_COLUMNS[("deliver", "exports")] = {
    "status",
    "delivery_id",
    "sheet_export_id",
    "error_class",
    "updated_at",
}
FORCED_RLS_TABLES |= {"exports"}
EXPECTED_UPDATE_COLUMNS[("deliver", "exports")].add("drive_file_id")  # migration 0036
EXPECTED_UPDATE_COLUMNS[("deliver", "exports")].add("reported_dead_at")  # migration 0040
# Migration 0036 (6.6, ADR 0026): the Drive output connector. The API enables, re-arms and
# removes an output and reads both tables; `deliver` writes the outbox and runs the exporter.
EXPECTED_TABLE |= {
    ("api", "drive_outputs", "SELECT"),
    ("api", "drive_outputs", "DELETE"),
    ("api", "drive_files", "SELECT"),
    ("deliver", "drive_outputs", "SELECT"),
    ("deliver", "drive_files", "SELECT"),
    ("deliver", "drive_files", "INSERT"),
}
EXPECTED_UPDATE_COLUMNS[("api", "drive_outputs")] = {
    "status",
    "next_run_at",
    "consecutive_failures",
    "last_error_class",
    "updated_at",
}
# `api` writes neither `sheet_exports` nor `drive_files` since migration 0039 (follow-up 968):
# it re-arms dead rows through two definers.
EXPECTED_UPDATE_COLUMNS[("deliver", "drive_outputs")] = {
    "status",
    "folder_id",
    "next_run_at",
    "run_lease",
    "consecutive_failures",
    "last_error_class",
    "files_written",
    "updated_at",
    "last_run_at",
    "last_success_at",
}
EXPECTED_UPDATE_COLUMNS[("deliver", "drive_files")] = {
    "status",
    "attempts",
    "last_status_code",
    "last_error_class",
    "file_id",
    "last_attempt_at",
    "exported_at",
    "updated_at",
}
FORCED_RLS_TABLES |= {"drive_outputs", "drive_files"}


@pytest.fixture
def admin(db: Db) -> Iterator[psycopg.Connection]:
    with psycopg.connect(libpq_dsn(db.admin)) as conn:
        yield conn


def test_every_tenant_table_has_forced_rls(admin: psycopg.Connection) -> None:
    rows = admin.execute("""
        SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
        FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid
        WHERE a.attname = 'tenant_id' AND c.relkind = 'r'
          AND c.relnamespace = 'public'::regnamespace
    """).fetchall()
    assert {r[0] for r in rows} >= {
        "documents",
        "artefacts",
        "stage_runs",
        "extraction_runs",
        "validation_results",
    } | FORCED_RLS_TABLES
    assert [r[0] for r in rows if not (r[1] and r[2])] == []


def test_no_service_role_owns_a_table_or_bypasses_rls(admin: psycopg.Connection) -> None:
    owners = admin.execute(
        "SELECT DISTINCT tableowner FROM pg_tables WHERE schemaname = 'public'"
    ).fetchall()
    assert {o[0] for o in owners} == {"migrator"}
    bad = admin.execute(
        "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)"
        " AND (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb)",
        (list(ROLES),),
    ).fetchall()
    assert bad == []
    migrator = admin.execute(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = 'migrator'"
    ).fetchone()
    assert migrator is not None
    assert tuple(migrator) == (False, False)


def test_grants_match_the_committed_list(admin: psycopg.Connection) -> None:
    table = admin.execute(
        "SELECT grantee, table_name, privilege_type FROM information_schema.role_table_grants"
        " WHERE table_schema = 'public' AND grantee = ANY(%s)",
        (list(ROLES),),
    ).fetchall()
    assert set(table) == EXPECTED_TABLE

    columns: dict[tuple[str, str], set[str]] = {}
    for grantee, table_name, column, privilege in admin.execute(
        "SELECT grantee, table_name, column_name, privilege_type"
        " FROM information_schema.column_privileges"
        " WHERE table_schema = 'public' AND grantee = ANY(%s) AND privilege_type = 'UPDATE'"
        # Table-level UPDATE shows up per column too; those tables are checked above.
        " AND table_name NOT LIKE 'procrastinate%%'",
        (list(ROLES),),
    ).fetchall():
        assert privilege == "UPDATE"
        columns.setdefault((grantee, table_name), set()).add(column)
    assert columns == EXPECTED_UPDATE_COLUMNS


def test_function_execute_rights(admin: psycopg.Connection) -> None:
    def can_execute(role: str, signature: str) -> bool:
        row = admin.execute(
            "SELECT has_function_privilege(%s, %s::regprocedure, 'EXECUTE')", (role, signature)
        ).fetchone()
        assert row is not None
        return bool(row[0])

    # Migration 0005 replaced the three-argument form with one taking a schedule time.
    enqueue = "intake_enqueue_stage(text, uuid, integer, timestamptz)"
    assert all(can_execute(r, enqueue) for r in SERVICE_ROLES)
    assert not can_execute("exporter", enqueue)
    spend = "intake_model_spend_today()"
    assert [r for r in ROLES if can_execute(r, spend)] == ["extract"]
    # Migration 0026: the caller's tenant name (follow-up 273), and the sweep guard trigger,
    # which no role calls (a trigger function runs without EXECUTE).
    assert [r for r in ROLES if can_execute(r, "intake_current_tenant_name()")] == ["api"]
    assert [r for r in ROLES if can_execute(r, "intake_guard_swept_object()")] == []
    exporter_functions = admin.execute(
        "SELECT p.oid::regprocedure::text FROM pg_proc p"
        " WHERE p.pronamespace = 'public'::regnamespace"
        " AND has_function_privilege('exporter', p.oid, 'EXECUTE')"
    ).fetchall()
    assert exporter_functions == []
    # Migration 0022: the spend holds (follow-up 38).
    for signature in (
        "intake_reserve_model_spend(numeric, numeric, integer)",
        "intake_settle_model_spend(uuid)",
    ):
        assert [r for r in SERVICE_ROLES if can_execute(r, signature)] == ["extract"], signature
    # Migration 0016: the operator retry for public samples (follow-up 63).
    retry = "intake_retry_public_sample(uuid, integer)"
    assert [r for r in SERVICE_ROLES if can_execute(r, retry)] == ["importer"]
    # Migration 0028: the in-place re-parse for public samples (follow-up 327).
    reparse = "intake_reparse_public_sample(uuid, integer, boolean)"
    assert [r for r in ROLES if can_execute(r, reparse)] == ["importer"]
    # Migration 0025: the backlog ages for the maintenance queue-age alert (197, 173).
    for signature in ("intake_imap_due_age()", "intake_sheets_pending_age()"):
        assert [r for r in SERVICE_ROLES if can_execute(r, signature)] == ["maintenance"]
    # Migration 0033: cross-tenant upkeep (follow-ups 174, 319) and the Sheets revoke (168).
    for signature in (
        "intake_expire_drive_revokes()",  # migration 0034 (follow-up 174)
        "intake_prune_swept_objects(integer)",
        "intake_prune_sheets_revokes(integer, integer)",  # migration 0034 (follow-up 168)
        "intake_end_stalled_export(uuid)",  # migration 0038 (follow-up 962)
        "intake_drive_files_pending_age()",  # migration 0040 (follow-up 961)
    ):
        assert [r for r in ROLES if can_execute(r, signature)] == ["maintenance"], signature
    for signature in (
        "intake_sheets_queue_revoke()",
        "intake_sheets_supersede_revokes()",
        "intake_rearm_sheet_exports(uuid)",  # migration 0039 (follow-up 968)
        "intake_rearm_drive_files(uuid)",
    ):
        assert [r for r in ROLES if can_execute(r, signature)] == ["api"], signature
    for signature in (
        "intake_sheets_revokes_due(integer)",
        "intake_sheets_claim_revoke(uuid, integer)",
        "intake_drive_shares_grant()",
        "intake_drive_outputs_due(integer)",  # migration 0036
    ):
        assert [r for r in ROLES if can_execute(r, signature)] == ["deliver"], signature
    procrastinate = [
        f[0]
        for f in admin.execute(
            "SELECT p.oid::regprocedure::text FROM pg_proc p"
            " WHERE p.pronamespace = 'public'::regnamespace AND p.proname LIKE 'procrastinate%%'"
        ).fetchall()
    ]
    assert len(procrastinate) > 10
    for signature in procrastinate:
        assert not can_execute("api", signature), signature
        assert not can_execute("importer", signature), signature
        assert can_execute("parse_driver", signature), signature
    # No function in the schema is executable by PUBLIC, now or (default privileges) later.
    public_exec = admin.execute(
        "SELECT p.oid::regprocedure::text FROM pg_proc p, aclexplode(p.proacl) a"
        " WHERE p.pronamespace = 'public'::regnamespace AND a.grantee = 0"
        " AND a.privilege_type = 'EXECUTE'"
    ).fetchall()
    assert public_exec == []
    unrevoked = admin.execute(
        "SELECT p.oid::regprocedure::text FROM pg_proc p"
        " WHERE p.pronamespace = 'public'::regnamespace AND p.proacl IS NULL"
    ).fetchall()
    assert unrevoked == []  # a NULL ACL means the default, which includes PUBLIC
    defaults = admin.execute(
        "SELECT defaclacl::text FROM pg_default_acl"
        " WHERE defaclnamespace = 0 AND defaclrole = 'migrator'::regrole AND defaclobjtype = 'f'"
    ).fetchall()
    # PUBLIC is the empty grantee: an entry "=X/..." would mean PUBLIC keeps EXECUTE.
    assert defaults == [("{migrator=X/migrator}",)]


def test_definer_functions_cannot_be_shadowed(admin: psycopg.Connection) -> None:
    """Every SECURITY DEFINER function puts `pg_temp` last (review 1.3, H1), and no service can
    create temporary objects."""
    definers = admin.execute(
        "SELECT p.oid::regprocedure::text, p.proconfig FROM pg_proc p"
        " WHERE p.pronamespace = 'public'::regnamespace AND p.prosecdef"
    ).fetchall()
    assert sorted(d[0] for d in definers) == [
        "intake_cancel_superseded_jobs(uuid,integer)",  # migration 0017 (follow-up 22)
        "intake_current_tenant_name()",  # migration 0026 (follow-up 273)
        "intake_drive_due(integer)",  # migration 0019 (Drive poller)
        "intake_drive_files_pending_age()",  # migration 0040 (follow-up 961)
        "intake_drive_outputs_due(integer)",  # migration 0036 (Drive output exporter)
        "intake_drive_shares_grant()",  # migration 0033 (follow-up 168)
        "intake_end_stalled_export(uuid)",  # migration 0038 (follow-up 962)
        "intake_enqueue_export(uuid)",  # migration 0035 (6.6)
        "intake_enqueue_stage(text,uuid,integer,timestamp with time zone)",
        "intake_expire_drive_revokes()",  # migration 0034 (follow-up 174; 0033's took a deadline)
        "intake_imap_due_age()",  # migration 0025 (follow-up 197)
        "intake_model_spend_today()",
        "intake_prune_sheets_revokes(integer,integer)",  # migration 0034 (follow-up 168)
        "intake_prune_swept_objects(integer)",  # migration 0033 (follow-up 319)
        "intake_rearm_drive_files(uuid)",  # migration 0039 (follow-up 968)
        "intake_rearm_sheet_exports(uuid)",  # migration 0039 (follow-up 968)
        "intake_release_idempotency_key(text)",  # migration 0017 (follow-up 90)
        "intake_reparse_public_sample(uuid,integer,boolean)",  # migration 0028 (follow-up 327)
        "intake_reserve_model_spend(numeric,numeric,integer)",  # migration 0022 (follow-up 38)
        "intake_retry_public_sample(uuid,integer)",  # migration 0016
        "intake_settle_model_spend(uuid)",  # migration 0022 (follow-up 38)
        "intake_sheets_claim_revoke(uuid,integer)",  # migration 0033 (follow-up 168)
        "intake_sheets_due(integer)",  # migration 0021 (Sheets exporter)
        "intake_sheets_pending_age()",  # migration 0025 (follow-up 173)
        "intake_sheets_queue_revoke()",  # migration 0033 (follow-up 168)
        "intake_sheets_revokes_due(integer)",  # migration 0033 (follow-up 168)
        "intake_sheets_supersede_revokes()",  # migration 0033 (follow-up 168)
    ]
    for signature, config in definers:
        assert config == ["search_path=pg_catalog, public, pg_temp"], signature
    for role in ROLES:
        row = admin.execute(
            "SELECT has_database_privilege(%s, current_database(), 'TEMPORARY')", (role,)
        ).fetchone()
        assert row == (False,), role


# Migration 0035: the API inserts a push request's own columns only.
EXPECTED_INSERT_COLUMNS = {
    ("api", "exports"): {
        "tenant_id",
        "document_id",
        "generation",
        "destination_kind",
        "destination_id",
        "idempotency_key",
        "requested_by",
    },
    ("api", "drive_outputs"): {"tenant_id", "target_id", "folder_name", "connected_by"},
}


def test_column_insert_grants(admin: psycopg.Connection) -> None:
    """INSERT granted on some columns only; table-level INSERT is checked by
    test_grants_match_the_committed_list, which these don't show up in."""
    table_level = {
        (r[0], r[1])
        for r in admin.execute(
            "SELECT grantee, table_name FROM information_schema.role_table_grants"
            " WHERE table_schema = 'public' AND grantee = ANY(%s) AND privilege_type = 'INSERT'",
            (list(ROLES),),
        ).fetchall()
    }
    columns: dict[tuple[str, str], set[str]] = {}
    for grantee, table_name, column in admin.execute(
        "SELECT grantee, table_name, column_name FROM information_schema.column_privileges"
        " WHERE table_schema = 'public' AND grantee = ANY(%s) AND privilege_type = 'INSERT'"
        " AND table_name NOT LIKE 'procrastinate%%'",
        (list(ROLES),),
    ).fetchall():
        if (grantee, table_name) not in table_level:
            columns.setdefault((grantee, table_name), set()).add(column)
    assert columns == EXPECTED_INSERT_COLUMNS


def test_column_select_grants(admin: psycopg.Connection) -> None:
    """SELECT granted on some columns only (migration 0015); table-level SELECT is checked by
    test_grants_match_the_committed_list, which these don't show up in."""
    table_level = {
        (r[0], r[1])
        for r in admin.execute(
            "SELECT grantee, table_name FROM information_schema.role_table_grants"
            " WHERE table_schema = 'public' AND grantee = ANY(%s) AND privilege_type = 'SELECT'",
            (list(ROLES),),
        ).fetchall()
    }
    columns: dict[tuple[str, str], set[str]] = {}
    for grantee, table_name, column in admin.execute(
        "SELECT grantee, table_name, column_name FROM information_schema.column_privileges"
        " WHERE table_schema = 'public' AND grantee = ANY(%s) AND privilege_type = 'SELECT'",
        (list(ROLES),),
    ).fetchall():
        if (grantee, table_name) not in table_level:
            columns.setdefault((grantee, table_name), set()).add(column)
    assert columns == EXPECTED_SELECT_COLUMNS


def test_the_public_sample_retry_starts_each_stage_where_the_api_retry_does(
    admin: psycopg.Connection,
) -> None:
    """Migration 0016 copies `stages.STAGE_AT` into plpgsql (follow-up 63): the positions it
    accepts and the stage it enqueues from each must be the ones `next_stage` gives, or the
    importer's retry and `POST /documents/{id}/retry` drift apart."""
    import re

    from intake_api.stages import ACTIVE_STAGES, STAGE_AT

    row = admin.execute(
        "SELECT pg_get_functiondef('intake_retry_public_sample(uuid, integer)'::regprocedure)"
    ).fetchone()
    assert row is not None
    body: str = row[0]
    cases = dict(re.findall(r"WHEN '(\w+)' THEN '(\w+)'", body))
    [accepted] = re.findall(r"position IN \(([^)]*)\)", body)
    expected = {p: s for p, s in STAGE_AT.items() if s in ACTIVE_STAGES}
    assert cases == expected
    assert set(re.findall(r"'(\w+)'", accepted)) == set(expected)


# -- follow-up sweep, API intake (migration 0017) -------------------------------------------


@pytest.mark.parametrize(
    "signature",
    [
        "intake_cancel_superseded_jobs(uuid, integer)",
        "intake_release_idempotency_key(text)",
        "intake_enqueue_export(uuid)",  # migration 0035
    ],
)
def test_only_api_may_call_the_intake_definer_functions(
    admin: psycopg.Connection, signature: str
) -> None:
    allowed = [
        role
        for role in ROLES
        if admin.execute(
            "SELECT has_function_privilege(%s, %s::regprocedure, 'EXECUTE')", (role, signature)
        ).fetchone()
        == (True,)
    ]
    assert allowed == ["api"]


def test_the_inbox_indexes_end_with_the_keyset_order(admin: psycopg.Connection) -> None:
    rows = admin.execute(
        "SELECT indexname, indexdef FROM pg_indexes"
        " WHERE tablename = 'documents' AND indexname LIKE 'documents_inbox%%'"
    ).fetchall()
    definitions = {name: definition.split(" USING btree ")[1] for name, definition in rows}
    assert definitions == {
        "documents_inbox": "(tenant_id, created_at DESC, id DESC)",
        "documents_inbox_position": '(tenant_id, "position", created_at DESC, id DESC)',
        "documents_inbox_stage_status": "(tenant_id, stage_status, created_at DESC, id DESC)"
        " WHERE (stage_status <> 'ok'::text)",
        "documents_inbox_source": "(tenant_id, source, created_at DESC, id DESC)",  # 0035
    }


def test_tenant_names_are_unique_by_their_key(admin: psycopg.Connection) -> None:
    """Migration 0032 (follow-up 570): besides the id and the slug, the name is unique by the
    key `intake-tenants` compares (`tenants.NAME_KEY_SQL`)."""
    rows = admin.execute(
        "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'tenants'"
    ).fetchall()
    definitions = {
        name: definition.split(" ON public.tenants USING btree ") for name, definition in rows
    }
    assert definitions == {
        "tenants_pkey": ["CREATE UNIQUE INDEX tenants_pkey", "(id)"],
        "tenants_slug_key": ["CREATE UNIQUE INDEX tenants_slug_key", "(slug)"],
        "tenants_name_key_unique": [
            "CREATE UNIQUE INDEX tenants_name_key_unique",
            "(lower(btrim(regexp_replace(NORMALIZE(name, NFKC), '\\s+'::text, ' '::text,"
            " 'g'::text))))",
        ],
    }
