"""Recorded-mode export (S8.1; ADR 0003): the public-samples tenant's documents, results,
deliveries and runs, read through the API's own read routes, stripped to what the static
showcase shows, as a versioned JSON snapshot.

The showcase (`pnpm build:showcase` in apps/web) is built from this file, never from the
database or a live API (CLAUDE.md §5: the UI reads state through the API; ADR 0003: the site is
static). See docs/showcase.md.

Which data (ADR 0023). Only public-dataset documents may be published (PROJECT.md
§2), and that is checked in code, not taken on a person's word: every document's sha256 must be
the hash of a file in the fetched dataset (`dataset_manifest`: the unpacked CORD v2 images under
`evals/data/cord-v2/raw/<revision>/`), and its filename must be that file's name. One document
that fails either check refuses the whole export; nothing is renamed and published. Every
document must also be a public sample (`is_public_sample`, the column generated from its
tenant).

Which tenant: `public-samples` only, the tenant the dataset importer fills (ADR 0017), read as
the `exporter` database role (migration 0026; maintainer decision A13 of 2026-12-27, follow-up
123). The API itself never acts for that tenant (migration 0009), so the export runs the API's
application in this process (`exporter_client`): its read routes and their code, over an
in-process transport that refuses every method but GET, with the tenant fixed to
public-samples and the database login the `exporter` role, which can SELECT public-samples rows
and nothing else (a restrictive policy on every table it reads; no write, no function). No API
key, sign-in or running API is involved, and nothing listens on a port. What bounds the export
is the database: the client refuses a database login other than `exporter`, by the URL and
again by asking the database itself (`check_database_login`: `current_user` is `exporter`, not
a superuser, no BYPASSRLS), and the role's policies show it public-samples rows only. Before
any other read it also asks `GET /whoami` which tenant answers; that only confirms the routes
resolve their tenant through the override this module sets, so it is a wiring check, not a
safeguard of its own (review of wave 11). There is no `--tenant` and no confirmation flag:
there is no other tenant it could read.

Which numbers. Every snapshot names at least one results-registry run (`--registry-run-id`,
required) and gets its own id (`snapshot_id`, `showcase-<UTC date>-<time>`), which must be a row
of the registry (PROJECT.md §12) before `pnpm build:showcase` builds from it: the durations,
latencies and costs the pages show trace to that row.

What is kept. Every record is copied through an allowlist, so a field the API adds later is
dropped (and named under `stripped`) until it is added here on purpose. Dropped on purpose: the
rejected reason (reviewer free text), `is_public_sample` (always true here, as checked), delivery
and endpoint ids and event ids (no webhook URL is ever served by the delivery log). Review tasks
of the exported documents are read with `GET /review/tasks` (read-only; follow-up 125) and their
edits with `GET /review/tasks/{id}`; who claimed, decided or edited them (reviewer identities),
when a task was claimed, and a rejection's reason (reviewer free text) are dropped.

    cd apps/api
    uv run --no-sync python ../../scripts/export_recorded.py \\
        --registry-run-id <run id> --out ../web/snapshots/recorded.json

The `exporter` role's password comes from `infra/local/credentials/exporter/` (`uv run
intake-dev credentials`, then `uv run intake-db setup`), or `INTAKE_DATABASE_PASSWORD`; the
database from `INTAKE_DATABASE_URL` (default: the local Compose database as `exporter`).

The snapshot is checked by `validate_snapshot` before it is written; the web build checks the
schema name and version again, and that the snapshot and its registry runs are in the registry.
"""

import argparse
import asyncio
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from uuid import UUID

import httpx
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api.app import create_app
from intake_api.blobstore import BlobAccessDeniedError
from intake_api.documents import current_tenant
from intake_api.settings import Settings, load_settings
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID
from intake_evals import tree_state
from intake_evals.cord import RAW_DIR, REVISION

REPO: Final = Path(__file__).resolve().parents[1]

SCHEMA: Final = "intake-recorded-snapshot"
# 3: `review` holds the exported review tasks (follow-up 125).
SCHEMA_VERSION: Final = 3
GENERATOR: Final = "scripts/export_recorded.py"
GENERATOR_VERSION: Final = "3"

