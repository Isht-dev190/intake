"""The recorded-mode export (S8.1, `scripts/export_recorded.py`; ADR 0023): it reads the
public-samples tenant through the API's read routes, run in-process as the `exporter` database
role (migration 0026, follow-up 123), refuses the whole export unless every document is a public
sample and a file of the fetched dataset (by sha256 and filename), strips what the showcase must
not publish, and writes a snapshot that matches its schema. The web app's committed test fixture
must match it too.

The rows are seeded into public-samples as the admin; each test first clears that tenant's rows
(`clean_public_samples`), since other tests' imports land there too."""

import hashlib
import importlib.util
import json
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest

from intake_api.apikeys import generate_key
from intake_api.dbadmin import libpq_dsn
from intake_api.devsetup import credentials_dir
from intake_api.settings import Settings
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID
from tests.conftest import Db, SessionsFor

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "export_recorded.py"
FIXTURE = REPO / "apps" / "web" / "fixtures" / "showcase-test-snapshot.json"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("export_recorded", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["export_recorded"] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


export = _load()

NewTenant = Callable[[], UUID]
PRIVATE_NAME = "Jane Doe - pharmacy receipt.pdf"
DATASET_NAME = "cord-v2-test-0007.png"
REJECTED_NAME = "cord-v2-test-0011.png"
# Stand-ins for the fetched dataset's files: name -> sha256 of its bytes.
DATASET_SHA = {
    name: hashlib.sha256(name.encode()).hexdigest()
    for name in (DATASET_NAME, REJECTED_NAME, "cord-v2-dev-0001.png")
}
MANIFEST = {sha: name for name, sha in DATASET_SHA.items()}
HOOK_URL = "https://hooks.example.test/private-path-7f3a"
REJECTION = "reviewer note: wrong shop, ask Jane"


PUBLIC = PUBLIC_SAMPLES_TENANT_ID


def exporter_settings(db: Db, role: str = "exporter") -> Settings:
    """The settings `exporter_client` loads, pointed at the test database."""
    return Settings(_secrets_dir=credentials_dir(role), database_url=db.url(role))


@pytest.fixture
def clean_public_samples(admin_sql: psycopg.Connection) -> None:
    """Delete every public-samples row (other tests import there too), foreign keys and
    triggers off for this admin session only (`session_replication_role`)."""
    tables = [
        r[0]
        for r in admin_sql.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid"
            " WHERE a.attname = 'tenant_id' AND c.relkind = 'r'"
            " AND c.relnamespace = 'public'::regnamespace"
        ).fetchall()
    ]
    admin_sql.execute("SET session_replication_role = replica")
    try:
        for table in tables:
            admin_sql.execute(
                psycopg.sql.SQL("DELETE FROM {} WHERE tenant_id = %s").format(
                    psycopg.sql.Identifier(table)
                ),
                (PUBLIC,),
            )
    finally:
        admin_sql.execute("SET session_replication_role = DEFAULT")


def _options(**overrides: Any) -> Any:
    return replace(
        export.Options(
            commit="0" * 40,
            tree_dirty=False,
            exported_at=datetime(2026, 12, 25, 12, 0, tzinfo=UTC),
            registry_run_ids=("parse-soak-20261224-103349",),
            dataset_files=MANIFEST,
        ),
        **overrides,
    )


def _one(sql: psycopg.Connection, query: str, params: Any) -> UUID:
    row = sql.execute(query, params).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def _document(
    sql: psycopg.Connection,
    tenant: UUID,
    name: str,
    position: str,
    reason: str | None = None,
    sha256: str | None = None,
) -> UUID:
    """A document; a dataset name gets that dataset file's sha256 unless `sha256` is given."""
    sha = sha256 or DATASET_SHA.get(name) or uuid4().hex * 2
    return _one(
        sql,
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key, position, rejected_reason) VALUES (%s, 'upload', %s, 'image/png', 10, %s,"
        " %s, %s, %s) RETURNING id",
        (tenant, name, sha, f"{tenant}/{sha}", position, reason),
    )


