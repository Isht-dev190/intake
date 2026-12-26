"""Recorded-mode export (S8.1; ADR 0003): one tenant's documents, results, deliveries and runs,
read through the API, stripped to what the static showcase shows, as a versioned JSON snapshot.

The showcase (`pnpm build:showcase` in apps/web) is built from this file, never from the
database or a live API (CLAUDE.md §5: the UI reads state through the API; ADR 0003: the site is
static). See docs/showcase.md.

Which data (ADR 0023, proposed). Only public-dataset documents may be published (PROJECT.md
§2), and that is checked in code, not taken on a person's word: every document's sha256 must be
the hash of a file in the fetched dataset (`dataset_manifest`: the unpacked CORD v2 images under
`evals/data/cord-v2/raw/<revision>/`), and its filename must be that file's name. One document
that fails either check refuses the whole export; nothing is renamed and published.

Which tenant. The dataset's tenant, `public-samples`, can't be read here: the API never acts for
it (migration 0009; API keys and sign-in refuse it too) and no read-only export role exists
(follow-up 123). So the maintainer names a tenant with `--tenant`, confirms with
`--i-confirm-this-data-is-public`, and the export checks the API credential belongs to it:

- with `INTAKE_EXPORT_API_KEY` set (an `intake-keys` key; read from the environment only, never
  a flag, never printed), the key's own tenant must equal `--tenant`;
- without it the API serves its loopback dev tenant, which is refused unless
  `--allow-local-dev-tenant` is passed too: it holds whatever was uploaded while developing.

Either way, before any other read the export asks the API which tenant it acts for
(`GET /whoami`) and refuses unless it is `--tenant`: the API's dev tenant is a setting, so the
local-dev ID alone does not say which tenant answers.

Which numbers. Every snapshot names at least one results-registry run (`--registry-run-id`,
required) and gets its own id (`snapshot_id`, `showcase-<UTC date>-<time>`), which must be a row
of the registry (PROJECT.md §12) before `pnpm build:showcase` builds from it: the durations,
latencies and costs the pages show trace to that row.

What is kept. Every record is copied through an allowlist, so a field the API adds later is
dropped (and named under `stripped`) until it is added here on purpose. Dropped on purpose: the
rejected reason (reviewer free text), `is_public_sample` (always false through the API), delivery
and endpoint ids and event ids (no webhook URL is ever served by the delivery log). Review tasks
of the exported documents are read with `GET /review/tasks` (read-only; follow-up 125) and their
edits with `GET /review/tasks/{id}`; who claimed, decided or edited them (reviewer identities),
when a task was claimed, and a rejection's reason (reviewer free text) are dropped.

    cd apps/api
    INTAKE_EXPORT_API_KEY=... uv run --no-sync python ../../scripts/export_recorded.py \\
        --tenant <uuid> --i-confirm-this-data-is-public --registry-run-id <run id> \\
        --out ../web/snapshots/recorded.json

The snapshot is checked by `validate_snapshot` before it is written; the web build checks the
schema name and version again, and that the snapshot and its registry runs are in the registry.
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from intake_api.apikeys import parse_key
from intake_api.settings import is_loopback
from intake_api.tenancy import LOCAL_DEV_TENANT_ID, PUBLIC_SAMPLES_TENANT_ID
from intake_evals.cord import RAW_DIR, REVISION

REPO: Final = Path(__file__).resolve().parents[1]

SCHEMA: Final = "intake-recorded-snapshot"
# 3: `review` holds the exported review tasks (follow-up 125).
SCHEMA_VERSION: Final = 3
GENERATOR: Final = "scripts/export_recorded.py"
GENERATOR_VERSION: Final = "3"

KEY_ENV: Final = "INTAKE_EXPORT_API_KEY"
# CORD v2 sample files as `intake_evals.cord.sample_id` names them, with the image suffix.
DEFAULT_DATASET_ID: Final = r"cord-v2-(train|dev|validation|test)-[0-9]{4}\.(png|jpg)"
# The unpacked CORD v2 splits (`scripts/fetch_cord.py`): `<split>/images/<sample id>.<ext>`.
DEFAULT_DATASET_ROOT: Final = RAW_DIR / REVISION
DATASET_SPLITS: Final = ("train", "dev", "test")
# Filenames of the hand-written web fixture: never a dataset's, and allowed only with
# `test_fixture: true`.
FIXTURE_NAME: Final = re.compile(r"synthetic-fixture-[0-9]{4}\.png")
FIXTURE_SNAPSHOT_ID: Final = "showcase-test-fixture"
_SNAPSHOT_ID: Final = re.compile(r"showcase-[0-9]{8}-[0-9]{6}")
_SHA256: Final = re.compile(r"[0-9a-f]{64}")

# API page sizes (documents.py and runs.py allow 1..200) and the export's caps: first values,
# not measured. A tenant over a cap is refused, never cut short (a partial snapshot would
# contradict its own summary).
PAGE: Final = 200
MAX_DOCUMENTS: Final = 500
MAX_RUNS: Final = 20_000
# The longest summary window the API serves (runs.py MAX_WINDOW_HOURS).
SUMMARY_HOURS: Final = 24 * 90
TIMEOUT_S: Final = 10.0

DOCUMENT_FIELDS: Final = (
    "id",
    "source",
    "filename",
    "content_type",
    "size_bytes",
    "sha256",
    "position",
    "stage_status",
    "failed_stage",
    "generation",
    "status_label",
    "created_at",
    "updated_at",
    "waiting_reason",
    "waiting_since",
    "resumes_after",
)
RESULT_FIELDS: Final = (
    "document_id",
    "filename",
    "generation",
    "position",
    "stage_status",
    "failed_stage",
    "waiting_reason",
    "waiting_since",
    "resumes_after",
    "extraction",
    "validation",
)
EXTRACTION_FIELDS: Final = (
    "id",
    "provider",
    "model_served",
    "input_mode",
    "repair_attempts",
    "created_at",
    "output",
)
VALIDATION_FIELDS: Final = ("decision", "rules_version", "created_at", "verdict")
DELIVERY_FIELDS: Final = (
    "generation",
    "event_type",
    "status",
    "attempts",
    "last_status_code",
    "last_error_class",
    "created_at",
    "last_attempt_at",
    "delivered_at",
)
# Review tasks: what happened in review, never who did it (claimed_by, claimed_at, decided_by,
# reason and each edit's editor are dropped). `edits` is replaced by the task's edit log.
TASK_FIELDS: Final = (
    "id",
    "document_id",
    "generation",
    "status",
    "decided_at",
    "created_at",
    "updated_at",
    "corrected",
)
EDIT_FIELDS: Final = ("field_path", "old_value", "new_value", "created_at")
STAGE_RUN_FIELDS: Final = (
    "id",
    "document_id",
    "filename",
    "generation",
    "stage",
    "attempt",
    "outcome",
    "error_class",
    "started_at",
    "finished_at",
    "duration_ms",
)
MODEL_CALL_FIELDS: Final = (
    "id",
    "document_id",
    "generation",
    "stage_run_id",
    "provider",
    "model_requested",
    "model_served",
    "model_digest",
    "input_mode",
    "thinking",
    "prompt_hash",
    "schema_version",
    "pipeline_version",
    "max_output_tokens",
    "finish_reason",
    "input_truncated",
    "outcome",
    "repair_attempts",
    "error_class",
    "input_tokens",
    "output_tokens",
    "latency_ms",
    "cost_usd",
    "created_at",
)
SUMMARY_FIELDS: Final = (
    "window_hours",
    "window_start",
    "window_end",
    "counts",
    "durations",
    "models",
)

TOP_LEVEL: Final = (
    "schema",
    "schema_version",
    "snapshot_id",
    "generator",
    "source",
    "dataset",
    "exported_at",
    "test_fixture",
    "data_notice",
    "related_run_ids",
    "documents",
    "results",
    "deliveries",
    "runs",
    "review",
    "stripped",
)
# Keys that must never appear anywhere outside a document's own receipt and verdict.
FORBIDDEN_KEYS: Final = frozenset(
    {
        "url",
        "endpoint_id",
        "event_id",
        "body",
        "secret",
        "token",
        "email",
        "reviewer",
        "claimed_by",
        "decided_by",
        "editor",
        "rejected_reason",
        "is_public_sample",
        "tenant_id",
        "object_key",
    }
)
# Credential shapes (apikeys.py `_KEY`, sessions.py token): none may appear anywhere.
_CREDENTIAL: Final = re.compile(r"intk_[a-z2-7]{26}_|ises_[a-z2-7]{26}_")
_RUN_ID: Final = re.compile(r"[a-z0-9][a-z0-9-]{2,99}")
_SHA: Final = re.compile(r"[0-9a-f]{7,40}|unknown")

DATA_NOTICE: Final = (
    "Only public-dataset documents may be exported: the exporter checked that every document is "
    "a file of the fetched dataset, by its sha256 and its filename, and refuses the whole export "
    "otherwise."
)
REVIEW_NOTICE: Final = (
    "Review tasks of the exported documents and their field edits. Who claimed, decided or "
    "edited a task, and a rejection's reason, are not exported."
)


class ExportRefusedError(Exception):
    """The export would publish data it may not: nothing is written."""


class SnapshotError(ValueError):
    """A snapshot doesn't match the schema."""


