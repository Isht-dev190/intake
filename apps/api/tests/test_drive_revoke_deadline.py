"""A disconnect's revoke has a deadline (follow-up 174): the Drive poller is opt-in, so with none
running the refresh token would stay in `drive_tokens` for good. The disconnect stores the
deadline (`revoke_deadline_at`, the API's `revoke_deadline_s` after it; migration 0034). Past
it the API deletes the token unrevoked the next time the tenant's status is read or a
connection started, and the maintenance worker's pass ends every tenant's
(`maintenance.expire_drive_revokes`, reading the row, no setting); since migration 0033 such a
revoke is `expired` (follow-up 490), not `failed`.
Real Postgres; Google is the scripted transport of `test_drive` and is never reached here."""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from uuid import UUID

import psycopg
import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import intake_api.drive as drive_module
from intake_api import maintenance, observability
from intake_api.blobstore import S3BlobStore
from intake_api.drive import REVOKE_DEADLINE_CLASS, DriveSettings
from tests.conftest import SessionsFor
from tests.test_drive import FakeGoogle, _api, _connect, _poller, _revoke_status, _tokens

pytestmark = pytest.mark.anyio

STATUS = "/integrations/google-drive"


def _disconnected_ago(admin: psycopg.Connection, connection_id: UUID, seconds: int) -> None:
    """Move the disconnect `seconds` into the past, and its stored deadline with it: the gap
    between them is what the disconnect fixed."""
    admin.execute(
        "UPDATE drive_connections SET disconnected_at = now() - make_interval(secs => %s),"
        " revoke_deadline_at = revoke_deadline_at"
        " + ((now() - make_interval(secs => %s)) - disconnected_at)"
        " WHERE id = %s",
        (seconds, seconds, connection_id),
    )


def _stored_deadline_s(admin: psycopg.Connection, connection_id: UUID) -> float | None:
    row = admin.execute(
        "SELECT extract(epoch FROM revoke_deadline_at - disconnected_at) FROM drive_connections"
        " WHERE id = %s",
        (connection_id,),
    ).fetchone()
    assert row is not None
    return None if row[0] is None else float(row[0])


class _Reports:
    """`observability.capture_dead` replaced: each event with its tags."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, str]]] = []

    def __call__(self, exc: BaseException, tags: Mapping[str, str] | None = None) -> None:
        self.events.append((str(exc), dict(tags or {})))


def _error_class(admin: psycopg.Connection, connection_id: UUID) -> str | None:
    row = admin.execute(
        "SELECT last_error_class FROM drive_connections WHERE id = %s", (connection_id,)
    ).fetchone()
    assert row is not None
    return row[0]


async def test_a_revoke_past_its_deadline_deletes_the_token_unrevoked_and_says_so(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reported: list[BaseException] = []
    monkeypatch.setattr(observability, "capture_dead", reported.append)
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete(STATUS)).status_code == 204
        fresh = (await client.get(STATUS)).json()
        _disconnected_ago(admin_sql, connection_id, 86_400 + 60)
        expired = (await client.get(STATUS)).json()
        again = (await client.get(STATUS)).json()
    # Right after the disconnect: pending, with its deadline, and no warning yet.
    assert fresh["connection"]["revoke_status"] == "pending"
    assert fresh["action"] == "connect a Google account"
    disconnected_at = datetime.fromisoformat(fresh["connection"]["disconnected_at"])
    deadline = datetime.fromisoformat(fresh["revoke_deadline_at"])
    assert deadline - disconnected_at == timedelta(seconds=86_400)
    # Past it: the token is gone, nothing was sent to Google, and the status says what to do.
    assert expired["connection"]["revoke_status"] == "expired"
    assert expired["connection"]["last_error_class"] == REVOKE_DEADLINE_CLASS
    assert expired["revoke_deadline_at"] is None
    assert "myaccount.google.com/connections" in expired["action"]
    assert "deadline" in expired["action"]
    assert _tokens(admin_sql, connection_id) == 0
    assert google.revokes() == []
    assert again == expired  # ended once
    assert [str(e) for e in reported] == [REVOKE_DEADLINE_CLASS]


async def test_a_pending_revoke_past_the_warning_time_warns_and_keeps_the_token(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete(STATUS)).status_code == 204
        _disconnected_ago(admin_sql, connection_id, 900 + 60)
        status = (await client.get(STATUS)).json()
    assert status["connection"]["revoke_status"] == "pending"
    assert "still pending" in status["action"]
    assert "Drive poller" in status["action"]
    deadline = datetime.fromisoformat(status["revoke_deadline_at"]).astimezone(UTC)
    assert deadline.strftime("%Y-%m-%d %H:%M") in status["action"]
    assert _tokens(admin_sql, connection_id) == 1


async def test_a_revoke_a_poller_holds_is_left_to_it_until_its_lease_lapses(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Negative: past the deadline, a revoke a poller is working on (a live lease) is not ended
    under it; once its lease lapses without an end, the deadline applies."""
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete(STATUS)).status_code == 204
        _disconnected_ago(admin_sql, connection_id, 2 * 86_400)
        admin_sql.execute(
            "UPDATE drive_connections SET poll_lease = gen_random_uuid(),"
            " next_poll_at = now() + interval '10 minutes' WHERE id = %s",
            (connection_id,),
        )
        held = (await client.get(STATUS)).json()
        tokens_held = _tokens(admin_sql, connection_id)
        admin_sql.execute(
            "UPDATE drive_connections SET next_poll_at = now() - interval '1 second' WHERE id = %s",
            (connection_id,),
        )
        lapsed = (await client.get(STATUS)).json()
    assert held["connection"]["revoke_status"] == "pending"
    assert tokens_held == 1
    assert lapsed["connection"]["revoke_status"] == "expired"
    assert _tokens(admin_sql, connection_id) == 0