def _extracted(sql: psycopg.Connection, tenant: UUID, doc: UUID) -> tuple[UUID, UUID]:
    """A succeeded extract run with a valid extraction, and a succeeded validate run on it."""
    run = _one(
        sql,
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt, outcome,"
        " finished_at) VALUES (%s, %s, 1, 'extract', 1, 'succeeded', now()) RETURNING id",
        (tenant, doc),
    )
    call = _one(
        sql,
        "INSERT INTO extraction_runs (tenant_id, document_id, generation, stage_run_id, provider,"
        " model_requested, model_served, input_mode, thinking, prompt_hash, schema_version,"
        " pipeline_version, output, outcome, cost_usd) VALUES (%s, %s, 1, %s, 'fake',"
        " 'fake-model:1', 'fake-model:1', 'text', false, %s, 'receipt-v1', 'test', %s, 'valid', 0)"
        " RETURNING id",
        (tenant, doc, run, "a" * 64, json.dumps({"total": "12.50", "line_items": []})),
    )
    check = _one(
        sql,
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt, outcome,"
        " finished_at) VALUES (%s, %s, 1, 'validate', 1, 'succeeded', now()) RETURNING id",
        (tenant, doc),
    )
    verdict = {
        "version": "rules-test",
        "decision": "accepted",
        "fields": {"total": "trusted"},
        "rules": [],
    }
    sql.execute(
        "INSERT INTO validation_results (tenant_id, document_id, generation, stage_run_id,"
        " extraction_run_id, rules_version, decision, verdict)"
        " VALUES (%s, %s, 1, %s, %s, 'rules-test', 'accepted', %s)",
        (tenant, doc, check, call, json.dumps(verdict)),
    )
    return run, call


def _delivered(sql: psycopg.Connection, tenant: UUID, doc: UUID) -> None:
    endpoint = _one(
        sql,
        "INSERT INTO webhook_endpoints (tenant_id, url) VALUES (%s, %s) RETURNING id",
        (tenant, HOOK_URL),
    )
    sql.execute(
        "INSERT INTO deliveries (tenant_id, document_id, generation, endpoint_id, event_id,"
        " event_type, body, status, attempts, last_status_code, delivered_at, last_attempt_at)"
        " VALUES (%s, %s, 1, %s, %s, 'document.accepted', %s, 'delivered', 1, 200, now(), now())",
        (tenant, doc, endpoint, f"evt_{uuid4().hex}", json.dumps({"secret_body": PRIVATE_NAME})),
    )