@dataclass(frozen=True)
class Options:
    tenant: UUID
    confirm_public: bool
    commit: str
    tree_dirty: bool
    exported_at: datetime
    # sha256 -> filename of every file in the fetched dataset (`dataset_manifest`).
    dataset_files: Mapping[str, str] = field(default_factory=dict)
    api_key: str | None = None
    allow_local_dev_tenant: bool = False
    dataset_id_pattern: str = DEFAULT_DATASET_ID
    registry_run_ids: tuple[str, ...] = ()
    max_documents: int = MAX_DOCUMENTS
    max_runs: int = MAX_RUNS
    api_url: str = "http://127.0.0.1:8000"


@dataclass
class _Stripped:
    rejected_reasons_dropped: int = 0
    dropped_fields: dict[str, set[str]] = field(default_factory=dict)

    def note(self, kind: str, record: Mapping[str, Any], kept: Iterable[str]) -> None:
        extra = set(record) - set(kept)
        if extra:
            self.dropped_fields.setdefault(kind, set()).update(extra)

    def as_json(self) -> dict[str, Any]:
        return {
            "rejected_reasons_dropped": self.rejected_reasons_dropped,
            "dropped_fields": {k: sorted(v) for k, v in sorted(self.dropped_fields.items())},
        }


# -- the public-data guard --------------------------------------------------------------------


