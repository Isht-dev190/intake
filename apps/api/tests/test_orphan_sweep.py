"""The orphan sweep (follow-up 18; `maintenance.sweep_orphans`), against real Postgres as the
`maintenance` role. Most tests use an in-memory inventory, to place a concurrent upload exactly
between the sweep's steps; `test_the_maintenance_keys_list_and_delete_but_never_read` runs the
real `S3ObjectInventory` against SeaweedFS with the maintenance keys (ADR 0013 amendment of
2026-12-27)."""

import asyncio
import importlib.util
import re
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from intake_api import maintenance
from intake_api.blobstore import (
    ARTEFACTS,
    UPLOADS,
    BlobAccessDeniedError,
    BlobUnavailableError,
    S3BlobStore,
    S3ObjectInventory,
    open_inventory,
    open_s3,
    sha256_hex,
)
from intake_api.dbadmin import libpq_dsn
from intake_api.maintenance import (
    OrphanCursors,
    StoredObject,
    SweepPermit,
    sweep_orphan_buckets,
    sweep_orphans,
)
from tests.conftest import ClientFor, Db, SecretUrl, SessionsFor, api_settings, service_settings

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=2)
GRACE_S = 3600.0


class Inventory:
    """Objects by bucket and key, with the time each was last written."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, datetime]] = {UPLOADS: {}, ARTEFACTS: {}}
        self.deleted: list[tuple[str, str]] = []
        self.on_look: dict[str, Callable[[], object]] = {}
        self.after_look: dict[str, Callable[[], object]] = {}
        self.on_delete: dict[str, Callable[[], object]] = {}
        self.fail_delete: set[str] = set()

    def add(self, bucket: str, key: str, modified: datetime = OLD) -> str:
        self.objects[bucket][key] = modified
        return key

    async def list_objects(
        self, bucket: str, *, start_after: str | None, limit: int
    ) -> Sequence[StoredObject]:
        keys = sorted(k for k in self.objects[bucket] if start_after is None or k > start_after)
        return [StoredObject(k, self.objects[bucket][k]) for k in keys[:limit]]

    async def last_modified(self, bucket: str, key: str) -> datetime | None:
        if key in self.on_look:
            self.on_look.pop(key)()
        seen = self.objects[bucket].get(key)
        if key in self.after_look:
            self.after_look.pop(key)()
        return seen

    async def delete(self, bucket: str, key: str) -> None:
        if key in self.on_delete:
            self.on_delete.pop(key)()
        if key in self.fail_delete:
            raise BlobUnavailableError(f"delete {bucket}: 503")
        self.objects[bucket].pop(key, None)
        self.deleted.append((bucket, key))


# The prefix an `OwnPrefixOnly` is deleting under, while it calls its inner inventory: the
# `permit` fixture lets a real `S3ObjectInventory` delete only then (follow-up 380).
_OWN_PREFIX: ContextVar[str | None] = ContextVar("own_prefix", default=None)


class OwnPrefixOnly:
    """A real inventory that fails the test on any delete outside one tenant's prefix."""

    def __init__(self, inner: maintenance.ObjectInventory, prefix: str) -> None:
        self.inner, self.prefix = inner, prefix
        self.deleted: list[str] = []

    async def list_objects(
        self, bucket: str, *, start_after: str | None, limit: int
    ) -> Sequence[StoredObject]:
        return await self.inner.list_objects(bucket, start_after=start_after, limit=limit)

    async def last_modified(self, bucket: str, key: str) -> datetime | None:
        return await self.inner.last_modified(bucket, key)

    async def delete(self, bucket: str, key: str) -> None:
        assert key.startswith(self.prefix), "a delete outside this test's tenant"
        self.deleted.append(key)
        token = _OWN_PREFIX.set(self.prefix)
        try:
            await self.inner.delete(bucket, key)
        finally:
            _OWN_PREFIX.reset(token)


@pytest.fixture
def db_admin_url(db: Db) -> str:
    return SecretUrl(libpq_dsn(db.admin))  # its repr hides the password