@pytest.mark.usefixtures("clean_public_samples")
async def test_the_export_strips_urls_and_reasons_and_matches_the_schema(
    db: Db, new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    dataset = _document(admin_sql, PUBLIC, DATASET_NAME, "delivered")
    rejected = _document(admin_sql, PUBLIC, REJECTED_NAME, "rejected", REJECTION)
    run, call = _extracted(admin_sql, PUBLIC, dataset)
    _delivered(admin_sql, PUBLIC, dataset)
    # Another tenant's document, a dataset file too: never read (the exporter's policy).
    other = new_tenant()
    _document(admin_sql, other, "cord-v2-dev-0001.png", "delivered")

    async with export.exporter_client(exporter_settings(db)) as client:
        snapshot = await export.export_snapshot(client, _options())

    text = json.dumps(snapshot)
    for leaked in (PRIVATE_NAME, HOOK_URL, "hooks.example", REJECTION, str(other)):
        assert leaked not in text, leaked
    names = {d["id"]: d["filename"] for d in snapshot["documents"]}
    assert names == {str(dataset): DATASET_NAME, str(rejected): REJECTED_NAME}
    assert snapshot["stripped"]["rejected_reasons_dropped"] == 1
    assert "rejected_reason" in snapshot["stripped"]["dropped_fields"]["documents"]
    assert {"endpoint_id", "event_id", "id"} <= set(
        snapshot["stripped"]["dropped_fields"]["deliveries"]
    )

    result = snapshot["results"][str(dataset)]
    assert result["filename"] == DATASET_NAME
    assert result["extraction"]["output"] == {"total": "12.50", "line_items": []}
    assert result["validation"]["decision"] == "accepted"
    assert snapshot["results"][str(rejected)]["extraction"] is None
    [delivery] = snapshot["deliveries"][str(dataset)]
    assert set(delivery) == set(export.DELIVERY_FIELDS)
    assert (delivery["status"], delivery["last_status_code"]) == ("delivered", 200)
    assert snapshot["deliveries"][str(rejected)] == []

    stages = snapshot["runs"]["stages"]
    assert {s["filename"] for s in stages} == {DATASET_NAME}
    assert str(run) in snapshot["related_run_ids"]["stage_runs"]
    assert snapshot["related_run_ids"]["model_calls"] == [str(call)]
    assert snapshot["related_run_ids"]["registry"] == ["parse-soak-20261224-103349"]
    assert snapshot["runs"]["summary"]["window_hours"] == export.SUMMARY_HOURS
    assert snapshot["review"]["exported"] is True and snapshot["review"]["tasks"] == []

    assert (snapshot["schema"], snapshot["schema_version"]) == (export.SCHEMA, 3)
    assert snapshot["snapshot_id"] == "showcase-20261225-120000"
    assert snapshot["source"] == {"commit": "0" * 40, "tree_dirty": False}
    assert snapshot["dataset"] == {
        "filename_pattern": export.DEFAULT_DATASET_ID,
        "manifest_files": 3,
        "manifest_sha256": export.manifest_digest(MANIFEST),
    }
    assert snapshot["exported_at"] == "2026-12-25T12:00:00Z"
    assert snapshot["test_fixture"] is False
    export.validate_snapshot(snapshot)


@pytest.mark.parametrize(
    ("filename", "digest"),
    [
        (PRIVATE_NAME, None),  # not a dataset id
        ("cord-v2-test-0099.png", None),  # a dataset id the client chose; not a dataset file
        (DATASET_NAME, DATASET_SHA["cord-v2-dev-0001.png"]),  # another dataset file's bytes
    ],
    ids=["private-name", "dataset-name-other-bytes", "dataset-bytes-other-name"],
)
# Named here, the anyio plugin keeps the parameters instead of re-making the item per backend.
@pytest.mark.usefixtures("anyio_backend", "clean_public_samples")
async def test_one_document_that_is_not_a_dataset_file_refuses_the_whole_export(
    db: Db,
    admin_sql: psycopg.Connection,
    filename: str,
    digest: str | None,
) -> None:
    """Review of 2026-12-25 (High): a document that isn't a file of the fetched dataset is never
    renamed and published; the whole export is refused, naming only document ids."""
    _document(admin_sql, PUBLIC, DATASET_NAME, "accepted", sha256=DATASET_SHA[DATASET_NAME])
    private = _document(admin_sql, PUBLIC, filename, "delivered", sha256=digest)
    _extracted(admin_sql, PUBLIC, private)
    async with export.exporter_client(exporter_settings(db)) as client:
        with pytest.raises(export.ExportRefusedError, match="not files of the fetched") as err:
            await export.export_snapshot(client, _options())
    assert str(private) in str(err.value)
    assert filename not in str(err.value)


def test_no_dataset_manifest_refuses_every_export(tmp_path: Path) -> None:
    doc = {"id": str(uuid4()), "filename": DATASET_NAME, "sha256": DATASET_SHA[DATASET_NAME]}
    pattern = export.re.compile(export.DEFAULT_DATASET_ID)
    with pytest.raises(export.ExportRefusedError, match="no dataset files"):
        export.check_dataset_documents([doc], {}, pattern)
    assert export.dataset_manifest(tmp_path) == {}
    images = tmp_path / "test" / "images"
    images.mkdir(parents=True)
    (images / DATASET_NAME).write_bytes(DATASET_NAME.encode())
    assert export.dataset_manifest(tmp_path) == {DATASET_SHA[DATASET_NAME]: DATASET_NAME}
    export.check_dataset_documents([doc], export.dataset_manifest(tmp_path), pattern)


@pytest.mark.usefixtures("clean_public_samples")
async def test_a_tenant_over_the_cap_is_refused_not_cut_short(
    db: Db, admin_sql: psycopg.Connection
) -> None:
    for n in range(3):
        _document(admin_sql, PUBLIC, f"cord-v2-test-000{n}.png", "received")
    async with export.exporter_client(exporter_settings(db)) as client:
        with pytest.raises(export.ExportRefusedError, match="more than 2 documents"):
            await export.export_snapshot(client, _options(max_documents=2))


def test_the_registry_guard_refuses_before_any_request() -> None:
    with pytest.raises(export.ExportRefusedError, match="--registry-run-id"):
        export.check_options(_options(registry_run_ids=()))
    export.check_options(_options())


def test_a_document_that_is_not_a_public_sample_refuses_the_whole_export() -> None:
    docs = [
        {"id": str(uuid4()), "is_public_sample": True},
        {"id": str(uuid4()), "is_public_sample": False},
    ]
    with pytest.raises(export.ExportRefusedError, match="not public samples"):
        export.check_public_samples(docs)
    export.check_public_samples(docs[:1])


async def test_the_exporter_client_reads_as_the_exporter_role_only(db: Db) -> None:
    """Negative: another login (here `api`, or `importer`, which could write public samples) is
    refused before any request, and the client refuses every method but GET."""
    for role in ("api", "importer"):
        with pytest.raises(export.ExportRefusedError, match="exporter"):
            async with export.exporter_client(exporter_settings(db, role)):
                pass
    async with export.exporter_client(exporter_settings(db)) as client:
        who = await client.get("/whoami")
        assert who.json()["tenant_id"] == str(PUBLIC)
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            with pytest.raises(export.ExportRefusedError, match="only reads"):
                await client.request(method, "/documents")


@pytest.mark.usefixtures("clean_public_samples")
async def test_the_exporter_role_cannot_write_even_through_a_route(
    db: Db, admin_sql: psycopg.Connection
) -> None:
    """Below the GET-only transport: the `exporter` login itself can't change a row, so a write
    route reached some other way fails in the database."""
    doc = _document(admin_sql, PUBLIC, DATASET_NAME, "accepted")
    with psycopg.connect(libpq_dsn(db.url("exporter"))) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(PUBLIC),))
        seen = conn.execute("SELECT count(*) FROM documents WHERE id = %s", (doc,)).fetchone()
        assert seen == (1,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE documents SET position = 'rejected' WHERE id = %s", (doc,))


def _minimal() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return data


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda s: s.update(schema_version=1), "schema_version"),
        (lambda s: s.update(extra=1), "snapshot: keys"),
        (lambda s: s["documents"][0].update(filename="Jane Doe.pdf"), "filename"),
        (lambda s: s["documents"][0].update(filename="document-fa000003"), "filename"),
        (lambda s: s["documents"][0].update(sha256="x"), "sha256"),
        # The fixture's synthetic names, registry-free numbers and id only with test_fixture.
        (lambda s: s.update(test_fixture=False), "snapshot_id"),
        (lambda s: s.update(test_fixture=False, snapshot_id="showcase-20261225-000000"), "files"),
        (lambda s: s.update(snapshot_id="showcase-20261225-000000"), "snapshot_id"),
        (lambda s: s["stripped"].update(filenames_replaced=0), "stripped"),
        (lambda s: s["documents"][0].update(rejected_reason="x"), "keys"),
        (lambda s: s["runs"]["summary"].update(tenant_id="x"), "keys"),
        (
            lambda s: s["results"][s["documents"][-1]["id"]]["validation"].update(email="a@b"),
            "keys",
        ),
        (lambda s: s.update(data_notice=generate_key(uuid4())), "credential"),
        (lambda s: s["results"].popitem(), "one per document"),
    ],
)
def test_the_schema_check_refuses_a_bad_snapshot(
    change: Callable[[dict[str, Any]], Any], message: str
) -> None:
    snapshot = _minimal()
    export.validate_snapshot(snapshot)
    change(snapshot)
    with pytest.raises(export.SnapshotError, match=message):
        export.validate_snapshot(snapshot)