def dataset_manifest(root: Path = DEFAULT_DATASET_ROOT) -> dict[str, str]:
    """sha256 -> filename of every unpacked dataset file under `root` (`<split>/images/*`). The
    images come from the parquet files `scripts/fetch_cord.py` checked against the committed
    manifest. Missing splits are skipped: an empty result refuses every export."""
    files: dict[str, str] = {}
    for split in DATASET_SPLITS:
        images = root / split / "images"
        if not images.is_dir():
            continue
        for path in sorted(images.iterdir()):
            if path.is_file():
                files[hashlib.sha256(path.read_bytes()).hexdigest()] = path.name
    return files


def manifest_digest(files: Mapping[str, str]) -> str:
    """One hash naming the manifest an export was checked against (recorded in the snapshot)."""
    lines = "".join(f"{sha}  {name}\n" for sha, name in sorted(files.items()))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def check_dataset_documents(
    docs: Iterable[Mapping[str, Any]], files: Mapping[str, str], pattern: re.Pattern[str]
) -> None:
    """Refuse the whole export unless every document is a dataset file: its filename a dataset
    id and its sha256 that file's hash (a filename is client-chosen; the hash is not). The
    refusal names document ids only, never a filename."""
    if not files:
        raise ExportRefusedError(
            "refused: no dataset files to check against (fetch CORD v2 first with "
            "scripts/fetch_cord.py, or pass --dataset-root)"
        )
    bad = [
        str(d["id"])
        for d in docs
        if not (
            isinstance(d.get("filename"), str)
            and pattern.fullmatch(d["filename"])
            and files.get(str(d.get("sha256"))) == d["filename"]
        )
    ]
    if bad:
        shown = ", ".join(bad[:5]) + (f" and {len(bad) - 5} more" if len(bad) > 5 else "")
        raise ExportRefusedError(
            f"refused: {len(bad)} document(s) are not files of the fetched dataset (filename or "
            f"sha256 does not match): {shown}. Nothing was written; export a tenant that holds "
            "only dataset files"
        )


