"""The recorded-mode export (S8.1, `scripts/export_recorded.py`; ADR 0023, proposed): it reads one
tenant through the API, refuses the whole export unless every document is a file of the fetched
dataset (by sha256 and filename), strips what the showcase must not publish, and writes a
snapshot that matches its schema. The web app's committed test fixture must match it too."""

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

from intake_api.apikeys import create_key, generate_key
from intake_api.dbadmin import libpq_dsn
from intake_api.tenancy import LOCAL_DEV_TENANT_ID, PUBLIC_SAMPLES_TENANT_ID
from tests.conftest import ClientFor, Db, SecretUrl, api_settings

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


@pytest.fixture
def migrator(db: Db) -> str:
    return SecretUrl(libpq_dsn(db.url("migrator")))  # its repr hides the password


def _options(tenant: UUID, **overrides: Any) -> Any:
    return replace(
        export.Options(
            tenant=tenant,
            confirm_public=True,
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


async def test_the_export_strips_urls_and_reasons_and_matches_the_schema(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection, migrator: str
) -> None:
    tenant = new_tenant()
    dataset = _document(admin_sql, tenant, DATASET_NAME, "delivered")
    rejected = _document(admin_sql, tenant, REJECTED_NAME, "rejected", REJECTION)
    run, call = _extracted(admin_sql, tenant, dataset)
    _delivered(admin_sql, tenant, dataset)
    key, _ = create_key(migrator, tenant, "export test")

    async with client_for(api_settings(dev_tenant_id=None)) as client:
        snapshot = await export.export_snapshot(client, _options(tenant, api_key=key))

    text = json.dumps(snapshot)
    for leaked in (PRIVATE_NAME, HOOK_URL, "hooks.example", REJECTION, key):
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
@pytest.mark.usefixtures("anyio_backend")
async def test_one_document_that_is_not_a_dataset_file_refuses_the_whole_export(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    migrator: str,
    filename: str,
    digest: str | None,
) -> None:
    """Review of 2026-12-25 (High): a document that isn't a file of the fetched dataset is never
    renamed and published; the whole export is refused, naming only document ids."""
    tenant = new_tenant()
    _document(admin_sql, tenant, DATASET_NAME, "accepted", sha256=DATASET_SHA[DATASET_NAME])
    private = _document(admin_sql, tenant, filename, "delivered", sha256=digest)
    _extracted(admin_sql, tenant, private)
    key, _ = create_key(migrator, tenant)
    async with client_for(api_settings(dev_tenant_id=None)) as client:
        with pytest.raises(export.ExportRefusedError, match="not files of the fetched") as err:
            await export.export_snapshot(client, _options(tenant, api_key=key))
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


async def test_a_tenant_over_the_cap_is_refused_not_cut_short(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection, migrator: str
) -> None:
    tenant = new_tenant()
    for n in range(3):
        _document(admin_sql, tenant, f"cord-v2-test-000{n}.png", "received")
    key, _ = create_key(migrator, tenant)
    async with client_for(api_settings(dev_tenant_id=None)) as client:
        with pytest.raises(export.ExportRefusedError, match="more than 2 documents"):
            await export.export_snapshot(client, _options(tenant, api_key=key, max_documents=2))


def test_the_public_data_guard_refuses_before_any_request() -> None:
    tenant = uuid4()
    own_key = generate_key(tenant)
    plain_http = "http://intake.example"
    refused = [
        (_options(tenant, api_key=own_key, registry_run_ids=()), "--registry-run-id"),
        (_options(tenant, api_key=own_key, confirm_public=False), "i-confirm-this-data-is-public"),
        (_options(PUBLIC_SAMPLES_TENANT_ID), "never acts for public-samples"),
        (_options(tenant, api_key=generate_key(uuid4())), "belongs to another tenant"),
        (_options(tenant, api_key="intk_nonsense"), "not an Intake API key"),
        (_options(tenant, api_key=own_key, api_url=plain_http), "https or to loopback"),
        (_options(tenant), "must name it"),
        (_options(LOCAL_DEV_TENANT_ID), "allow-local-dev-tenant"),
    ]
    for opts, why in refused:
        with pytest.raises(export.ExportRefusedError, match=why):
            export.check_tenant(opts)
    # Allowed: the key's own tenant, confirmed; the dev tenant only when asked for by name.
    export.check_tenant(_options(tenant, api_key=own_key))
    export.check_tenant(_options(tenant, api_key=own_key, api_url="https://intake.example"))
    export.check_tenant(_options(LOCAL_DEV_TENANT_ID, allow_local_dev_tenant=True))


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