def test_the_web_fixture_is_a_valid_snapshot_marked_as_a_test_fixture() -> None:
    snapshot = _minimal()
    export.validate_snapshot(snapshot)
    assert snapshot["test_fixture"] is True
    assert snapshot["snapshot_id"] == export.FIXTURE_SNAPSHOT_ID
    assert "synthetic" in snapshot["data_notice"].lower()
    assert snapshot["related_run_ids"]["registry"] == []


def test_an_exported_snapshot_needs_its_registry_runs_and_checked_dataset_files() -> None:
    """Review of 2026-12-25 (Medium): a snapshot that isn't the test fixture names at least one
    registry run, and its dataset check covered at least one file; only the fixture may have
    neither."""
    snapshot = _minimal()
    for doc in snapshot["documents"]:
        doc["filename"] = doc["filename"].replace("synthetic-fixture", "cord-v2-test")
    snapshot.update(test_fixture=False, snapshot_id="showcase-20261225-000000")
    snapshot["dataset"]["manifest_files"] = 3
    with pytest.raises(export.SnapshotError, match="registry"):
        export.validate_snapshot(snapshot)
    snapshot["related_run_ids"]["registry"] = ["parse-soak-20261224-103349"]
    export.validate_snapshot(snapshot)


async def test_the_database_itself_must_say_the_session_is_the_exporter_role(
    sessions_for: SessionsFor,
) -> None:
    """Review of wave 11: independent of the URL's username and of the tenant override (which
    `/whoami` only echoes), the database is asked who the session is. Negative: `api` and
    `importer` sessions are refused; `exporter` passes."""
    for role in ("api", "importer"):
        with pytest.raises(export.ExportRefusedError, match="not the 'exporter' role"):
            await export.check_database_login(sessions_for(role))
    await export.check_database_login(sessions_for("exporter"))