def check_tenant(opts: Options) -> None:
    """Refuse unless the maintainer confirmed the data is public, a registry run is named and the
    credential's tenant is the one named. Runs before any request."""
    if not opts.registry_run_ids:
        raise ExportRefusedError(
            "refused: pass --registry-run-id with the results-registry run(s) these documents "
            "relate to (PROJECT.md §12); the snapshot's numbers must trace to the registry"
        )
    if not opts.confirm_public:
        raise ExportRefusedError(
            "refused: pass --i-confirm-this-data-is-public to confirm the tenant holds only "
            "public-dataset documents (PROJECT.md §2); see docs/showcase.md"
        )
    if opts.tenant == PUBLIC_SAMPLES_TENANT_ID:
        raise ExportRefusedError(
            "refused: the API never acts for public-samples (migration 0009) and there is no "
            "read-only export role; export from a tenant holding only public-dataset documents"
        )
    if opts.api_key is not None:
        parsed = parse_key(opts.api_key)
        if parsed is None:
            raise ExportRefusedError(f"refused: {KEY_ENV} is not an Intake API key")
        if parsed.tenant_id != opts.tenant:
            raise ExportRefusedError(f"refused: the key in {KEY_ENV} belongs to another tenant")
        url = urlsplit(opts.api_url)
        if url.scheme != "https" and not is_loopback(url.hostname or ""):
            raise ExportRefusedError("refused: an API key is only sent over https or to loopback")
        return
    if opts.tenant != LOCAL_DEV_TENANT_ID:
        raise ExportRefusedError(
            f"refused: without {KEY_ENV} the API serves its loopback dev tenant, so --tenant "
            "must name it; set the key of the tenant you mean instead"
        )
    if not opts.allow_local_dev_tenant:
        raise ExportRefusedError(
            "refused: the local-dev tenant holds whatever was uploaded while developing; pass "
            "--allow-local-dev-tenant only if every document in it is from a public dataset"
        )


# -- stripping --------------------------------------------------------------------------------


def _pick(record: Mapping[str, Any], fields: Iterable[str]) -> dict[str, Any]:
    return {f: record.get(f) for f in fields}


def strip_document(doc: Mapping[str, Any], name: str, out: _Stripped) -> dict[str, Any]:
    out.note("documents", doc, DOCUMENT_FIELDS)
    if doc.get("rejected_reason"):
        out.rejected_reasons_dropped += 1
    return {**_pick(doc, DOCUMENT_FIELDS), "filename": name}