@pytest.fixture
def permit(admin_sql: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> SweepPermit:
    """Delete rights for the test database itself (the sweep refuses any other).

    The object store is shared with the dev database and every other test database, and the
    fixed tenants exist in all of them (follow-ups 328, 380), so while this permit is in use a
    real `S3ObjectInventory` deletes only through `OwnPrefixOnly`, inside its tenant prefix:
    any other delete fails the test before it reaches the store."""
    real_delete = S3ObjectInventory.delete

    async def guarded(self: S3ObjectInventory, bucket: str, key: str) -> None:
        prefix = _OWN_PREFIX.get()
        if prefix is None or not key.startswith(prefix):
            raise AssertionError(
                "a real inventory deleted outside OwnPrefixOnly's tenant prefix (follow-up 380)"
            )
        await real_delete(self, bucket, key)

    monkeypatch.setattr(S3ObjectInventory, "delete", guarded)
    row = admin_sql.execute("SELECT current_database()").fetchone()
    assert row is not None
    return SweepPermit(enabled=True, database=str(row[0]))


def _key(tenant_id: UUID, n: int) -> str:
    return f"{tenant_id}/{n:064x}"


def _document(admin_sql: psycopg.Connection, tenant_id: UUID, key: str) -> UUID:
    row = admin_sql.execute(
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key) VALUES (%s, 'upload', 'r.png', 'image/png', 1, %s, %s) RETURNING id",
        (tenant_id, key.rsplit("/", 1)[1], key),
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def _artefact(admin_sql: psycopg.Connection, tenant_id: UUID, document_id: UUID, key: str) -> None:
    admin_sql.execute(
        "INSERT INTO artefacts (tenant_id, document_id, generation, kind, producer, object_key,"
        " sha256, size_bytes) VALUES (%s, %s, 1, 'parsed_text', 'test', %s, %s, 1)",
        (tenant_id, document_id, key, key.rsplit("/", 1)[1]),
    )


async def test_an_old_orphan_is_deleted_and_live_recent_and_foreign_objects_are_not(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    permit: SweepPermit,
) -> None:
    mine, theirs = new_tenant(), new_tenant()
    inventory = Inventory()
    live = inventory.add(UPLOADS, _key(mine, 1))
    _document(admin_sql, mine, live)
    orphan = inventory.add(UPLOADS, _key(mine, 2))
    recent = inventory.add(UPLOADS, _key(mine, 3), NOW - timedelta(minutes=5))
    inventory.add(UPLOADS, "notes/readme.txt")
    # The same bytes held by another tenant's document: that row doesn't keep this one alive.
    _document(admin_sql, theirs, _key(theirs, 2))
    theirs_live = inventory.add(UPLOADS, _key(theirs, 2))

    sessions = sessions_for("maintenance")
    report = await sweep_orphans(
        sessions, inventory, UPLOADS, mode="delete", permit=permit, grace_s=GRACE_S, now=NOW
    )
    assert inventory.deleted == [(UPLOADS, orphan)]
    assert (report.scanned, report.orphans, report.deleted) == (5, 1, 1)
    assert (report.recent, report.unrecognised, report.spared, report.failed) == (1, 1, 0, 0)
    assert report.next_start_after is None
    assert {live, recent, theirs_live} <= set(inventory.objects[UPLOADS])

    # Idempotent: the next pass finds nothing more.
    again = await sweep_orphans(
        sessions, inventory, UPLOADS, mode="delete", permit=permit, grace_s=GRACE_S, now=NOW
    )
    assert (again.orphans, again.deleted) == (0, 0)
    assert inventory.deleted == [(UPLOADS, orphan)]

    # Once past its grace period, the recent orphan goes too.
    later = await sweep_orphans(
        sessions,
        inventory,
        UPLOADS,
        mode="delete",
        permit=permit,
        grace_s=GRACE_S,
        now=NOW + timedelta(hours=2),
    )
    assert later.deleted == 1
    assert inventory.deleted[-1] == (UPLOADS, recent)


async def test_report_mode_finds_orphans_and_deletes_nothing(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID]
) -> None:
    tenant = new_tenant()
    inventory = Inventory()
    orphan = inventory.add(UPLOADS, _key(tenant, 7))
    report = await sweep_orphans(
        sessions_for("maintenance"), inventory, UPLOADS, grace_s=GRACE_S, now=NOW
    )
    assert (report.orphans, report.deleted) == (1, 0)
    assert report.orphan_keys == [orphan]
    assert inventory.deleted == []


async def test_an_artefact_object_is_kept_only_by_an_artefact_row(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    permit: SweepPermit,
) -> None:
    tenant = new_tenant()
    inventory = Inventory()
    held = inventory.add(ARTEFACTS, _key(tenant, 10))
    # Held only by a documents row, which keeps uploads, not artefacts.
    by_document = inventory.add(ARTEFACTS, _key(tenant, 11))
    document_id = _document(admin_sql, tenant, by_document)
    _artefact(admin_sql, tenant, document_id, held)

    report = await sweep_orphans(
        sessions_for("maintenance"),
        inventory,
        ARTEFACTS,
        mode="delete",
        permit=permit,
        grace_s=GRACE_S,
        now=NOW,
    )
    assert inventory.deleted == [(ARTEFACTS, by_document)]
    assert report.deleted == 1
    assert held in inventory.objects[ARTEFACTS]


