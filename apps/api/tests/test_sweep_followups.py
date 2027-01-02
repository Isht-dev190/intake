"""Follow-up sweep of 2026-12-26: review and deliver refuse untrusted text without quoting it
(138, 139), and the other rows closed in the same sweep. No real model is called."""

import asyncio
import hashlib
import importlib.util
import logging
import os
import sys
import traceback
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest

from intake_api import deliver, validate
from intake_api.blobstore import blob_key, key_matches, sha256_hex
from intake_api.queue import MAX_DEFERRED_WAIT, DeferralLimitReached, PermanentError
from intake_api.stages import Outcome, StageRunner
from tests.conftest import TENANT_A, TENANT_B, ClientFor, SecretUrl, SessionsFor, api_settings
from tests.test_deferral import _deferring, _good, _later, _run_as_worker
from tests.test_deferral_limits import _backdate_first_deferral
from tests.test_email_intake import PNG, _attachment, _message
from tests.test_export_recorded import _options as _export_options
from tests.test_export_recorded import export
from tests.test_extract import RECEIPT, extract_for, parsed  # noqa: F401 (fixtures)
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import NO_WAIT, new_doc  # noqa: F401 (fixtures)
from tests.test_validate import Extracted, _run, extracted, validator  # noqa: F401

MARKER = "SECRET-MERCHANT-7731"
NewDoc = Callable[..., Awaitable[UUID]]


def _printed(exc: BaseException) -> str:
    return "".join(traceback.format_exception(exc))


# -- 139: deliver chains no receipt values ---------------------------------------------------


def test_an_accepted_receipt_off_the_schema_chains_no_values_into_the_traceback() -> None:
    with pytest.raises(PermanentError, match="receipt schema") as caught:
        deliver._receipt_json({**RECEIPT, "total": [MARKER], MARKER: MARKER})
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert MARKER not in _printed(caught.value)


# -- 138: review reasons and stored receipts -------------------------------------------------


async def _claimed(
    extracted: Extracted,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    client: httpx.AsyncClient,
    admin_sql: psycopg.Connection,
) -> tuple[str, str]:
    admin_sql.execute(
        "UPDATE review_tasks SET status = 'rejected', decided_by = 'test-setup',"
        " decided_at = now(), reason = 'closed before a review test' WHERE status = 'open'"
    )
    doc_id = await extracted()  # the default parse text never prints 4.50: needs review
    await _run(validator, doc_id)
    claimed = await client.post("/review/next", json={"reviewer": "rev-a"})
    task = claimed.json()["task"]
    assert task is not None and task["task"]["document_id"] == str(doc_id)
    return str(doc_id), task["task"]["id"]


