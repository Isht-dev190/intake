"""Table definitions for SQLAlchemy Core queries. Migrations are the source of truth for the
schema (RLS, grants, checks); these mirror the columns."""

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Computed,
    DateTime,
    FetchedValue,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    MetaData,
    Numeric,
    Table,
    Text,
    Uuid,
)
from sqlalchemy.dialects.postgresql import ARRAY, BYTEA, JSONB

from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID

metadata = MetaData()

tenants = Table(
    "tenants",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("slug", Text, nullable=False, unique=True),
    Column("name", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

documents = Table(
    "documents",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("source", Text, nullable=False),
    Column("filename", Text, nullable=False),
    Column("content_type", Text, nullable=False),
    Column("size_bytes", BigInteger, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("object_key", Text, nullable=False),
    Column("position", Text, nullable=False),
    Column("stage_status", Text, nullable=False),
    Column("failed_stage", Text),
    Column("generation", Integer, nullable=False),
    Column("rejected_reason", Text),
    Column(
        "is_public_sample", Boolean, Computed(f"tenant_id = '{PUBLIC_SAMPLES_TENANT_ID}'::uuid")
    ),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    # Migration 0010: the upload's Idempotency-Key header, unique per tenant; null without one.
    Column("idempotency_key", Text),
)

artefacts = Table(
    "artefacts",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("document_id", Uuid, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("producer", Text, nullable=False),
    Column("page", Integer),
    Column("object_key", Text, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("size_bytes", BigInteger, nullable=False),
    Column("metadata", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

stage_runs = Table(
    "stage_runs",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("document_id", Uuid, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("stage", Text, nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("outcome", Text, nullable=False),
    Column("error_class", Text),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
)


extraction_runs = Table(
    "extraction_runs",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("document_id", Uuid, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("stage_run_id", Uuid),
    Column("provider", Text, nullable=False),
    Column("model_requested", Text, nullable=False),
    Column("model_served", Text),
    Column("model_digest", Text),
    Column("input_mode", Text, nullable=False),
    # The mode asked for; `hybrid` beside an `input_mode` of `text` is a fallback. NULL: not
    # recorded (migration 0041).
    Column("input_mode_requested", Text),
    Column("thinking", Boolean, nullable=False),
    Column("prompt_hash", Text, nullable=False),
    Column("schema_version", Text, nullable=False),
    Column("pipeline_version", Text, nullable=False),
    Column("parse_artefact_id", Uuid),
    Column("max_output_tokens", Integer),
    # The context window sent (Ollama's `num_ctx`); NULL when none is (migration 0025, 249).
    Column("context_tokens", Integer),
    Column("finish_reason", Text),
    Column("input_truncated", Boolean, nullable=False, server_default=FetchedValue()),
    Column("output", JSONB),
    Column("outcome", Text, nullable=False),
    Column("repair_attempts", Integer, nullable=False, server_default=FetchedValue()),
    Column("error_class", Text),
    Column("input_tokens", Integer),
    Column("output_tokens", Integer),
    Column("latency_ms", Integer),
    Column("cost_usd", Numeric(12, 6), nullable=False, server_default=FetchedValue()),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    # Composite tenant keys (migration 0011, follow-up 42): no link to another tenant's row.
    ForeignKeyConstraint(
        ["tenant_id", "stage_run_id"],
        ["stage_runs.tenant_id", "stage_runs.id"],
        name="extraction_runs_tenant_id_stage_run_id_fkey",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "parse_artefact_id"],
        ["artefacts.tenant_id", "artefacts.id"],
        name="extraction_runs_tenant_id_parse_artefact_id_fkey",
    ),
)

validation_results = Table(
    "validation_results",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("document_id", Uuid, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("stage_run_id", Uuid),
    Column("extraction_run_id", Uuid, nullable=False),
    Column("parse_artefact_id", Uuid),
    Column("rules_version", Text, nullable=False),
    Column("decision", Text, nullable=False),
    Column("verdict", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    # Composite tenant keys (migration 0011, follow-up 42).
    ForeignKeyConstraint(
        ["tenant_id", "stage_run_id"],
        ["stage_runs.tenant_id", "stage_runs.id"],
        name="validation_results_tenant_id_stage_run_id_fkey",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "extraction_run_id"],
        ["extraction_runs.tenant_id", "extraction_runs.id"],
        name="validation_results_tenant_id_extraction_run_id_fkey",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "parse_artefact_id"],
        ["artefacts.tenant_id", "artefacts.id"],
        name="validation_results_tenant_id_parse_artefact_id_fkey",
    ),
)

review_tasks = Table(
    "review_tasks",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("document_id", Uuid, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("stage_run_id", Uuid, nullable=False),
    Column("validation_result_id", Uuid, nullable=False),
    Column("status", Text, nullable=False, server_default=FetchedValue()),
    Column("claimed_by", Text),
    Column("claimed_at", DateTime(timezone=True)),
    Column("corrected_output", JSONB(none_as_null=True)),
    Column("decided_by", Text),
    Column("decided_at", DateTime(timezone=True)),
    Column("reason", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    # Composite tenant keys (migration 0011, follow-up 42).
    ForeignKeyConstraint(
        ["tenant_id", "stage_run_id"],
        ["stage_runs.tenant_id", "stage_runs.id"],
        name="review_tasks_tenant_id_stage_run_id_fkey",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "validation_result_id"],
        ["validation_results.tenant_id", "validation_results.id"],
        name="review_tasks_tenant_id_validation_result_id_fkey",
    ),
    # Validate inserts tasks but may not read them: no implicit `RETURNING id`.
    implicit_returning=False,
)

review_edits = Table(
    "review_edits",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("seq", BigInteger, nullable=False, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("task_id", Uuid, nullable=False),
    Column("field_path", Text, nullable=False),
    Column("old_value", JSONB, nullable=False),
    Column("new_value", JSONB, nullable=False),
    Column("editor", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
)

# Migration 0008 (5.4, ADR 0019): the SHA-256 of each key, never the key.
api_keys = Table(
    "api_keys",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("prefix", Text, nullable=False),
    Column("key_hash", BYTEA, nullable=False),
    Column("scopes", ARRAY(Text), nullable=False),
    Column("name", Text, nullable=False, server_default=FetchedValue()),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("last_used_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
)

# Migration 0007 (6.1, ADR 0018): webhook endpoints, their secrets (only `deliver` reads them)
# and the per-endpoint outbox and delivery log.
webhook_endpoints = Table(
    "webhook_endpoints",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("url", Text, nullable=False),
    Column("enabled", Boolean, nullable=False, server_default=FetchedValue()),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("disabled_at", DateTime(timezone=True)),
)

webhook_secrets = Table(
    "webhook_secrets",
    metadata,
    Column("endpoint_id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, nullable=False),
    Column("secret", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
)

deliveries = Table(
    "deliveries",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("document_id", Uuid, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("endpoint_id", Uuid, nullable=False),
    Column("event_id", Text, nullable=False),
    Column("event_type", Text, nullable=False),
    Column("body", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=FetchedValue()),
    Column("attempts", Integer, nullable=False, server_default=FetchedValue()),
    Column("last_status_code", Integer),
    Column("last_error_class", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("last_attempt_at", DateTime(timezone=True)),
    Column("delivered_at", DateTime(timezone=True)),
)

# Migration 0013 (S5.2, ADR 0021): sign-in accounts, one per tenant, and their web sessions.
# The `api` role reads accounts, creates sessions and stamps or revokes them; `intake-users`
# (as `migrator`) manages accounts.
users = Table(
    "users",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("email", Text, nullable=False),
    Column("password_hash", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column(
        "password_changed_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=FetchedValue(),
    ),
    Column("disabled_at", DateTime(timezone=True)),
)

web_sessions = Table(
    "web_sessions",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("user_id", Uuid, nullable=False),
    Column("token_hash", BYTEA, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("last_seen_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("revoked_at", DateTime(timezone=True)),
    # The account's password_changed_at when the session was made (migration 0013).
    Column("password_changed_at", DateTime(timezone=True), nullable=False),
    ForeignKeyConstraint(["tenant_id", "user_id"], ["users.tenant_id", "users.id"]),
)

# -- migration 0016 (follow-up sweep) ---------------------------------------------------------
# The dataset and revision an import came from (`cord-v2@<revision>`); null for every other
# document. Appended here rather than in the table above so concurrent edits stay separate.
documents.append_column(Column("source_label", Text))

# -- migration 0015 (rate limits) -------------------------------------------------------------
# One fixed-window write counter per tenant and scope (`intake_api.ratelimit`).
rate_limits = Table(
    "rate_limits",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("scope", Text, primary_key=True),
    Column("window_start", DateTime(timezone=True), nullable=False),
    Column("hits", Integer, nullable=False),
)

# -- migration 0019 (Google Drive intake, S6.2; ADR 0024) -----------------------------------
# A tenant's Drive connection and its poll schedule (`intake_api.drive`). No token here.
drive_connections = Table(
    "drive_connections",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("status", Text, nullable=False, server_default=FetchedValue()),
    Column("scope", Text, nullable=False),
    Column("folder_id", Text),
    Column("page_token", Text),
    Column("next_poll_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("poll_lease", Uuid),
    Column("consecutive_failures", Integer, nullable=False, server_default=FetchedValue()),
    Column("last_error_class", Text),
    Column("connected_by", Text, nullable=False),
    Column("documents_created", Integer, nullable=False, server_default=FetchedValue()),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("last_polled_at", DateTime(timezone=True)),
    Column("last_success_at", DateTime(timezone=True)),
    Column("disconnected_at", DateTime(timezone=True)),
)

# The refresh token of each connection; only `api` has any right on it (migration 0019).
drive_tokens = Table(
    "drive_tokens",
    metadata,
    Column("connection_id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, nullable=False),
    Column("refresh_token", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    ForeignKeyConstraint(
        ["tenant_id", "connection_id"], ["drive_connections.tenant_id", "drive_connections.id"]
    ),
)

# One started OAuth authorization: hashes of its state and browser binding, its PKCE verifier.
drive_oauth_states = Table(
    "drive_oauth_states",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("state_hash", BYTEA, nullable=False),
    Column("binding_hash", BYTEA, nullable=False),
    Column("code_verifier", Text, nullable=False),
    Column("caller", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("used_at", DateTime(timezone=True)),
)

# File versions a poll downloaded and refused, so a later scan doesn't download them again.
drive_skipped_files = Table(
    "drive_skipped_files",
    metadata,
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), primary_key=True),
    Column("file_key", Text, primary_key=True),
    Column("reason", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
)

# The disconnect's queued revoke at Google (follow-up 148, migration 0020): `pending`, `revoked`,
# `failed`, `superseded` or `skipped_shared`; disconnected connections only.
drive_connections.append_column(Column("revoke_status", Text))
# The chosen folder's display name (migration 0026; at most 200 characters, display only).
drive_connections.append_column(Column("folder_name", Text))
# A queued revoke's deadline, fixed at the disconnect (migration 0034, follow-up 174).
drive_connections.append_column(Column("revoke_deadline_at", DateTime(timezone=True)))

# Migration 0021 (S6.5, ADR 0025): the Google Sheets export (`intake_api.sheets`). A tenant's
# sheet target and its run schedule; no token here.
sheets_targets = Table(
    "sheets_targets",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("status", Text, nullable=False, server_default=FetchedValue()),
    Column("spreadsheet_id", Text),
    Column("sheet_title", Text, nullable=False),
    Column("header_written", Boolean, nullable=False, server_default=FetchedValue()),
    Column("create_key", Uuid, nullable=False, server_default=FetchedValue()),
    Column("next_run_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("run_lease", Uuid),
    Column("consecutive_failures", Integer, nullable=False, server_default=FetchedValue()),
    Column("last_error_class", Text),
    Column("connected_by", Text, nullable=False),
    Column("rows_exported", Integer, nullable=False, server_default=FetchedValue()),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("last_run_at", DateTime(timezone=True)),
    Column("last_success_at", DateTime(timezone=True)),
)

# Refresh tokens: `api` may only insert one, `deliver` alone reads them (migration 0021).
sheets_tokens = Table(
    "sheets_tokens",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("target_id", Uuid, nullable=False),
    Column("refresh_token", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    ForeignKeyConstraint(
        ["tenant_id", "target_id"], ["sheets_targets.tenant_id", "sheets_targets.id"]
    ),
)

# One started Sheets authorization (as drive_oauth_states, kept apart).
sheets_oauth_states = Table(
    "sheets_oauth_states",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("state_hash", BYTEA, nullable=False),
    Column("binding_hash", BYTEA, nullable=False),
    Column("code_verifier", Text, nullable=False),
    Column("caller", Text, nullable=False),
    Column("sheet_title", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("used_at", DateTime(timezone=True)),
)

# The export log and outbox: one row per (target, document, generation), the cells as sent.
sheet_exports = Table(
    "sheet_exports",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("target_id", Uuid, nullable=False),
    Column("document_id", Uuid, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("row_key", Text, nullable=False),
    Column("cells", JSONB, nullable=False),
    Column("status", Text, nullable=False, server_default=FetchedValue()),
    Column("attempts", Integer, nullable=False, server_default=FetchedValue()),
    Column("last_status_code", Integer),
    Column("last_error_class", Text),
    Column("exported_range", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("last_attempt_at", DateTime(timezone=True)),
    Column("exported_at", DateTime(timezone=True)),
    ForeignKeyConstraint(
        ["tenant_id", "target_id"], ["sheets_targets.tenant_id", "sheets_targets.id"]
    ),
    ForeignKeyConstraint(["tenant_id", "document_id"], ["documents.tenant_id", "documents.id"]),
)

# -- migration 0023 (IMAP mailbox intake, S6.3; ADR 0022 amendment) ----------------------------
# Each configured mailbox's cursor and poll schedule (`intake_api.imap`). No server, account or
# password: a mailbox is its config's slug.
imap_mailboxes = Table(
    "imap_mailboxes",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("name", Text, nullable=False),
    Column("source_hash", BYTEA),
    Column("uidvalidity", BigInteger),
    Column("last_uid", BigInteger, nullable=False, server_default=FetchedValue()),
    Column("status", Text, nullable=False, server_default=FetchedValue()),
    Column("next_poll_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("poll_lease", Uuid),
    Column("consecutive_failures", Integer, nullable=False, server_default=FetchedValue()),
    Column("last_error_class", Text),
    Column("cursor_resets", Integer, nullable=False, server_default=FetchedValue()),
    Column("messages_taken", Integer, nullable=False, server_default=FetchedValue()),
    Column("messages_refused", Integer, nullable=False, server_default=FetchedValue()),
    Column("documents_created", Integer, nullable=False, server_default=FetchedValue()),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("last_polled_at", DateTime(timezone=True)),
    Column("last_success_at", DateTime(timezone=True)),
)

# One row per message a pass decided on: hashes, sizes, UIDs and the outcome; nothing from the
# message itself.
imap_messages = Table(
    "imap_messages",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("mailbox_id", Uuid, primary_key=True),
    Column("uidvalidity", BigInteger, primary_key=True),
    Column("uid", BigInteger, primary_key=True),
    Column("message_key", Text),
    Column("size_bytes", BigInteger, nullable=False),
    Column("outcome", Text, nullable=False),
    Column("reason", Text),
    Column("documents_created", Integer, nullable=False, server_default=FetchedValue()),
    Column("parts_skipped", Integer, nullable=False, server_default=FetchedValue()),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    # SHA-256 of the Date and From headers (`imap.header_hash`; migration 0025, follow-up 212).
    Column("header_hash", BYTEA),
    ForeignKeyConstraint(
        ["tenant_id", "mailbox_id"], ["imap_mailboxes.tenant_id", "imap_mailboxes.id"]
    ),
)

# -- migration 0026 (orphan sweep tombstones, follow-up 18; ADR 0013 amendment) ---------------
# One row per object the orphan sweep recorded before deleting it (`maintenance.sweep_orphans`);
# the insert trigger on `documents` and `artefacts` refuses a row naming one recorded within the
# window. Keys and times only. Mirrors migration 0026 exactly (`tests/test_schema_swept.py`).
swept_objects = Table(
    "swept_objects",
    metadata,
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), primary_key=True),
    Column("bucket", Text, primary_key=True),
    Column("blob_key", Text, primary_key=True),
    Column("swept_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
)

# -- migration 0028 (public samples held at parsed, follow-up 64) -----------------------------
# True: the pipeline stops this document at `parsed` (no extract job is queued after its parse;
# `queue.enqueue`). Only a dataset document in public-samples may be held; the importer holds
# every import unless it is asked to extract (`intake-import --extract`).
documents.append_column(
    Column("hold_at_parsed", Boolean, nullable=False, server_default=FetchedValue())
)

# -- migration 0033 (a queued Sheets revoke, follow-up 168; off unless
# INTAKE_SHEETS_REVOKE_ON_DISCONNECT) ----------------------------------------------------------
# A disconnected target's refresh token, kept only while its revoke at Google is `pending`. The
# API reads the status columns only; `deliver` (the exporter) runs it.
sheets_revokes = Table(
    "sheets_revokes",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("status", Text, nullable=False, server_default=FetchedValue()),
    Column("refresh_token", Text),
    Column("next_run_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("run_lease", Uuid),
    Column("consecutive_failures", Integer, nullable=False, server_default=FetchedValue()),
    Column("last_error_class", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("finished_at", DateTime(timezone=True)),
)

# -- migration 0035 (pushing a delivered document's output on request, 6.6; ADR 0026) ---------
# One push request: the API writes it, the deliver service hands it off to the outbox
# (`deliveries` or `sheet_exports`) and records which row, or why not (`intake_api.exports`).
exports = Table(
    "exports",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("document_id", Uuid, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("destination_kind", Text, nullable=False),
    Column("destination_id", Uuid, nullable=False),
    Column("idempotency_key", Text, nullable=False),
    Column("requested_by", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=FetchedValue()),
    Column("delivery_id", Uuid),
    Column("sheet_export_id", Uuid),
    Column("drive_file_id", Uuid),  # migration 0036
    Column("error_class", Text),
    Column("reported_dead_at", DateTime(timezone=True)),  # migration 0040
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    ForeignKeyConstraint(["tenant_id", "document_id"], ["documents.tenant_id", "documents.id"]),
)

# -- migration 0036 (the Drive output connector, 6.6; ADR 0026) ---------------------------------
# One per tenant, on its Sheets connection's grant (`intake_api.drive_output`).
drive_outputs = Table(
    "drive_outputs",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, ForeignKey("tenants.id"), nullable=False),
    Column("target_id", Uuid, nullable=False),
    Column("status", Text, nullable=False, server_default=FetchedValue()),
    Column("folder_name", Text, nullable=False),
    Column("folder_id", Text),
    Column("create_key", Uuid, nullable=False, server_default=FetchedValue()),
    Column("next_run_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("run_lease", Uuid),
    Column("consecutive_failures", Integer, nullable=False, server_default=FetchedValue()),
    Column("last_error_class", Text),
    Column("connected_by", Text, nullable=False),
    Column("files_written", Integer, nullable=False, server_default=FetchedValue()),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("last_run_at", DateTime(timezone=True)),
    Column("last_success_at", DateTime(timezone=True)),
    ForeignKeyConstraint(
        ["tenant_id", "target_id"], ["sheets_targets.tenant_id", "sheets_targets.id"]
    ),
)

# The outbox: one JSON file per document generation.
drive_files = Table(
    "drive_files",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("tenant_id", Uuid, nullable=False),
    Column("output_id", Uuid, nullable=False),
    Column("document_id", Uuid, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("file_key", Text, nullable=False),
    Column("body", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=FetchedValue()),
    Column("attempts", Integer, nullable=False, server_default=FetchedValue()),
    Column("last_status_code", Integer),
    Column("last_error_class", Text),
    Column("file_id", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
    Column("last_attempt_at", DateTime(timezone=True)),
    Column("exported_at", DateTime(timezone=True)),
    ForeignKeyConstraint(
        ["tenant_id", "output_id"], ["drive_outputs.tenant_id", "drive_outputs.id"]
    ),
    ForeignKeyConstraint(["tenant_id", "document_id"], ["documents.tenant_id", "documents.id"]),
)