async def test_a_pass_is_bounded_and_the_next_resumes_from_its_cursor(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    permit: SweepPermit,
) -> None:
    tenant = new_tenant()
    inventory = Inventory()
    keys = [inventory.add(UPLOADS, _key(tenant, 20 + i)) for i in range(5)]
    sessions = sessions_for("maintenance")
    bounds = {
        "mode": "delete",
        "permit": permit,
        "grace_s": GRACE_S,
        "now": NOW,
        "scan_limit": 3,
        "delete_limit": 2,
    }

    first = await sweep_orphans(sessions, inventory, UPLOADS, **bounds)  # type: ignore[arg-type]
    assert (first.scanned, first.orphans, first.deleted) == (3, 3, 2)
    assert first.next_start_after == keys[2]
    second = await sweep_orphans(
        sessions,
        inventory,
        UPLOADS,
        start_after=first.next_start_after,
        **bounds,  # type: ignore[arg-type]
    )
    assert (second.scanned, second.deleted, second.next_start_after) == (2, 2, None)
    # Back at the start: the one the first pass's delete limit left.
    third = await sweep_orphans(sessions, inventory, UPLOADS, **bounds)  # type: ignore[arg-type]
    assert third.deleted == 1
    assert inventory.objects[UPLOADS] == {}


async def test_an_object_written_again_or_given_a_row_before_its_delete_is_spared(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    permit: SweepPermit,
) -> None:
    """The race the last look narrows: an upload of the same bytes after the listing."""
    tenant = new_tenant()
    inventory = Inventory()
    rewritten = inventory.add(UPLOADS, _key(tenant, 30))
    claimed = inventory.add(UPLOADS, _key(tenant, 31))
    inventory.on_look[rewritten] = lambda: inventory.add(UPLOADS, rewritten, NOW)
    inventory.on_look[claimed] = lambda: _document(admin_sql, tenant, claimed)

    report = await sweep_orphans(
        sessions_for("maintenance"),
        inventory,
        UPLOADS,
        mode="delete",
        permit=permit,
        grace_s=GRACE_S,
        now=NOW,
    )
    assert (report.orphans, report.spared, report.deleted) == (2, 2, 0)
    assert inventory.deleted == []


async def test_an_upload_landing_between_the_age_check_and_the_row_check_is_spared(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    permit: SweepPermit,
) -> None:
    """The put of the same bytes lands just after the sweep's last look at the object (so the
    age check still sees the old write) and its row commits before the row check."""
    tenant = new_tenant()
    inventory = Inventory()
    key = inventory.add(UPLOADS, _key(tenant, 32))

    def upload_again() -> None:  # the look has answered with the old write
        inventory.add(UPLOADS, key, NOW)
        _document(admin_sql, tenant, key)

    inventory.after_look[key] = upload_again
    report = await sweep_orphans(
        sessions_for("maintenance"),
        inventory,
        UPLOADS,
        mode="delete",
        permit=permit,
        grace_s=GRACE_S,
        now=NOW,
    )
    assert (report.orphans, report.spared, report.deleted) == (1, 1, 0)
    assert key in inventory.objects[UPLOADS] and inventory.deleted == []


def _rows_for(admin_sql: psycopg.Connection, key: str) -> int:
    row = admin_sql.execute("SELECT count(*) FROM documents WHERE object_key = %s", (key,))
    found = row.fetchone()
    assert found is not None
    return int(found[0])