async def test_a_reject_reason_with_a_nul_or_lone_surrogate_is_a_422_that_quotes_nothing(
    extracted: Extracted,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Before the fix the NUL reached the `text` column (a 500 from the DataError) and the lone
    surrogate made FastAPI's 422, which echoes the input, fail to encode (a 500)."""
    async with client_for(api_settings()) as client:
        _, task_id = await _claimed(extracted, validator, client, admin_sql)
        for bad in ('"no\\u0000pe ' + MARKER + '"', '"\\ud800 ' + MARKER + '"'):
            response = await client.post(
                f"/review/tasks/{task_id}/reject",
                content='{"generation": 1, "reviewer": "rev-a", "reason": ' + bad + "}",
                headers={"content-type": "application/json"},
            )
            assert response.status_code == 422, response.text
            assert MARKER not in response.text
        status = admin_sql.execute(
            "SELECT status FROM review_tasks WHERE id = %s", (task_id,)
        ).fetchone()
        assert status == ("open",)


async def test_a_422_does_not_echo_the_request_input(client_for: ClientFor) -> None:
    async with client_for(api_settings()) as client:
        response = await client.post("/review/next", json={"reviewer": f"not valid {MARKER}"})
    assert response.status_code == 422
    assert MARKER not in response.text
    assert response.json()["detail"][0]["loc"] == ["body", "reviewer"]


async def test_a_stored_receipt_off_the_schema_is_a_500_that_logs_no_values(
    extracted: Extracted,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Before the fix `edit`'s `Receipt.model_validate(before)` raised an unhandled
    ValidationError, whose logged traceback quotes the stored values."""
    async with client_for(api_settings()) as client:
        doc_id, task_id = await _claimed(extracted, validator, client, admin_sql)
        admin_sql.execute(
            "UPDATE extraction_runs SET output = output || jsonb_build_object(%s::text, %s::text)"
            " WHERE document_id = %s",
            (MARKER, MARKER, doc_id),
        )
        with caplog.at_level(logging.DEBUG):
            response = await client.post(
                f"/review/tasks/{task_id}/edit",
                json={
                    "generation": 1,
                    "reviewer": "rev-a",
                    "edits": [{"path": "total", "value": "4.50"}],
                },
            )
    assert response.status_code == 500
    assert MARKER not in response.text
    assert "stored receipt does not match the receipt schema: 1 errors (extra_forbidden)" in (
        caplog.text
    )
    assert MARKER not in caplog.text


# -- 141: readers check the object key (validate's part) ---------------------------------------


class _AnyKeyStore:
    """Serves the same bytes for any key, as a store would if a row named another tenant's
    object holding the same bytes."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.gets: list[str] = []

    async def get(self, bucket: str, key: str) -> bytes:
        self.gets.append(key)
        return self.data


async def test_validate_refuses_a_parse_artefact_whose_key_is_another_tenants() -> None:
    data = b"TOTAL 4.50\n"
    digest = sha256_hex(data)
    store = _AnyKeyStore(data)
    stage = validate.ValidateStage(store=store, sessions=None)  # type: ignore[arg-type]
    own = {"tenant_id": TENANT_A, "sha256": digest, "object_key": blob_key(TENANT_A, digest)}
    assert await stage._text(own) == "TOTAL 4.50\n"
    other = {**own, "object_key": blob_key(TENANT_B, digest)}
    with pytest.raises(PermanentError, match="object key"):
        await stage._text(other)
    assert store.gets == [own["object_key"]]  # the other tenant's object was never read


def test_key_matches_refuses_a_malformed_hash() -> None:
    assert key_matches(blob_key(TENANT_A, "a" * 64), TENANT_A, "a" * 64)
    assert not key_matches(f"{TENANT_A}/../x", TENANT_A, "../x")


# -- 128: the exporter checks which tenant the API serves ----------------------------------------


async def test_whoami_names_the_callers_tenant(client_for: ClientFor) -> None:
    async with client_for(api_settings()) as client:
        response = await client.get("/whoami")
    assert response.status_code == 200
    # The tenant's name since migration 0026 (follow-up 273).
    assert response.json() == {
        "tenant_id": str(TENANT_A),
        "tenant_name": "tenant-a",
        "upload_max_bytes": 20 * 1024 * 1024,  # follow-up 333
    }


async def test_whoami_without_a_credential_is_a_401(client_for: ClientFor) -> None:
    async with client_for(api_settings(dev_tenant_id=None)) as client:
        response = await client.get("/whoami")
    assert response.status_code == 401


async def test_the_export_refuses_an_api_serving_another_tenant_before_reading_it(
    client_for: ClientFor,
) -> None:
    """Before the fix the exporter trusted `--tenant <local-dev>` and read whatever tenant the
    API's `dev_tenant_id` named. Since follow-up 123 it reads public-samples only: handed a
    client for an ordinary API (here acting for tenant A), it stops after `/whoami`."""
    seen: list[str] = []
    async with client_for(api_settings()) as client:
        client.event_hooks["request"].append(_record(seen))
        with pytest.raises(export.ExportRefusedError, match="another tenant than public-samples"):
            await export.export_snapshot(client, _export_options())
    assert seen == ["/whoami"]


def _record(seen: list[str]) -> Callable[[httpx.Request], Awaitable[None]]:
    async def hook(request: httpx.Request) -> None:
        seen.append(request.url.path)

    return hook


# -- 27: parametrized async tests need no module marker ---------------------------------------


@pytest.mark.parametrize("value", [1, 2])
async def test_a_parametrized_async_test_runs_without_a_module_marker(value: int) -> None:
    """Before the fix this errored at setup (`'SubRequest' object has no attribute 'param'`):
    conftest added the anyio marker after parametrization."""
    await asyncio.sleep(0)
    assert value in (1, 2)


# -- 82: a failed comparison prints no database password ---------------------------------------


def test_a_failed_comparison_with_a_role_url_prints_no_password(
    pytestconfig: pytest.Config,
) -> None:
    """pytest asks every `pytest_assertrepr_compare` hook and prints the first non-empty answer.
    Before the fix that was its own string diff, which quotes the URL's text, password included."""
    url = SecretUrl("postgresql+psycopg://api:hunter2-not-real@127.0.0.1:5432/intake_test")
    answers = pytestconfig.hook.pytest_assertrepr_compare(
        config=pytestconfig, op="==", left=url, right="postgresql://other"
    )
    first = next(a for a in answers if a)
    assert "hunter2-not-real" not in "\n".join(first)
    assert "***" in "\n".join(first)


# -- 99: the .eml drop folder -------------------------------------------------------------------


def _load_script(name: str) -> ModuleType:
    path = Path(__file__).resolve().parents[3] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


drop = _load_script("email_drop")


def _drop(folder: Path, name: str, raw: bytes, mtime: int) -> Path:
    path = folder / name
    path.write_bytes(raw)
    os.utime(path, ns=(mtime, mtime))
    return path


def _names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.is_file()) if folder.is_dir() else []


async def test_the_drop_folder_sorts_each_email_by_the_apis_answer(
    client_for: ClientFor, tmp_path: Path, admin_sql: psycopg.Connection
) -> None:
    tag = uuid4().hex
    good = _message(_attachment(PNG + tag.encode()), message_id=f"<{tag}@example.com>")
    no_attachment = _message(message_id=f"<{tag}-none@example.com>")
    _drop(tmp_path, "Jane Doe receipt.eml", good, 1_000)
    _drop(tmp_path, "no attachment.eml", no_attachment, 2_000)
    _drop(tmp_path, "notes.txt", b"not an email", 3_000)
    (tmp_path / "sub").mkdir()
    _drop(tmp_path / "sub", "nested.eml", good, 4_000)
    headers = drop.headers_for("http://127.0.0.1:8000", None)
    async with client_for(api_settings()) as client:
        results = await drop.drain(client, tmp_path, headers)
        assert [(r.outcome, r.status) for r in results] == [("done", 201), ("failed", 422)]
        assert _names(tmp_path / "done") == ["Jane Doe receipt.eml"]
        assert _names(tmp_path / "failed") == ["no attachment.eml"]
        assert _names(tmp_path) == ["notes.txt"]  # not an .eml; the subfolder is not read
        assert "Jane" not in "\n".join(r.line() for r in results)

        _drop(tmp_path, "Jane Doe receipt.eml", good, 5_000)  # dropped again: a resubmission
        [again] = await drop.drain(client, tmp_path, headers)
    assert (again.outcome, again.status) == ("done", 200)
    assert len(_names(tmp_path / "done")) == 2  # kept under a second name, not overwritten
    count = admin_sql.execute(
        "SELECT count(*) FROM documents WHERE source = 'email' AND sha256 = %s",
        (hashlib.sha256(PNG + tag.encode()).hexdigest(),),
    ).fetchone()
    assert count == (1,)
    assert drop.exit_code(results) == 0


async def test_a_busy_api_leaves_the_email_and_the_rest_for_the_next_pass(
    tmp_path: Path,
) -> None:
    sent: list[bytes] = []

    def busy(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(429)

    first = _drop(tmp_path, "a.eml", b"first", 1_000)
    second = _drop(tmp_path, "b.eml", b"second", 2_000)
    transport = httpx.MockTransport(busy)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        results = await drop.drain(client, tmp_path, drop.headers_for("http://127.0.0.1", None))
    assert [(r.outcome, r.status) for r in results] == [("retry", 429)]
    assert sent == [b"first"]  # the pass stopped: b.eml waits its turn
    assert first.exists() and second.exists()
    assert drop.exit_code(results) == 1


async def test_an_email_over_the_cap_is_failed_without_being_sent(tmp_path: Path) -> None:
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("sent")

    _drop(tmp_path, "big.eml", b"x" * 11, 1_000)
    transport = httpx.MockTransport(never)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        [result] = await drop.drain(client, tmp_path, {}, max_bytes=10)
    assert (result.outcome, result.status) == ("failed", None)
    assert _names(tmp_path / "failed") == ["big.eml"]


def test_a_key_is_never_sent_over_plain_http_to_another_host() -> None:
    with pytest.raises(drop.DropConfigError, match="https or to loopback"):
        drop.headers_for("http://intake.example.test", "ik_test_key")
    assert drop.headers_for("https://intake.example.test", "k")["authorization"] == "Bearer k"


# -- 58: the result read says when the waiting streak began and when it stops -----------------


async def test_the_result_names_the_streak_start_and_when_waiting_stops(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """`waiting_since` is the latest deferral; the limit counts from the streak's first. Before
    the fix the page could only add 7 days to the latest one."""
    doc_id, fine = await new_doc(), await new_doc()
    sessions = sessions_for("parse_driver")
    deferring = StageRunner("parse", _deferring(_later()), sessions, NO_WAIT)
    assert await _run_as_worker(deferring, admin_sql, doc_id) is Outcome.DEFERRED
    assert await _run_as_worker(deferring, admin_sql, doc_id) is Outcome.DEFERRED
    _backdate_first_deferral(admin_sql, doc_id, timedelta(days=2))
    await _run_as_worker(StageRunner("parse", _good, sessions, NO_WAIT), admin_sql, fine)
    first, latest = admin_sql.execute(
        "SELECT min(started_at), max(finished_at) FROM stage_runs WHERE document_id = %s",
        (doc_id,),
    ).fetchone() or (None, None)
    async with client_for(api_settings()) as client:
        result = (await client.get(f"/documents/{doc_id}/result")).json()
        ok = (await client.get(f"/documents/{fine}/result")).json()
    assert datetime.fromisoformat(result["waiting_since"]) == latest
    assert datetime.fromisoformat(result["waiting_streak_since"]) == first
    assert datetime.fromisoformat(result["stops_waiting_after"]) == first + MAX_DEFERRED_WAIT
    assert result["waiting_limit"] == "P7D"
    # Negative: a document that isn't waiting has no streak, though it has runs.
    assert (ok["waiting_streak_since"], ok["stops_waiting_after"]) == (None, None)


async def test_another_documents_dead_stage_does_not_hide_the_streak(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Regression: the streak's inner "last other run" query once took every document's runs
    (the outer `documents` was added to its FROM, not correlated), so a dead parse elsewhere in
    the tenant, at a higher attempt, made a waiting document's streak NULL. The test above
    passed alone and failed after test_deferral_limits.py for that reason."""
    dead, waiting = await new_doc(), await new_doc()
    deferring = StageRunner("parse", _deferring(_later()), sessions_for("parse_driver"), NO_WAIT)
    for _ in range(2):
        assert await _run_as_worker(deferring, admin_sql, dead) is Outcome.DEFERRED
    _backdate_first_deferral(admin_sql, dead, MAX_DEFERRED_WAIT + timedelta(minutes=1))
    with pytest.raises(DeferralLimitReached):
        await _run_as_worker(deferring, admin_sql, dead)
    for _ in range(2):
        assert await _run_as_worker(deferring, admin_sql, waiting) is Outcome.DEFERRED
    first = admin_sql.execute(
        "SELECT min(started_at) FROM stage_runs WHERE document_id = %s", (waiting,)
    ).fetchone()
    async with client_for(api_settings()) as client:
        result = (await client.get(f"/documents/{waiting}/result")).json()
        gone = (await client.get(f"/documents/{dead}/result")).json()
    assert first is not None
    assert datetime.fromisoformat(result["waiting_streak_since"]) == first[0]
    # Negative: the dead document itself is not waiting, so it shows no streak.
    assert (gone["stage_status"], gone["waiting_streak_since"]) == ("dead", None)