async def test_an_expired_revoke_is_not_sent_by_a_poller_that_starts_later(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete(STATUS)).status_code == 204
        _disconnected_ago(admin_sql, connection_id, 86_400 + 1)
        assert (await client.get(STATUS)).status_code == 200
    async with _poller(sessions_for, store_for("api"), google) as poller:
        assert (tenant, connection_id) not in await poller.due()
        assert (await poller.poll(tenant, connection_id)).outcome == "not_due"
    assert google.revokes() == []
    assert _revoke_status(admin_sql, connection_id) == "expired"


async def test_starting_a_connection_also_ends_an_overdue_revoke(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete(STATUS)).status_code == 204
        _disconnected_ago(admin_sql, connection_id, 86_400 + 1)
        assert (await client.post(f"{STATUS}/connect")).status_code == 200
    assert _revoke_status(admin_sql, connection_id) == "expired"
    assert _error_class(admin_sql, connection_id) == REVOKE_DEADLINE_CLASS
    assert _tokens(admin_sql, connection_id) == 0


async def test_one_tenant_reading_its_status_never_ends_another_tenants_revoke(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Negative (RLS): the expiry runs in the reading tenant's session only."""
    first, second = new_tenant(), new_tenant()
    google_a, google_b = FakeGoogle(), FakeGoogle()
    async with _api(second, google_b) as client:
        other = await _connect(client, google_b)
        assert (await client.delete(STATUS)).status_code == 204
    _disconnected_ago(admin_sql, other, 86_400 + 1)
    async with _api(first, google_a) as client:
        assert (await client.get(STATUS)).status_code == 200
    assert _revoke_status(admin_sql, other) == "pending"
    assert _tokens(admin_sql, other) == 1


async def test_a_custom_deadline_applies(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    settings = DriveSettings(revoke_deadline_s=3600, revoke_warn_s=600)
    async with _api(tenant, google, settings=settings) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete(STATUS)).status_code == 204
        _disconnected_ago(admin_sql, connection_id, 1800)
        warned = (await client.get(STATUS)).json()
        _disconnected_ago(admin_sql, connection_id, 3601)
        ended = (await client.get(STATUS)).json()
    assert "still pending" in warned["action"]
    assert ended["connection"]["revoke_status"] == "expired"


@pytest.mark.parametrize("values", [{"revoke_deadline_s": 0}, {"revoke_warn_s": 10}])
def test_the_deadline_settings_are_bounded(values: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        DriveSettings(**values)


async def test_a_revoke_a_poller_put_back_in_backoff_is_left_to_it(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Negative (wave 14 review): a transient revoke failure clears the lease and sets a retry
    time ahead (`Poller._revoke`); past the deadline the API must not take it from the poller
    that would retry it. Once that retry time has passed with no poller, the deadline applies,
    and the status says no poller finished the revoke."""
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete(STATUS)).status_code == 204
        _disconnected_ago(admin_sql, connection_id, 2 * 86_400)
        admin_sql.execute(
            "UPDATE drive_connections SET poll_lease = NULL, consecutive_failures = 1,"
            " last_error_class = 'GoogleUnavailable',"
            " next_poll_at = now() + interval '5 minutes' WHERE id = %s",
            (connection_id,),
        )
        backoff = (await client.get(STATUS)).json()
        tokens_in_backoff = _tokens(admin_sql, connection_id)
        admin_sql.execute(
            "UPDATE drive_connections SET next_poll_at = now() - interval '1 second' WHERE id = %s",
            (connection_id,),
        )
        lapsed = (await client.get(STATUS)).json()
    assert backoff["connection"]["revoke_status"] == "pending"
    assert tokens_in_backoff == 1
    assert lapsed["connection"]["revoke_status"] == "expired"
    assert lapsed["connection"]["last_error_class"] == REVOKE_DEADLINE_CLASS
    assert "no Drive poller finished the revoke" in lapsed["action"]
    assert _tokens(admin_sql, connection_id) == 0


async def test_an_expiry_is_reported_once_even_when_the_connect_that_ran_it_is_refused(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative (wave 14 review): the expiry commits in its own transaction before the connect's
    own work, so a connect refused afterwards (here: too many pending attempts, a 429) neither
    rolls the expiry back after it was reported nor reports it again on the next visit."""
    reported: list[BaseException] = []
    monkeypatch.setattr(observability, "capture_dead", reported.append)
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete(STATUS)).status_code == 204
        _disconnected_ago(admin_sql, connection_id, 86_400 + 1)
        monkeypatch.setattr(drive_module, "MAX_PENDING_STATES", 0)
        assert (await client.post(f"{STATUS}/connect")).status_code == 429
        assert (await client.post(f"{STATUS}/connect")).status_code == 429
        status = (await client.get(STATUS)).json()
    assert _revoke_status(admin_sql, connection_id) == "expired"
    assert _tokens(admin_sql, connection_id) == 0
    assert status["connection"]["last_error_class"] == REVOKE_DEADLINE_CLASS
    assert [str(e) for e in reported] == [REVOKE_DEADLINE_CLASS]


# -- follow-up 174: the maintenance worker's pass over every tenant ---------------------------


async def test_the_maintenance_pass_ends_every_tenants_overdue_revoke_and_no_other(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two tenants that never open the Drive screen again have their overdue revokes ended by
    `maintenance.expire_drive_revokes` (no Google call, tokens deleted, `expired`), with one
    Sentry event for the pass carrying the count (review L2), not one per connection.
    Negative: a revoke still inside its deadline, and one a poller holds (a live lease), keep
    their tokens; a second pass ends nothing and reports nothing."""
    reported = _Reports()
    monkeypatch.setattr(observability, "capture_dead", reported)
    overdue: list[UUID] = []
    kept: list[UUID] = []
    google = FakeGoogle()
    for age, held in ((86_400 + 60, False), (2 * 86_400, False), (600, False), (2 * 86_400, True)):
        tenant = new_tenant()
        async with _api(tenant, google) as client:
            connection_id = await _connect(client, google)
            assert (await client.delete(STATUS)).status_code == 204
        _disconnected_ago(admin_sql, connection_id, age)
        if held:
            admin_sql.execute(
                "UPDATE drive_connections SET poll_lease = gen_random_uuid(),"
                " next_poll_at = now() + interval '10 minutes' WHERE id = %s",
                (connection_id,),
            )
        (overdue if age > 86_400 and not held else kept).append(connection_id)

    ended = await maintenance.expire_drive_revokes(sessions_for("maintenance"))
    assert sorted(c for _, c in ended if c in overdue + kept) == sorted(overdue)
    for connection_id in overdue:
        assert _revoke_status(admin_sql, connection_id) == "expired"
        assert _error_class(admin_sql, connection_id) == REVOKE_DEADLINE_CLASS
        assert _tokens(admin_sql, connection_id) == 0
    for connection_id in kept:
        assert _revoke_status(admin_sql, connection_id) == "pending"
        assert _tokens(admin_sql, connection_id) == 1
    assert google.revokes() == []
    assert reported.events == [
        (REVOKE_DEADLINE_CLASS, {"task": "drive_revokes", "expired_count": str(len(ended))})
    ]
    again = await maintenance.expire_drive_revokes(sessions_for("maintenance"))
    assert not {c for _, c in again} & set(overdue + kept)
    if not again:
        assert len(reported.events) == 1


async def test_a_long_api_deadline_fixed_at_disconnect_binds_the_maintenance_pass(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review M2: an API with a 7-day deadline stores it at the disconnect; the maintenance
    pass, with no Drive setting in its environment (or a short one), honours it: two days on
    the revoke stays pending, and only past the seven days is it ended. A later change of the
    API's setting moves only new disconnects."""
    monkeypatch.delenv("INTAKE_DRIVE_REVOKE_DEADLINE_S", raising=False)
    monkeypatch.setattr(observability, "capture_dead", _Reports())
    tenant, google = new_tenant(), FakeGoogle()
    week = 7 * 86_400
    async with _api(tenant, google, settings=DriveSettings(revoke_deadline_s=week)) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete(STATUS)).status_code == 204
        status = (await client.get(STATUS)).json()
    assert _stored_deadline_s(admin_sql, connection_id) == week
    deadline = datetime.fromisoformat(status["revoke_deadline_at"])
    disconnected_at = datetime.fromisoformat(status["connection"]["disconnected_at"])
    assert deadline - disconnected_at == timedelta(seconds=week)
    assert status["connection"]["revoke_deadline_at"] == status["revoke_deadline_at"]

    _disconnected_ago(admin_sql, connection_id, 2 * 86_400)
    monkeypatch.setenv("INTAKE_DRIVE_REVOKE_DEADLINE_S", "600")  # ignored: the row decides
    ended = await maintenance.expire_drive_revokes(sessions_for("maintenance"))
    assert (tenant, connection_id) not in ended
    assert _revoke_status(admin_sql, connection_id) == "pending"
    # The API's status reads the stored deadline too, whatever its own setting is now.
    async with _api(tenant, google, settings=DriveSettings(revoke_deadline_s=600)) as client:
        later = (await client.get(STATUS)).json()
    assert later["connection"]["revoke_status"] == "pending"
    assert _tokens(admin_sql, connection_id) == 1

    _disconnected_ago(admin_sql, connection_id, week + 60)
    ended = await maintenance.expire_drive_revokes(sessions_for("maintenance"))
    assert (tenant, connection_id) in ended
    assert _revoke_status(admin_sql, connection_id) == "expired"
    assert _tokens(admin_sql, connection_id) == 0


async def test_the_stored_deadline_has_a_floor_and_every_pending_revoke_has_one(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """Negative: the floor of 600 s is on the column (migration 0034's CHECK), so no writer can
    store a deadline that ends a revoke sooner after its disconnect, and a pending revoke
    can't be left with no deadline at all. `maintenance` itself still has no right on
    `drive_tokens` or `drive_connections`, and no other role may call the pass."""
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete(STATUS)).status_code == 204
    for value in (
        "disconnected_at + interval '599 seconds'",
        "disconnected_at - interval '1 second'",
        "NULL",
    ):
        with pytest.raises(psycopg.errors.CheckViolation):
            admin_sql.execute(
                f"UPDATE drive_connections SET revoke_deadline_at = {value} WHERE id = %s",  # noqa: S608
                (connection_id,),
            )
    admin_sql.execute(
        "UPDATE drive_connections SET revoke_deadline_at = disconnected_at"
        " + interval '600 seconds' WHERE id = %s",
        (connection_id,),
    )
    assert _stored_deadline_s(admin_sql, connection_id) == 600
    for table in ("drive_tokens", "drive_connections"):
        async with sessions_for("maintenance")() as session:
            with pytest.raises(DBAPIError, match="permission denied"):
                await session.execute(text(f"SELECT count(*) FROM {table}"))  # noqa: S608
    for role in ("api", "deliver", "extract"):
        async with sessions_for(role)() as session:
            with pytest.raises(DBAPIError, match="permission denied"):
                await session.execute(text("SELECT * FROM intake_expire_drive_revokes()"))