def test_a_reparsed_file_is_exported_once_as_its_newest_document() -> None:
    """Review of wave 11 (follow-up 327): each re-parse adds a public-samples document of the
    same bytes; the export keeps the newest per file, in the listing's order, so one receipt
    is never listed several times. Different files are all kept."""
    sha_a, sha_b = "a" * 64, "b" * 64
    docs = [
        {"id": "3", "sha256": sha_a, "created_at": "2026-12-27T10:00:00+00:00"},
        {"id": "2", "sha256": sha_b, "created_at": "2026-12-26T10:00:00+00:00"},
        {"id": "1", "sha256": sha_a, "created_at": "2026-12-25T10:00:00+00:00"},
        {"id": "0", "sha256": sha_a, "created_at": "2026-12-26T10:00:00Z"},
    ]
    assert [d["id"] for d in export.newest_per_file(docs)] == ["3", "2"]


# -- the snapshot's own hash (follow-up 127, review of wave 23) ----------------------------------


def test_the_export_writes_the_sha256_of_exactly_the_bytes_it_wrote(tmp_path: Path) -> None:
    snapshot = json.loads(FIXTURE.read_text(encoding="utf-8"))
    out = tmp_path / "snapshots" / "recorded.json"
    digest = export.write_snapshot(snapshot, out)
    assert digest == hashlib.sha256(out.read_bytes()).hexdigest()
    sidecar = export.sidecar_path(out)
    assert sidecar.name == "recorded.json.sha256"
    assert sidecar.read_bytes() == f"{digest}  recorded.json\n".encode()
    assert json.loads(out.read_text(encoding="utf-8")) == snapshot


def test_a_changed_snapshot_no_longer_matches_its_sidecar(tmp_path: Path) -> None:
    snapshot = json.loads(FIXTURE.read_text(encoding="utf-8"))
    out = tmp_path / "recorded.json"
    digest = export.write_snapshot(snapshot, out)
    out.write_bytes(out.read_bytes().replace(b"\n", b"\r\n"))  # e.g. an editor's line endings
    assert hashlib.sha256(out.read_bytes()).hexdigest() != digest
    assert export.sidecar_path(out).read_text(encoding="utf-8").split()[0] == digest
