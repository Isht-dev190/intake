"""The orphan sweep (follow-up 18; `maintenance.sweep_orphans`), against real Postgres as the
`maintenance` role. The object store side is an in-memory inventory: ADR 0013 gives no service
list rights and `maintenance` no object-store keys, so no real key could run it yet."""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID

import psycopg
import pytest

from intake_api.blobstore import ARTEFACTS, UPLOADS, BlobUnavailableError
from intake_api.maintenance import StoredObject, sweep_orphans
from tests.conftest import SessionsFor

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
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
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
        sessions, inventory, UPLOADS, mode="delete", grace_s=GRACE_S, now=NOW
    )
    assert inventory.deleted == [(UPLOADS, orphan)]
    assert (report.scanned, report.orphans, report.deleted) == (5, 1, 1)
    assert (report.recent, report.unrecognised, report.spared, report.failed) == (1, 1, 0, 0)
    assert report.next_start_after is None
    assert {live, recent, theirs_live} <= set(inventory.objects[UPLOADS])

    # Idempotent: the next pass finds nothing more.
    again = await sweep_orphans(
        sessions, inventory, UPLOADS, mode="delete", grace_s=GRACE_S, now=NOW
    )
    assert (again.orphans, again.deleted) == (0, 0)
    assert inventory.deleted == [(UPLOADS, orphan)]

    # Once past its grace period, the recent orphan goes too.
    later = await sweep_orphans(
        sessions, inventory, UPLOADS, mode="delete", grace_s=GRACE_S, now=NOW + timedelta(hours=2)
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
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    inventory = Inventory()
    held = inventory.add(ARTEFACTS, _key(tenant, 10))
    # Held only by a documents row, which keeps uploads, not artefacts.
    by_document = inventory.add(ARTEFACTS, _key(tenant, 11))
    document_id = _document(admin_sql, tenant, by_document)
    _artefact(admin_sql, tenant, document_id, held)

    report = await sweep_orphans(
        sessions_for("maintenance"), inventory, ARTEFACTS, mode="delete", grace_s=GRACE_S, now=NOW
    )
    assert inventory.deleted == [(ARTEFACTS, by_document)]
    assert report.deleted == 1
    assert held in inventory.objects[ARTEFACTS]


async def test_a_pass_is_bounded_and_the_next_resumes_from_its_cursor(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID]
) -> None:
    tenant = new_tenant()
    inventory = Inventory()
    keys = [inventory.add(UPLOADS, _key(tenant, 20 + i)) for i in range(5)]
    sessions = sessions_for("maintenance")
    bounds = {"mode": "delete", "grace_s": GRACE_S, "now": NOW, "scan_limit": 3, "delete_limit": 2}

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
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """The race the last look narrows: an upload of the same bytes after the listing."""
    tenant = new_tenant()
    inventory = Inventory()
    rewritten = inventory.add(UPLOADS, _key(tenant, 30))
    claimed = inventory.add(UPLOADS, _key(tenant, 31))
    inventory.on_look[rewritten] = lambda: inventory.add(UPLOADS, rewritten, NOW)
    inventory.on_look[claimed] = lambda: _document(admin_sql, tenant, claimed)

    report = await sweep_orphans(
        sessions_for("maintenance"), inventory, UPLOADS, mode="delete", grace_s=GRACE_S, now=NOW
    )
    assert (report.orphans, report.spared, report.deleted) == (2, 2, 0)
    assert inventory.deleted == []


async def test_an_upload_landing_between_the_age_check_and_the_row_check_is_spared(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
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
        sessions_for("maintenance"), inventory, UPLOADS, mode="delete", grace_s=GRACE_S, now=NOW
    )
    assert (report.orphans, report.spared, report.deleted) == (1, 1, 0)
    assert key in inventory.objects[UPLOADS] and inventory.deleted == []


@pytest.mark.xfail(
    strict=True,
    reason="follow-up 18: the delete is not conditional, so a row committed after the row"
    " check loses its object; fix before the sweep is scheduled",
)
async def test_a_put_and_row_landing_after_the_last_checks_lose_their_object(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    inventory = Inventory()
    key = inventory.add(UPLOADS, _key(tenant, 33))

    def upload_again() -> None:  # after the age check and the row check, before the delete
        inventory.add(UPLOADS, key, NOW)
        _document(admin_sql, tenant, key)

    inventory.on_delete[key] = upload_again
    await sweep_orphans(
        sessions_for("maintenance"), inventory, UPLOADS, mode="delete", grace_s=GRACE_S, now=NOW
    )
    assert key in inventory.objects[UPLOADS]  # the live document's upload is still there


async def test_a_failed_delete_is_counted_and_the_pass_goes_on(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID]
) -> None:
    tenant = new_tenant()
    inventory = Inventory()
    stuck = inventory.add(UPLOADS, _key(tenant, 40))
    gone = inventory.add(UPLOADS, _key(tenant, 41))
    inventory.fail_delete.add(stuck)
    report = await sweep_orphans(
        sessions_for("maintenance"), inventory, UPLOADS, mode="delete", grace_s=GRACE_S, now=NOW
    )
    assert (report.failed, report.deleted) == (1, 1)
    assert inventory.deleted == [(UPLOADS, gone)]


async def test_only_the_two_object_buckets_are_swept(sessions_for: SessionsFor) -> None:
    with pytest.raises(ValueError, match="no orphan sweep"):
        await sweep_orphans(sessions_for("maintenance"), Inventory(), "elsewhere")