@pytest.mark.parametrize("bucket", [UPLOADS, ARTEFACTS])
@pytest.mark.usefixtures("anyio_backend")
async def test_a_put_and_row_landing_after_the_last_checks_never_leave_a_row_without_its_object(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    bucket: str,
    permit: SweepPermit,
) -> None:
    """Follow-up 18, the race the xfail showed: an upload of the same bytes puts after the
    sweep's age check and row check, and its row would commit before the delete. The sweep's
    claim recorded the object (migration 0026), so the insert is refused with SQLSTATE 40001 (a
    retryable error: the API answers 503) and no row points at the deleted object. Once the
    window is over, the writer's retry stores the object again and its row goes in."""
    tenant = new_tenant()
    inventory = Inventory()
    key = inventory.add(bucket, _key(tenant, 33 if bucket == UPLOADS else 34))
    holder = _document(admin_sql, tenant, _key(tenant, 35)) if bucket == ARTEFACTS else None
    refused: list[str] = []

    def write_row() -> None:
        if holder is None:
            _document(admin_sql, tenant, key)
        else:
            _artefact(admin_sql, tenant, holder, key)

    def upload_again() -> None:  # after the age check and the row check, before the delete
        inventory.add(bucket, key, NOW)
        try:
            write_row()
        except psycopg.errors.SerializationFailure as exc:
            refused.append(str(exc.sqlstate))

    inventory.on_delete[key] = upload_again
    report = await sweep_orphans(
        sessions_for("maintenance"),
        inventory,
        bucket,
        mode="delete",
        permit=permit,
        grace_s=GRACE_S,
        now=NOW,
    )
    assert (report.deleted, refused) == (1, ["40001"])
    owner = "documents" if bucket == UPLOADS else "artefacts"
    held = admin_sql.execute(
        f"SELECT count(*) FROM {owner} WHERE object_key = %s",  # noqa: S608 (a fixed name)
        (key,),
    ).fetchone()
    assert held == (0,)  # no row whose object the sweep deleted
    assert key not in inventory.objects[bucket]

    # The window ends (a backdated record); the writer's retry puts and inserts as usual.
    admin_sql.execute(
        "UPDATE swept_objects SET swept_at = now() - make_interval(secs => %s) WHERE blob_key = %s",
        (maintenance.SWEPT_WINDOW_S + 1, key),
    )
    inventory.add(bucket, key, NOW)
    write_row()
    again = await sweep_orphans(
        sessions_for("maintenance"),
        inventory,
        bucket,
        mode="delete",
        permit=permit,
        grace_s=GRACE_S,
        now=NOW,
    )
    assert again.deleted == 0 and key in inventory.objects[bucket]


async def test_a_row_inserted_while_the_sweep_holds_its_claim_waits_and_is_refused(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], db_admin_url: str
) -> None:
    """The claim and the insert trigger take one advisory lock: an insert that starts while the
    sweep is claiming waits for it, then sees the record and is refused, instead of slipping in
    between the sweep's row check and its record."""
    tenant = new_tenant()
    key = _key(tenant, 36)
    with psycopg.connect(db_admin_url, autocommit=True) as holder:
        holder.execute("BEGIN")
        holder.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{UPLOADS}:{key}",)
        )

        def insert() -> str:
            with psycopg.connect(db_admin_url, autocommit=True) as writer:
                try:
                    _document(writer, tenant, key)
                except psycopg.errors.SerializationFailure as exc:
                    return str(exc.sqlstate)
                return "inserted"

        waiting = asyncio.get_running_loop().run_in_executor(None, insert)
        await asyncio.sleep(0.3)
        assert not waiting.done()  # blocked on the lock the sweep holds
        holder.execute(
            "INSERT INTO swept_objects (tenant_id, bucket, blob_key) VALUES (%s, %s, %s)",
            (tenant, UPLOADS, key),
        )
        holder.execute("COMMIT")
        assert await asyncio.wait_for(waiting, 10) == "40001"


def test_the_window_matches_the_migrations() -> None:
    path = Path(__file__).resolve().parents[1] / "migrations" / "versions"
    [migration] = path.glob("0026_*.py")
    spec = importlib.util.spec_from_file_location("intake_migration_0026", migration)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    minutes = re.fullmatch(r"(\d+) minutes", module.SWEPT_WINDOW)
    assert minutes is not None and int(minutes.group(1)) * 60 == maintenance.SWEPT_WINDOW_S


async def test_the_scheduled_pass_sweeps_both_buckets_and_keeps_each_cursor(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    permit: SweepPermit,
) -> None:
    tenant = new_tenant()
    inventory = Inventory()
    upload = inventory.add(UPLOADS, _key(tenant, 50))
    artefact = inventory.add(ARTEFACTS, _key(tenant, 51))
    cursors = OrphanCursors()
    reports = await sweep_orphan_buckets(sessions_for("maintenance"), inventory, cursors, permit)
    assert [(r.bucket, r.deleted) for r in reports] == [(UPLOADS, 1), (ARTEFACTS, 1)]
    assert {(UPLOADS, upload), (ARTEFACTS, artefact)} <= set(inventory.deleted)
    assert cursors.start_after == {UPLOADS: None, ARTEFACTS: None}