# The database role the export reads as (migration 0026): public-samples, SELECT only.
EXPORTER_ROLE: Final = "exporter"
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
    commit: str
    tree_dirty: bool  # the old meaning: any change, untracked files included (follow-up 523)
    exported_at: datetime
    # sha256 -> filename of every file in the fetched dataset (`dataset_manifest`).
    dataset_files: Mapping[str, str] = field(default_factory=dict)
    dataset_id_pattern: str = DEFAULT_DATASET_ID
    registry_run_ids: tuple[str, ...] = ()
    max_documents: int = MAX_DOCUMENTS
    # `intake_evals.tree_state` block (follow-up 523): tracked changes and untracked paths apart,
    # only untracked records under docs/runs/ and docs/incidents/ named. None: not recorded.
    working_tree: Mapping[str, Any] | None = None
    max_runs: int = MAX_RUNS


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
            f"sha256 does not match): {shown}. Nothing was written; public-samples must hold "
            "only dataset files"
        )


def newest_per_file(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One document per dataset file: the newest by `created_at` (then id) of the documents
    holding the same bytes. A re-parse (`intake-import --reparse`, the eval's ParseCache) used
    to add a new public-samples document of the same file each time; since migration 0028
    (follow-up 327) it puts a new generation on the newest such document instead, but the
    duplicates made before stay, and the older ones would list one receipt several times
    (review of wave 11). The newest is the one re-parses now reuse. Called after every document
    passed the checks, so a bad one still refuses the whole export. The listing's order is
    kept."""
    newest: dict[str, tuple[datetime, str]] = {}
    for doc in docs:
        rank = (datetime.fromisoformat(str(doc["created_at"])), str(doc["id"]))
        sha256 = str(doc["sha256"])
        if sha256 not in newest or rank > newest[sha256]:
            newest[sha256] = rank
    return [d for d in docs if newest[str(d["sha256"])][1] == str(d["id"])]


def check_public_samples(docs: Iterable[Mapping[str, Any]]) -> None:
    """Refuse the whole export unless every document is a public sample (the column generated
    from its tenant, ADR 0017): a second check of the tenant, from the rows themselves."""
    bad = [str(d["id"]) for d in docs if d.get("is_public_sample") is not True]
    if bad:
        raise ExportRefusedError(
            f"refused: {len(bad)} document(s) are not public samples: {', '.join(bad[:5])}"
        )


def check_options(opts: Options) -> None:
    """Refuse unless a registry run is named. Runs before any request."""
    if not opts.registry_run_ids:
        raise ExportRefusedError(
            "refused: pass --registry-run-id with the results-registry run(s) these documents "
            "relate to (PROJECT.md §12); the snapshot's numbers must trace to the registry"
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
    """Read public-samples through `client` (`exporter_client`) and return the stripped, checked
    snapshot."""
    check_options(opts)
    headers = {"accept": "application/json"}
    pattern = re.compile(opts.dataset_id_pattern)
    out = _Stripped()

    # Before any other read: the routes resolve their tenant through `exporter_client`'s override
    # (follow-up 128). A wiring check only: the override answers it; the database bounds it.
    served = UUID((await _get(client, "/whoami", headers))["tenant_id"])
    if served != PUBLIC_SAMPLES_TENANT_ID:
        raise ExportRefusedError("refused: the API answers for another tenant than public-samples")

    docs = await _pages(client, "/documents", headers, opts.max_documents, "documents")
    check_public_samples(docs)
    check_dataset_documents(docs, opts.dataset_files, pattern)
    docs = newest_per_file(docs)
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
        "source": {
            "commit": opts.commit,
            "tree_dirty": opts.tree_dirty,
            **({} if opts.working_tree is None else {"working_tree": dict(opts.working_tree)}),
        },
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
    source_keys = ("commit", "tree_dirty")
    if isinstance(data["source"], dict) and "working_tree" in data["source"]:
        source_keys += ("working_tree",)  # optional (follow-up 523): older snapshots have none
        try:
            tree_state.check(data["source"]["working_tree"])
        except ValueError as exc:
            raise SnapshotError(f"source.{exc}") from None
    _keys(data["source"], source_keys, "source")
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


# -- the exporter's API -----------------------------------------------------------------------


class _NoObjectStore:
    """The export reads no object: every call is refused (the exporter holds no keys)."""

    async def _refuse(self, *_: object, **__: object) -> Any:
        raise BlobAccessDeniedError("the showcase export reads no object")

    put = get = exists = presign = ping = _refuse


class _GetOnly(httpx.AsyncBaseTransport):
    """Passes GET requests to the in-process app and refuses every other method before it
    reaches a route: the export only reads (the `exporter` role could not write anyway)."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            raise ExportRefusedError(f"refused: the export only reads ({request.method})")
        return await self._inner.handle_async_request(request)


@asynccontextmanager
async def exporter_client(settings: Settings | None = None) -> AsyncIterator[httpx.AsyncClient]:
    """A client for the API's application run in this process as the `exporter` role, acting
    for public-samples. Refused unless the database login is `exporter`."""
    settings = settings or load_settings(EXPORTER_ROLE)
    if make_url(settings.database_url).username != EXPORTER_ROLE:
        raise ExportRefusedError(
            f"refused: the export reads as the {EXPORTER_ROLE!r} database role only "
            "(INTAKE_DATABASE_URL names another login)"
        )
    app = create_app(settings, blobstore=_NoObjectStore())
    app.dependency_overrides[current_tenant] = lambda: PUBLIC_SAMPLES_TENANT_ID
    transport = _GetOnly(httpx.ASGITransport(app=app, client=("127.0.0.1", 50000)))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client,
    ):
        await check_database_login(app.state.sessions)
        yield client


_LOGIN = text(
    "SELECT current_user, r.rolsuper, r.rolbypassrls FROM pg_roles r WHERE r.rolname = current_user"
)


async def check_database_login(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Refuse unless the database itself says this session is the `exporter` role, with no
    superuser and no BYPASSRLS: independent of the URL's username and of the tenant override,
    so a misread setting or a loosened role is caught before any read (review of wave 11)."""
    async with sessions() as session:
        row = (await session.execute(_LOGIN)).one_or_none()
    if row is None or row[0] != EXPORTER_ROLE or row[1] or row[2]:
        raise ExportRefusedError(
            f"refused: the database session is not the {EXPORTER_ROLE!r} role, or the role "
            "bypasses row-level security"
        )


# -- CLI ----------------------------------------------------------------------------------------


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, check=True, cwd=REPO
    ).stdout.strip()


def sidecar_path(path: Path) -> Path:
    """Where the snapshot's own sha256 is written: `<snapshot>.sha256` beside it."""
    return path.with_name(path.name + ".sha256")


def write_snapshot(snapshot: Mapping[str, Any], path: Path) -> str:
    """Write the snapshot and, beside it, the sha256 of exactly the bytes written (follow-up
    127): `<snapshot>.sha256` holds `<hex>  <file name>` (sha256sum's format). The registry
    row names that hash (as Snapshot sha256 `<hex>`), and `pnpm build:showcase` refuses a file
    whose bytes don't match it, so a snapshot edited after export is not built. Returns it."""
    data = (json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    sidecar_path(path).write_bytes(f"{digest}  {path.name}\n".encode())
    return digest


async def _run(opts: Options, out: Path) -> tuple[dict[str, Any], str]:
    async with exporter_client() as client:
        snapshot = await export_snapshot(client, opts)
    return snapshot, write_snapshot(snapshot, out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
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
    tree = tree_state.working_tree(REPO)  # one `git status` read two ways (follow-up 523)
    opts = Options(
        dataset_id_pattern=args.dataset_id_pattern,
        dataset_files=dataset_manifest(args.dataset_root),
        registry_run_ids=tuple(args.registry_run_id),
        max_documents=args.max_documents,
        commit=_git("rev-parse", "HEAD"),
        tree_dirty=tree_state.legacy_dirty(tree),
        working_tree=tree,
        exported_at=datetime.now(UTC),
    )
    # psycopg's async mode can't run on Windows' default ProactorEventLoop.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    try:
        snapshot, digest = asyncio.run(_run(opts, args.out), loop_factory=loop_factory)
    except ExportRefusedError as exc:
        print(exc, file=sys.stderr)
        return 2
    print(
        f"wrote {args.out}: snapshot {snapshot['snapshot_id']}, "
        f"{len(snapshot['documents'])} documents, {len(snapshot['runs']['stages'])} stage runs, "
        f"{len(snapshot['runs']['models'])} model calls; sha256 {digest} (also in "
        f"{sidecar_path(args.out).name}). Add a registry row for {snapshot['snapshot_id']} "
        f"(PROJECT.md §12) naming it as: Snapshot sha256 `{digest}`, before pnpm build:showcase."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