def strip_result(result: Mapping[str, Any], name: str, out: _Stripped) -> dict[str, Any]:
    out.note("results", result, RESULT_FIELDS)
    kept = {**_pick(result, RESULT_FIELDS), "filename": name}
    if isinstance(result.get("extraction"), Mapping):
        out.note("extraction", result["extraction"], EXTRACTION_FIELDS)
        kept["extraction"] = _pick(result["extraction"], EXTRACTION_FIELDS)
    if isinstance(result.get("validation"), Mapping):
        out.note("validation", result["validation"], VALIDATION_FIELDS)
        kept["validation"] = _pick(result["validation"], VALIDATION_FIELDS)
    return kept


def strip_task(
    task: Mapping[str, Any], edits: Iterable[Mapping[str, Any]], out: _Stripped
) -> dict[str, Any]:
    out.note("review_tasks", task, TASK_FIELDS)
    kept = []
    for edit in edits:
        out.note("review_edits", edit, EDIT_FIELDS)
        kept.append(_pick(edit, EDIT_FIELDS))
    return {**_pick(task, TASK_FIELDS), "edits": kept}


def strip_delivery(delivery: Mapping[str, Any], out: _Stripped) -> dict[str, Any]:
    out.note("deliveries", delivery, DELIVERY_FIELDS)
    return _pick(delivery, DELIVERY_FIELDS)


def strip_stage_run(
    run: Mapping[str, Any], names: Mapping[str, str], out: _Stripped
) -> dict[str, Any]:
    out.note("stage_runs", run, STAGE_RUN_FIELDS)
    return {**_pick(run, STAGE_RUN_FIELDS), "filename": names[run["document_id"]]}


def strip_model_call(call: Mapping[str, Any], out: _Stripped) -> dict[str, Any]:
    out.note("model_calls", call, MODEL_CALL_FIELDS)
    return _pick(call, MODEL_CALL_FIELDS)


# -- reads --------------------------------------------------------------------------------------


async def _get(
    client: httpx.AsyncClient, path: str, headers: Mapping[str, str], **params: Any
) -> Any:
    response = await client.get(path, params=params, headers=headers)
    if response.status_code != 200:
        # The status and path only: the body may echo request data.
        raise RuntimeError(f"the API answered {response.status_code} for GET {path}")
    return response.json()