async def test_the_maintenance_keys_list_and_delete_but_never_read(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    permit: SweepPermit,
) -> None:
    """The real store (SeaweedFS) with the maintenance identity `intake-dev credentials` writes:
    it lists and deletes in both buckets, and is refused a read (ADR 0013 amendment). The store
    is shared with the dev database and every other test database (review of the e2e slice,
    H1), so the pass starts at this test's own fresh tenant prefix, lists one key, and the
    inventory refuses to delete anything outside that prefix."""
    tenant = new_tenant()
    data = f"orphan sweep probe {uuid4()}".encode()
    key = f"{tenant}/{sha256_hex(data)}"
    async with (
        open_s3(service_settings("api")) as api,
        open_s3(service_settings("maintenance")) as keys,
        open_inventory(service_settings("maintenance")) as real,
    ):
        inventory = OwnPrefixOnly(real, f"{tenant}/")
        await api.put(UPLOADS, key, data, "application/octet-stream")
        listed = await inventory.list_objects(UPLOADS, start_after=f"{tenant}/", limit=10)
        assert [o.key for o in listed if o.key.startswith(f"{tenant}/")] == [key]
        modified = await inventory.last_modified(UPLOADS, key)
        assert modified is not None and modified <= datetime.now(UTC) + timedelta(minutes=1)
        assert await inventory.last_modified(UPLOADS, f"{tenant}/{'f' * 64}") is None
        assert isinstance(keys, S3BlobStore)
        with pytest.raises(BlobAccessDeniedError):
            await keys.get(UPLOADS, key)
        # A pass over just this tenant's keys, old enough with no grace: deleted for real.
        report = await sweep_orphans(
            sessions_for("maintenance"),
            inventory,
            UPLOADS,
            mode="delete",
            permit=permit,
            start_after=f"{tenant}/",
            scan_limit=1,
            grace_s=0,
            now=datetime.now(UTC) + timedelta(minutes=1),
        )
        assert (report.scanned, report.deleted) == (1, 1)
        assert inventory.deleted == [key]
        assert await inventory.last_modified(UPLOADS, key) is None
        await inventory.delete(UPLOADS, key)  # a missing key is no error


async def test_a_failed_delete_is_counted_and_the_pass_goes_on(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    permit: SweepPermit,
) -> None:
    tenant = new_tenant()
    inventory = Inventory()
    stuck = inventory.add(UPLOADS, _key(tenant, 40))
    gone = inventory.add(UPLOADS, _key(tenant, 41))
    inventory.fail_delete.add(stuck)
    report = await sweep_orphans(
        sessions_for("maintenance"),
        inventory,
        UPLOADS,
        mode="delete",
        permit=permit,
        grace_s=GRACE_S,
        now=NOW,
    )
    assert (report.failed, report.deleted) == (1, 1)
    assert inventory.deleted == [(UPLOADS, gone)]


async def test_only_the_two_object_buckets_are_swept(sessions_for: SessionsFor) -> None:
    with pytest.raises(ValueError, match="no orphan sweep"):
        await sweep_orphans(sessions_for("maintenance"), Inventory(), "elsewhere")


# -- the guard's refusal, as the writers answer it (review of wave 11) --------------------------


def _tombstone(admin_sql: psycopg.Connection, tenant: UUID, key: str, age_s: float) -> None:
    admin_sql.execute(
        "INSERT INTO swept_objects (tenant_id, bucket, blob_key, swept_at)"
        " VALUES (%s, %s, %s, now() - make_interval(secs => %s))",
        (tenant, UPLOADS, key, age_s),
    )


