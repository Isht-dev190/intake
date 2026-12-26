"""Object keys tied to their row's tenant and hash (migration 0018).

A writer acting for one tenant under RLS can't store a document or artefact whose key names
another tenant's object (or another hash), so the parse driver and the extract worker, which
read the whole bucket, can't be pointed at another tenant's file through a row.
"""

from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError

from intake_api.dbadmin import bootstrap, libpq_dsn, migrate, with_database
from intake_api.schema import artefacts, documents
from intake_api.tenancy import tenant_session
from tests.conftest import TENANT_A, TENANT_B, TEST_DATABASE, Db, SecretUrl, SessionsFor

pytestmark = pytest.mark.anyio


def _digest() -> str:
    return uuid4().hex * 2


async def _store_document(sessions_for: SessionsFor, sha256: str, key: str) -> UUID:
    async with tenant_session(sessions_for("api"), TENANT_A) as session, session.begin():
        row = await session.execute(
            insert(documents)
            .values(
                tenant_id=TENANT_A,
                source="upload",
                filename="r.png",
                content_type="image/png",
                size_bytes=1,
                sha256=sha256,
                object_key=key,
            )
            .returning(documents.c.id)
        )
        return UUID(str(row.scalar_one()))


async def _store_artefact(
    sessions_for: SessionsFor, document_id: UUID, sha256: str, key: str
) -> None:
    async with tenant_session(sessions_for("parse_driver"), TENANT_A) as session, session.begin():
        await session.execute(
            insert(artefacts).values(
                tenant_id=TENANT_A,
                document_id=document_id,
                generation=1,
                kind="parsed_text",
                producer=f"test-{uuid4().hex[:8]}",
                object_key=key,
                sha256=sha256,
                size_bytes=1,
            )
        )


async def test_api_cannot_store_a_document_whose_key_names_another_tenant(
    sessions_for: SessionsFor, admin_sql: psycopg.Connection
) -> None:
    sha = _digest()
    # Tenant B's object, with its hash: the confused-deputy read the check rules out.
    with pytest.raises(IntegrityError, match="documents_object_key_check"):
        await _store_document(sessions_for, sha, f"{TENANT_B}/{sha}")
    # Its own tenant, another hash.
    with pytest.raises(IntegrityError, match="documents_object_key_check"):
        await _store_document(sessions_for, sha, f"{TENANT_A}/{_digest()}")
    # Any other spelling of the right key (blob_key's is the only one).
    with pytest.raises(IntegrityError, match="documents_object_key_check"):
        await _store_document(sessions_for, sha, f"{str(TENANT_A).upper()}/{sha}")
    assert admin_sql.execute(
        "SELECT count(*) FROM documents WHERE sha256 = %s", (sha,)
    ).fetchone() == (0,)
    # The control: the key blob_key builds is accepted.
    await _store_document(sessions_for, sha, f"{TENANT_A}/{sha}")


async def test_parse_driver_cannot_store_an_artefact_whose_key_names_another_tenant(
    sessions_for: SessionsFor,
) -> None:
    doc_sha = _digest()
    document_id = await _store_document(sessions_for, doc_sha, f"{TENANT_A}/{doc_sha}")
    sha = _digest()
    with pytest.raises(IntegrityError, match="artefacts_object_key_check"):
        await _store_artefact(sessions_for, document_id, sha, f"{TENANT_B}/{sha}")
    with pytest.raises(IntegrityError, match="artefacts_object_key_check"):
        await _store_artefact(sessions_for, document_id, sha, f"{TENANT_A}/{doc_sha}")
    await _store_artefact(sessions_for, document_id, sha, f"{TENANT_A}/{sha}")  # the control


def test_migration_0018_stops_on_an_existing_mismatched_key(db: Db) -> None:
    """On a scratch database at 0017, a document and an artefact whose keys aren't
    `{tenant_id}/{sha256}` make the upgrade to 0018 fail with the count per table, leaving the
    database at 0017 with FORCE on and no key check; with the keys fixed the upgrade succeeds."""
    scratch = f"{TEST_DATABASE}_okc"
    admin = SecretUrl(with_database(db.admin, database=scratch))
    migrator = SecretUrl(with_database(db.url("migrator"), database=scratch))
    bootstrap(db.admin, scratch, recreate=True)
    try:
        migrate(migrator, "0017")
        with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:  # a superuser: no RLS
            tenant, other, sha = uuid4(), uuid4(), _digest()
            conn.execute(
                "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, 'okc')",
                (tenant, f"okc-{tenant.hex[:12]}"),
            )
            row = conn.execute(
                "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes,"
                " sha256, object_key) VALUES (%s, 'upload', 'r.png', 'image/png', 1, %s, %s)"
                " RETURNING id",
                (tenant, sha, f"{other}/{sha}"),
            ).fetchone()
            assert row is not None
            conn.execute(
                "INSERT INTO artefacts (tenant_id, document_id, generation, kind, producer,"
                " object_key, sha256, size_bytes) VALUES (%s, %s, 1, 'parsed_text', 't', %s, %s,"
                " 1)",
                (tenant, row[0], f"k/{sha}", sha),
            )
            with pytest.raises(RuntimeError, match=r"documents: 1 row\(s\); artefacts: 1 row\(s\)"):
                migrate(migrator, "0018")
            version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
            assert version == ("0017",)
            checks = conn.execute(
                "SELECT count(*) FROM pg_constraint WHERE conname LIKE '%%object_key_check'"
            ).fetchone()
            assert checks == (0,)
            forced = conn.execute(
                "SELECT bool_and(relforcerowsecurity) FROM pg_class WHERE relname = ANY(%s)",
                (["documents", "artefacts"],),
            ).fetchone()
            assert forced == (True,)

            for table in ("documents", "artefacts"):
                conn.execute(
                    sql.SQL("UPDATE {} SET object_key = tenant_id::text || '/' || sha256").format(
                        sql.Identifier(table)
                    )
                )
            migrate(migrator, "0018")
            version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
            assert version == ("0018",)
            names = conn.execute(
                "SELECT conrelid::regclass::text FROM pg_constraint"
                " WHERE conname LIKE '%%object_key_check' ORDER BY 1"
            ).fetchall()
            assert names == [("artefacts",), ("documents",)]
            forced = conn.execute(
                "SELECT bool_and(relforcerowsecurity) FROM pg_class WHERE relname = ANY(%s)",
                (["documents", "artefacts"],),
            ).fetchone()
            assert forced == (True,)
    finally:
        with psycopg.connect(libpq_dsn(db.admin), autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(scratch))
            )