async def _pages(
    client: httpx.AsyncClient, path: str, headers: Mapping[str, str], cap: int, what: str
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    params: dict[str, Any] = {"limit": PAGE}
    while True:
        body = await _get(client, path, headers, **params)
        items += body["items"]
        if len(items) > cap:
            raise ExportRefusedError(
                f"refused: the tenant has more than {cap} {what}; raise the cap rather than "
                "publish a partial snapshot"
            )
        if body["next_before"] is None:
            return items
        params["before"] = body["next_before"]


async def export_snapshot(client: httpx.AsyncClient, opts: Options) -> dict[str, Any]:
    """Read the tenant through the API and return the stripped, checked snapshot."""
    check_tenant(opts)
    headers = {"accept": "application/json"}
    if opts.api_key is not None:
        headers["authorization"] = f"Bearer {opts.api_key}"
    pattern = re.compile(opts.dataset_id_pattern)
    out = _Stripped()

    # Before any other read: the API must act for the tenant named (follow-up 128). Without a
    # key it serves its configured dev tenant, which need not be the local-dev one.
    served = UUID((await _get(client, "/whoami", headers))["tenant_id"])
    if served != opts.tenant:
        raise ExportRefusedError(
            "refused: the API acts for another tenant than --tenant; check the API's dev "
            "tenant setting or the key"
        )

    docs = await _pages(client, "/documents", headers, opts.max_documents, "documents")
    check_dataset_documents(docs, opts.dataset_files, pattern)
    names = {d["id"]: d["filename"] for d in docs}
    documents = [strip_document(d, names[d["id"]], out) for d in docs]

    results: dict[str, Any] = {}
    deliveries: dict[str, Any] = {}
    for doc in docs:
        doc_id = doc["id"]
        result = await _get(client, f"/documents/{doc_id}/result", headers)
        results[doc_id] = strip_result(result, names[doc_id], out)
        log = await _get(client, f"/documents/{doc_id}/deliveries", headers)
        deliveries[doc_id] = [strip_delivery(d, out) for d in log]

    stage_runs = await _pages(client, "/runs/stages", headers, opts.max_runs, "stage runs")
    model_calls = await _pages(client, "/runs/models", headers, opts.max_runs, "model calls")
    # Documents listed before the runs were read: a run of a document uploaded in between is
    # left out (that document was never checked against the dataset).
    stages = [strip_stage_run(r, names, out) for r in stage_runs if r["document_id"] in names]
    models = [strip_model_call(c, out) for c in model_calls if c["document_id"] in names]
    summary = await _get(client, "/runs/summary", headers, hours=SUMMARY_HOURS)
    out.note("summary", summary, SUMMARY_FIELDS)
    review_tasks = await _pages(client, "/review/tasks", headers, opts.max_runs, "review tasks")
    tasks = []
    for task in review_tasks:
        if task["document_id"] not in names:  # a document uploaded after the list was read
            continue
        detail = (
            await _get(client, f"/review/tasks/{task['id']}", headers) if task["edits"] else None
        )
        tasks.append(strip_task(task, detail["edits"] if detail else [], out))

    exported_at = opts.exported_at.astimezone(UTC)
    snapshot = {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": exported_at.strftime("showcase-%Y%m%d-%H%M%S"),
        "generator": {"name": GENERATOR, "version": GENERATOR_VERSION},
        "source": {"commit": opts.commit, "tree_dirty": opts.tree_dirty},
        "dataset": {
            "filename_pattern": opts.dataset_id_pattern,
            "manifest_files": len(opts.dataset_files),
            "manifest_sha256": manifest_digest(opts.dataset_files),
        },
        "exported_at": exported_at.isoformat().replace("+00:00", "Z"),
        "test_fixture": False,
        "data_notice": DATA_NOTICE,
        "related_run_ids": {
            "registry": list(opts.registry_run_ids),
            "stage_runs": [r["id"] for r in stages],
            "model_calls": [c["id"] for c in models],
        },
        "documents": documents,
        "results": results,
        "deliveries": deliveries,
        "runs": {"summary": _pick(summary, SUMMARY_FIELDS), "stages": stages, "models": models},
        "review": {"exported": True, "reason": REVIEW_NOTICE, "tasks": tasks},
        "stripped": out.as_json(),
    }
    validate_snapshot(snapshot, dataset_id_pattern=opts.dataset_id_pattern)
    return snapshot


# -- the schema -----------------------------------------------------------------------------------


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise SnapshotError(message)


def _keys(record: Any, fields: Iterable[str], where: str) -> None:
    _require(isinstance(record, dict), f"{where}: not an object")
    _require(set(record) == set(fields), f"{where}: keys {sorted(set(record) ^ set(fields))}")


def _scan(node: Any, where: str) -> None:
    """No forbidden key outside a receipt (`output`), a verdict or a review edit's values, which
    are document data."""
    if isinstance(node, dict):
        for key, value in node.items():
            _require(key not in FORBIDDEN_KEYS, f"{where}.{key}: a stripped field is present")
            if key not in ("output", "verdict", "old_value", "new_value"):
                _scan(value, f"{where}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            _scan(value, f"{where}[{i}]")


def validate_snapshot(data: Any, dataset_id_pattern: str = DEFAULT_DATASET_ID) -> None:
    """Raise SnapshotError unless `data` is a v1 snapshot with nothing stripped left in it."""
    _keys(data, TOP_LEVEL, "snapshot")
    _require(data["schema"] == SCHEMA, "schema: not an Intake recorded snapshot")
    _require(data["schema_version"] == SCHEMA_VERSION, "schema_version: unsupported")
    _keys(data["generator"], ("name", "version"), "generator")
    _keys(data["source"], ("commit", "tree_dirty"), "source")
    _require(
        isinstance(data["source"]["commit"], str)
        and bool(_SHA.fullmatch(data["source"]["commit"])),
        "source.commit: not a commit hash",
    )
    _require(isinstance(data["source"]["tree_dirty"], bool), "source.tree_dirty: not a boolean")
    fixture = data["test_fixture"]
    _require(isinstance(fixture, bool), "test_fixture: not a boolean")
    _require(
        isinstance(data["snapshot_id"], str)
        and (
            data["snapshot_id"] == FIXTURE_SNAPSHOT_ID
            if fixture
            else bool(_SNAPSHOT_ID.fullmatch(data["snapshot_id"]))
        ),
        "snapshot_id: not a showcase snapshot id (the fixture's only with test_fixture)",
    )
    _keys(data["dataset"], ("filename_pattern", "manifest_files", "manifest_sha256"), "dataset")
    _require(
        isinstance(data["dataset"]["manifest_sha256"], str)
        and bool(_SHA256.fullmatch(data["dataset"]["manifest_sha256"])),
        "dataset.manifest_sha256: not a sha256",
    )
    _require(
        fixture
        or (
            isinstance(data["dataset"]["manifest_files"], int)
            and data["dataset"]["manifest_files"] > 0
        ),
        "dataset.manifest_files: no dataset files were checked",
    )
    try:
        datetime.fromisoformat(data["exported_at"])
    except (TypeError, ValueError):
        raise SnapshotError("exported_at: not an ISO timestamp") from None
    _keys(data["related_run_ids"], ("registry", "stage_runs", "model_calls"), "related_run_ids")
    for run_id in data["related_run_ids"]["registry"]:
        _require(
            isinstance(run_id, str) and bool(_RUN_ID.fullmatch(run_id)), "registry: bad run id"
        )
    _require(
        fixture or bool(data["related_run_ids"]["registry"]),
        "related_run_ids.registry: empty; a snapshot that isn't the test fixture names its "
        "registry runs",
    )

    pattern = FIXTURE_NAME if fixture else re.compile(dataset_id_pattern)
    _require(isinstance(data["documents"], list), "documents: not a list")
    ids: set[str] = set()
    for i, doc in enumerate(data["documents"]):
        _keys(doc, DOCUMENT_FIELDS, f"documents[{i}]")
        UUID(doc["id"])
        _require(
            isinstance(doc["filename"], str) and bool(pattern.fullmatch(doc["filename"])),
            f"documents[{i}].filename: not a dataset id"
            + (" (the fixture's names are synthetic-fixture-NNNN.png)" if fixture else ""),
        )
        _require(
            isinstance(doc["sha256"], str) and bool(_SHA256.fullmatch(doc["sha256"])),
            f"documents[{i}].sha256: not a sha256",
        )
        ids.add(doc["id"])
    _require(set(data["results"]) == ids, "results: not one per document")
    for doc_id, result in data["results"].items():
        _keys(result, RESULT_FIELDS, f"results[{doc_id}]")
        if result["extraction"] is not None:
            _keys(result["extraction"], EXTRACTION_FIELDS, f"results[{doc_id}].extraction")
        if result["validation"] is not None:
            _keys(result["validation"], VALIDATION_FIELDS, f"results[{doc_id}].validation")
    _require(set(data["deliveries"]) == ids, "deliveries: not one log per document")
    for doc_id, log in data["deliveries"].items():
        _require(isinstance(log, list), f"deliveries[{doc_id}]: not a list")
        for j, delivery in enumerate(log):
            _keys(delivery, DELIVERY_FIELDS, f"deliveries[{doc_id}][{j}]")
    _keys(data["runs"], ("summary", "stages", "models"), "runs")
    _keys(data["runs"]["summary"], SUMMARY_FIELDS, "runs.summary")
    for j, run in enumerate(data["runs"]["stages"]):
        _keys(run, STAGE_RUN_FIELDS, f"runs.stages[{j}]")
        _require(run["document_id"] in ids, f"runs.stages[{j}]: document not exported")
    for j, call in enumerate(data["runs"]["models"]):
        _keys(call, MODEL_CALL_FIELDS, f"runs.models[{j}]")
        _require(call["document_id"] in ids, f"runs.models[{j}]: document not exported")
    _keys(data["review"], ("exported", "reason", "tasks"), "review")
    _require(isinstance(data["review"]["tasks"], list), "review.tasks: not a list")
    for j, task in enumerate(data["review"]["tasks"]):
        _keys(task, (*TASK_FIELDS, "edits"), f"review.tasks[{j}]")
        _require(task["document_id"] in ids, f"review.tasks[{j}]: document not exported")
        _require(isinstance(task["edits"], list), f"review.tasks[{j}].edits: not a list")
        for k, edit in enumerate(task["edits"]):
            _keys(edit, EDIT_FIELDS, f"review.tasks[{j}].edits[{k}]")
    _keys(data["stripped"], ("rejected_reasons_dropped", "dropped_fields"), "stripped")
    _scan(data, "snapshot")
    _require(not _CREDENTIAL.search(json.dumps(data)), "snapshot: contains a credential")


# -- CLI ----------------------------------------------------------------------------------------


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, check=True, cwd=REPO
    ).stdout.strip()


def write_snapshot(snapshot: Mapping[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
        f.write("\n")


async def _run(opts: Options, out: Path) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=opts.api_url, timeout=TIMEOUT_S) as client:
        snapshot = await export_snapshot(client, opts)
    write_snapshot(snapshot, out)
    return snapshot


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--tenant", type=UUID, required=True, help="the tenant to export")
    parser.add_argument(
        "--i-confirm-this-data-is-public",
        dest="confirm_public",
        action="store_true",
        help="confirm the tenant holds only public-dataset documents",
    )
    parser.add_argument("--allow-local-dev-tenant", action="store_true")
    parser.add_argument("--api-url", default="http://127.0.0.1:8000")
    parser.add_argument("--dataset-id-pattern", default=DEFAULT_DATASET_ID)
    parser.add_argument(
        "--dataset-root",
        type=Path,
        default=DEFAULT_DATASET_ROOT,
        help="the unpacked dataset whose files every document must be (default: CORD v2)",
    )
    parser.add_argument(
        "--registry-run-id",
        action="append",
        required=True,
        help="a results-registry run id (PROJECT.md §12) these documents relate to; repeatable",
    )
    parser.add_argument("--max-documents", type=int, default=MAX_DOCUMENTS)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    opts = Options(
        tenant=args.tenant,
        confirm_public=args.confirm_public,
        allow_local_dev_tenant=args.allow_local_dev_tenant,
        api_key=os.environ.get(KEY_ENV) or None,
        api_url=args.api_url,
        dataset_id_pattern=args.dataset_id_pattern,
        dataset_files=dataset_manifest(args.dataset_root),
        registry_run_ids=tuple(args.registry_run_id),
        max_documents=args.max_documents,
        commit=_git("rev-parse", "HEAD"),
        tree_dirty=_git("status", "--porcelain") != "",
        exported_at=datetime.now(UTC),
    )
    try:
        snapshot = asyncio.run(_run(opts, args.out))
    except ExportRefusedError as exc:
        print(exc, file=sys.stderr)
        return 2
    print(
        f"wrote {args.out}: snapshot {snapshot['snapshot_id']}, "
        f"{len(snapshot['documents'])} documents, {len(snapshot['runs']['stages'])} stage runs, "
        f"{len(snapshot['runs']['models'])} model calls. Add a registry row for "
        f"{snapshot['snapshot_id']} (PROJECT.md §12) before pnpm build:showcase."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
