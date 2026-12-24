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
    Integer,
    MetaData,
    Numeric,
    Table,
    Text,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB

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
    Column("thinking", Boolean, nullable=False),
    Column("prompt_hash", Text, nullable=False),
    Column("schema_version", Text, nullable=False),
    Column("pipeline_version", Text, nullable=False),
    Column("parse_artefact_id", Uuid),
    Column("max_output_tokens", Integer),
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
)