async def test_an_upload_refused_by_the_guard_is_a_503_with_retry_after(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """POST /documents, end to end: the bytes' object was swept 100 s ago, so the guard refuses
    the row. The answer is a 503 that says why and when to send again (the rest of the window),
    not "database unavailable", and no document exists. Once the window is over the same
    upload goes in."""
    tenant = new_tenant()
    data = b"\x89PNG\r\n\x1a\n" + uuid4().bytes
    key = f"{tenant}/{sha256_hex(data)}"
    _tombstone(admin_sql, tenant, key, 100)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        refused = await client.post("/documents", files={"file": ("r.png", data, "image/png")})
        assert refused.status_code == 503, refused.text
        assert "orphan sweep" in refused.json()["detail"]
        wait = int(refused.headers["retry-after"])
        assert maintenance.SWEPT_WINDOW_S - 100 - 10 <= wait <= maintenance.SWEPT_WINDOW_S - 100
        held = admin_sql.execute(
            "SELECT count(*) FROM documents WHERE object_key = %s", (key,)
        ).fetchone()
        assert held == (0,)

        # Negative: past the window the guard lets it through.
        admin_sql.execute(
            "UPDATE swept_objects SET swept_at = now() - make_interval(secs => %s)"
            " WHERE blob_key = %s",
            (maintenance.SWEPT_WINDOW_S + 1, key),
        )
        stored = await client.post("/documents", files={"file": ("r.png", data, "image/png")})
        assert stored.status_code == 201, stored.text


def test_only_the_guards_own_refusal_counts_as_a_swept_object() -> None:
    """Negative: another 40001 (a real serialization failure) or another error with the same
    text keeps its own handling."""

    class Diag:
        def __init__(self, primary: str) -> None:
            self.message_primary = primary

    class Orig(Exception):
        def __init__(self, sqlstate: str, primary: str) -> None:
            self.sqlstate = sqlstate
            self.diag = Diag(primary)

    guard = "the orphan sweep removed this object; store it again and retry"
    assert maintenance.is_swept_refusal(Orig("40001", guard))
    assert not maintenance.is_swept_refusal(Orig("40001", "could not serialize access"))
    assert not maintenance.is_swept_refusal(Orig("23505", guard))
    assert not maintenance.is_swept_refusal(ValueError("no sqlstate"))


async def test_the_scheduled_pass_prunes_old_records_of_tenants_it_never_visits(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    permit: SweepPermit,
) -> None:
    """Review of wave 11: a claim prunes only its own tenant's records (RLS), so a tenant with
    no orphans left would keep its records for good. The scheduled pass prunes every tenant's
    records older than twice the window, and keeps younger ones."""
    quiet, recent = new_tenant(), new_tenant()
    old_key, young_key = _key(quiet, 70), _key(recent, 71)
    _tombstone(admin_sql, quiet, old_key, 2 * maintenance.SWEPT_WINDOW_S + 60)
    _tombstone(admin_sql, recent, young_key, 10)
    await sweep_orphan_buckets(sessions_for("maintenance"), Inventory(), OrphanCursors(), permit)
    left = admin_sql.execute(
        "SELECT blob_key FROM swept_objects WHERE blob_key IN (%s, %s)", (old_key, young_key)
    ).fetchall()
    assert [r[0] for r in left] == [young_key]


async def test_the_prune_is_one_statement_across_tenants_and_keeps_the_guard_window(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Follow-up 319: `prune_swept_objects` deletes every tenant's old records through
    `intake_prune_swept_objects`, with no tenant set, and counts them. Negative: the function
    refuses to keep less than the guard's window, a record inside the window survives even
    an asked-for short keep, and no other role may call it."""
    tenants = [new_tenant() for _ in range(3)]
    old = [_key(t, 80 + i) for i, t in enumerate(tenants)]
    for tenant, key in zip(tenants, old, strict=True):
        _tombstone(admin_sql, tenant, key, 2 * maintenance.SWEPT_WINDOW_S + 60)
    young = _key(tenants[0], 90)
    _tombstone(admin_sql, tenants[0], young, maintenance.SWEPT_WINDOW_S - 30)
    assert await maintenance.prune_swept_objects(sessions_for("maintenance")) >= len(old)
    left = admin_sql.execute(
        "SELECT blob_key FROM swept_objects WHERE blob_key = ANY(%s)", ([*old, young],)
    ).fetchall()
    assert [r[0] for r in left] == [young]

    with pytest.raises(DBAPIError, match="at least the guard window"):
        async with sessions_for("maintenance")() as session:
            await session.execute(
                text("SELECT intake_prune_swept_objects(:k)"),
                {"k": maintenance.SWEPT_WINDOW_S - 1},
            )
    async with sessions_for("maintenance")() as session, session.begin():
        await session.execute(
            text("SELECT intake_prune_swept_objects(:k)"), {"k": maintenance.SWEPT_WINDOW_S}
        )
    assert admin_sql.execute(
        "SELECT count(*) FROM swept_objects WHERE blob_key = %s", (young,)
    ).fetchone() == (1,)
    for role in ("api", "importer", "parse_driver"):
        async with sessions_for(role)() as session:
            with pytest.raises(DBAPIError, match="permission denied"):
                await session.execute(text("SELECT intake_prune_swept_objects(600)"))


# -- the sweep permit and other databases' keys (review of the e2e slice, H1 and M1) ------------


@pytest.mark.parametrize(
    "make_permit",
    [
        pytest.param(lambda name: None, id="no-permit"),
        pytest.param(lambda name: SweepPermit(enabled=False, database=name), id="off"),
        pytest.param(lambda name: SweepPermit(enabled=True, database="intake"), id="other-db"),
    ],
)
async def test_a_delete_pass_without_this_databases_permit_deletes_nothing(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    permit: SweepPermit,
    make_permit: Callable[[str], SweepPermit | None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """H1: the store is shared, the fixed tenants exist in every database, so a maintenance
    worker on a scratch or test database must never delete. Off, no permit, or a permit naming
    another database (here the dev one, `intake`): nothing listed, nothing deleted, a warning.
    The same pass with this database's own permit deletes the orphan (the positive case)."""
    assert permit.database != "intake"  # the tests never run on the dev database
    tenant = new_tenant()
    inventory = Inventory()
    orphan = inventory.add(UPLOADS, _key(tenant, 80))
    inventory.add(ARTEFACTS, _key(tenant, 81))
    sessions = sessions_for("maintenance")
    refused = make_permit(permit.database)

    caplog.set_level("WARNING", logger="intake_api.maintenance")
    report = await sweep_orphans(
        sessions, inventory, UPLOADS, mode="delete", permit=refused, grace_s=GRACE_S, now=NOW
    )
    assert report.refused is not None and "refused, nothing deleted" in caplog.text
    assert (report.scanned, report.deleted) == (0, 0)
    reports = await sweep_orphan_buckets(sessions, inventory, OrphanCursors(), refused)
    assert [r.deleted for r in reports] == [0, 0]
    assert inventory.deleted == []

    allowed = await sweep_orphans(
        sessions, inventory, UPLOADS, mode="delete", permit=permit, grace_s=GRACE_S, now=NOW
    )
    assert allowed.refused is None and inventory.deleted == [(UPLOADS, orphan)]


async def test_report_mode_needs_no_permit(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID]
) -> None:
    inventory = Inventory()
    inventory.add(UPLOADS, _key(new_tenant(), 82))
    report = await sweep_orphans(
        sessions_for("maintenance"), inventory, UPLOADS, grace_s=GRACE_S, now=NOW
    )
    assert (report.refused, report.orphans, inventory.deleted) == (None, 1, [])


async def test_keys_of_tenants_this_database_lacks_are_foreign_and_the_pass_completes(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    permit: SweepPermit,
) -> None:
    """M1: the store holds other databases' objects under tenants this one doesn't have. Their
    claim would break the `swept_objects` foreign key and end the pass; instead they are
    counted as `foreign` and left, and the rest of both buckets is still swept."""
    mine, absent = new_tenant(), uuid4()
    inventory = Inventory()
    theirs_upload = inventory.add(UPLOADS, _key(absent, 90))
    theirs_artefact = inventory.add(ARTEFACTS, _key(absent, 91))
    upload = inventory.add(UPLOADS, _key(mine, 92))
    artefact = inventory.add(ARTEFACTS, _key(mine, 93))
    reports = await sweep_orphan_buckets(
        sessions_for("maintenance"), inventory, OrphanCursors(), permit
    )
    by_bucket = {r.bucket: r for r in reports}
    assert [(b, r.foreign, r.deleted, r.failed) for b, r in by_bucket.items()] == [
        (UPLOADS, 1, 1, 0),
        (ARTEFACTS, 1, 1, 0),
    ]
    assert set(inventory.deleted) == {(UPLOADS, upload), (ARTEFACTS, artefact)}
    assert theirs_upload in inventory.objects[UPLOADS]
    assert theirs_artefact in inventory.objects[ARTEFACTS]


async def test_a_claim_that_fails_in_the_database_is_counted_and_the_pass_goes_on(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    permit: SweepPermit,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1: a database error on one key's claim (a tenant removed after the listing, say) is
    one failure, not the end of the pass."""
    tenant = new_tenant()
    inventory = Inventory()
    stuck = inventory.add(UPLOADS, _key(tenant, 94))
    gone = inventory.add(UPLOADS, _key(tenant, 95))
    real_claim = maintenance._claim_for_delete

    async def claim(sessions: object, bucket: str, tenant_id: UUID, key: str) -> bool:
        if key == stuck:
            raise DBAPIError("INSERT", {}, psycopg.errors.ForeignKeyViolation("no tenant"))
        return await real_claim(sessions, bucket, tenant_id, key)  # type: ignore[arg-type]

    monkeypatch.setattr(maintenance, "_claim_for_delete", claim)
    report = await sweep_orphans(
        sessions_for("maintenance"),
        inventory,
        UPLOADS,
        mode="delete",
        permit=permit,
        grace_s=GRACE_S,
        now=NOW,
    )
    assert (report.failed, report.deleted) == (1, 1)
    assert inventory.deleted == [(UPLOADS, gone)]


async def test_a_tenant_whose_rows_cannot_be_read_is_counted_failed_and_kept(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    permit: SweepPermit,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A database error reading one tenant's rows (`_held`) counts that tenant's keys as
    failed and deletes none of them (unread rows prove nothing); the next tenant is swept."""
    unread, other = new_tenant(), new_tenant()
    inventory = Inventory()
    kept = [inventory.add(UPLOADS, _key(unread, n)) for n in (96, 97)]
    gone = inventory.add(UPLOADS, _key(other, 98))
    real_held = maintenance._held

    async def held(sessions: object, bucket: str, tenant_id: UUID, keys: list[str]) -> set[str]:
        if tenant_id == unread:
            raise DBAPIError("SELECT", {}, psycopg.errors.QueryCanceled("statement timeout"))
        return await real_held(sessions, bucket, tenant_id, keys)  # type: ignore[arg-type]

    monkeypatch.setattr(maintenance, "_held", held)
    report = await sweep_orphans(
        sessions_for("maintenance"),
        inventory,
        UPLOADS,
        mode="delete",
        permit=permit,
        grace_s=GRACE_S,
        now=NOW,
    )
    assert (report.failed, report.orphans, report.deleted) == (2, 1, 1)
    assert inventory.deleted == [(UPLOADS, gone)]
    assert all(k in inventory.objects[UPLOADS] for k in kept)


def test_the_sweep_settings_default_to_on_for_the_dev_database_and_are_validated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from secrets import token_hex

    from pydantic import SecretStr, ValidationError

    from intake_api.settings import Settings
    from intake_api.worker import orphan_sweep_off

    for name in ("INTAKE_ORPHAN_SWEEP", "INTAKE_ORPHAN_SWEEP_DATABASE"):
        monkeypatch.delenv(name, raising=False)
    defaults = Settings()
    assert (defaults.orphan_sweep, defaults.orphan_sweep_database) == ("on", "intake")
    assert SweepPermit.from_settings(defaults) == SweepPermit(enabled=True, database="intake")
    keys = {"s3_access_key_id": SecretStr("k"), "s3_secret_access_key": SecretStr(token_hex(8))}
    keyed = defaults.model_copy(update=keys)
    off = keyed.model_copy(update={"orphan_sweep": "off"})
    assert SweepPermit.from_settings(off).enabled is False
    # The worker doesn't open the store at all when it is off, or without its keys.
    assert orphan_sweep_off(off) == "INTAKE_ORPHAN_SWEEP is off"
    assert orphan_sweep_off(keyed.model_copy(update={"s3_access_key_id": None})) is not None
    assert orphan_sweep_off(keyed) is None
    monkeypatch.setenv("INTAKE_ORPHAN_SWEEP", "yes")
    with pytest.raises(ValidationError):
        Settings()
    monkeypatch.setenv("INTAKE_ORPHAN_SWEEP", "off")
    monkeypatch.setenv("INTAKE_ORPHAN_SWEEP_DATABASE", "")
    with pytest.raises(ValidationError):
        Settings()


# -- the permit fixture refuses a real inventory that isn't wrapped (follow-up 380) -------------


class _RecordingClient:
    """Stands in for the S3 client: records deletes, never reaches the store."""

    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def delete_object(self, *, Bucket: str, Key: str) -> None:  # boto3 argument names
        self.deleted.append(Key)


async def test_with_the_permit_a_real_inventory_deletes_only_through_its_own_prefix(
    permit: SweepPermit,
) -> None:
    """Negative: with the `permit` fixture in use, a real inventory's delete outside
    `OwnPrefixOnly` fails before it reaches the client, and so does one whose key lies outside
    the wrapper's prefix (the wrapper's own check). Positive: inside the prefix the delete goes
    through to the client."""
    tenant = uuid4()
    client = _RecordingClient()
    real = S3ObjectInventory(cast(Any, client))
    with pytest.raises(AssertionError, match="follow-up 380"):
        await real.delete(UPLOADS, f"{tenant}/{'a' * 64}")
    wrapped = OwnPrefixOnly(real, f"{tenant}/")
    with pytest.raises(AssertionError, match="outside this test's tenant"):
        await wrapped.delete(UPLOADS, f"{uuid4()}/{'b' * 64}")
    assert client.deleted == []
    await wrapped.delete(UPLOADS, f"{tenant}/{'c' * 64}")
    assert client.deleted == [f"{tenant}/{'c' * 64}"]
    # The wrapper's prefix doesn't outlive its own call.
    with pytest.raises(AssertionError, match="follow-up 380"):
        await real.delete(UPLOADS, f"{tenant}/{'d' * 64}")
