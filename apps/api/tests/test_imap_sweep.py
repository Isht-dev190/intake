"""IMAP follow-ups 196, 197 (the API read) and 198, against real Postgres and SeaweedFS, with
the mail server scripted as in test_imap.py: no connection leaves the machine. Every message,
address and password here is synthetic (example.com / example.test)."""

import random
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest

from intake_api import imap, schema
from intake_api.app import create_app
from intake_api.blobstore import S3BlobStore
from intake_api.imap import (
    ImapError,
    ImapSettings,
    MailboxConfig,
    MailboxPoller,
)
from tests.conftest import SessionsFor, api_settings
from tests.test_imap import (
    PASSWORD,
    FakeServer,
    FakeSession,
    _documents,
    _mailbox,
    _make_due,
    _messages,
    _receipt,
    _row,
)

pytestmark = pytest.mark.anyio


@dataclass
class FlakyServer(FakeServer):
    """A FakeServer whose STORE \\Seen fails as scripted, then calls `on_seen` once it worked."""

    seen_errors: list[ImapError] = field(default_factory=list)
    on_seen: Callable[[int], None] | None = None
    on_move: Callable[[int], None] | None = None

    def connect(
        self, mailbox: MailboxConfig, password: str, settings: ImapSettings, deadline: float
    ) -> FakeSession:
        if self.connect_errors:
            raise self.connect_errors.pop(0)
        self.logins.append(password)
        return FlakySession(self)


class FlakySession(FakeSession):
    def mark_seen(self, uid: int) -> None:
        server = self.server
        assert isinstance(server, FlakyServer)
        if server.seen_errors:
            raise server.seen_errors.pop(0)
        super().mark_seen(uid)
        if server.on_seen is not None:
            server.on_seen(uid)

    def move(self, uid: int, folder: str) -> None:
        """As a server's MOVE does: the message leaves the polled folder."""
        server = self.server
        assert isinstance(server, FlakyServer)
        super().move(uid, folder)
        del server.messages[uid], server.flags[uid]
        if server.on_move is not None:
            server.on_move(uid)


@pytest.fixture
def poller_for(
    sessions_for: SessionsFor, store_for: Callable[[str], S3BlobStore], tmp_path: Path
) -> Callable[[FakeServer], MailboxPoller]:
    (tmp_path / "password").write_text(PASSWORD + "\n", encoding="utf-8", newline="\n")

    def make(server: FakeServer) -> MailboxPoller:
        return MailboxPoller(
            sessions_for("api"),
            store_for("api"),
            api_settings(),
            ImapSettings(config_dir=tmp_path),
            connector=server.connect,
            rng=random.Random(7),
        )

    return make


# -- follow-up 196: flag or move before the record -----------------------------------------


async def test_a_flag_lost_to_a_dropped_connection_is_retried_by_the_next_pass(
    poller_for: Callable[[FakeServer], MailboxPoller],
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    """Before the fix the message was recorded and the cursor passed it before the flag, so a
    dropped connection left it unread in the mailbox for good."""
    tenant = new_tenant()
    server = FlakyServer(seen_errors=[ImapError("ProtocolAbort", transient=True)])
    uid = server.add(_receipt(1))
    poller = poller_for(server)

    first = await poller.poll(_mailbox(tenant))
    assert (first.outcome, first.error_class) == ("retrying", "ProtocolAbort")
    assert server.flags[uid] == set()
    assert _messages(admin_sql, tenant) == []  # not recorded: the cursor is still before it
    assert _row(admin_sql, tenant)["last_uid"] == 0
    assert len(_documents(admin_sql, tenant)) == 1  # its attachment was stored

    _make_due(admin_sql, tenant)
    second = await poller.poll(_mailbox(tenant))
    assert (second.outcome, second.taken, second.replayed, second.created) == ("ok", 0, 1, 0)
    assert server.flags[uid] == {"\\Seen"}
    assert _messages(admin_sql, tenant) == [(1001, uid, "replayed", None, 0)]
    assert len(_documents(admin_sql, tenant)) == 1  # replayed by its idempotency key
    assert _row(admin_sql, tenant)["last_uid"] == uid


async def test_a_pass_cut_off_between_the_flag_and_the_record_is_recorded_next_pass(
    poller_for: Callable[[FakeServer], MailboxPoller],
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    """The lease taken from under the pass right after the flag (as a crash would leave it):
    the record rolls back with the cursor, and the next pass reads the message again."""
    tenant = new_tenant()
    server = FlakyServer()
    stolen: list[int] = []

    def steal_the_lease(uid: int) -> None:
        if not stolen:
            stolen.append(uid)
            admin_sql.execute(
                "UPDATE imap_mailboxes SET poll_lease = gen_random_uuid() WHERE tenant_id = %s",
                (tenant,),
            )

    server.on_seen = steal_the_lease
    uid = server.add(_receipt(2))
    poller = poller_for(server)

    first = await poller.poll(_mailbox(tenant))
    assert first.outcome == "lease_lost"
    assert server.flags[uid] == {"\\Seen"} and _messages(admin_sql, tenant) == []

    _make_due(admin_sql, tenant)
    second = await poller.poll(_mailbox(tenant))
    assert (second.outcome, second.replayed) == ("ok", 1)
    assert _messages(admin_sql, tenant) == [(1001, uid, "replayed", None, 0)]
    assert len(_documents(admin_sql, tenant)) == 1


async def test_a_pass_cut_off_between_the_move_and_the_record_creates_nothing_twice(
    poller_for: Callable[[FakeServer], MailboxPoller],
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    """The documented cost of `after: move` (docs/runbooks/imap.md): a pass cut right after the
    move leaves the message out of the folder and unrecorded. Its documents exist once, the
    cursor did not pass it, and the next pass neither reads it again nor duplicates or loses a
    document."""
    tenant = new_tenant()
    server = FlakyServer()
    stolen: list[int] = []

    def steal_the_lease(uid: int) -> None:
        if not stolen:
            stolen.append(uid)
            admin_sql.execute(
                "UPDATE imap_mailboxes SET poll_lease = gen_random_uuid() WHERE tenant_id = %s",
                (tenant,),
            )

    server.on_move = steal_the_lease
    uid = server.add(_receipt(8))
    poller = poller_for(server)
    mailbox = _mailbox(tenant, after="move", move_to="Processed")

    first = await poller.poll(mailbox)
    assert first.outcome == "lease_lost"
    assert server.moved == {uid: "Processed"} and uid not in server.messages
    assert _messages(admin_sql, tenant) == []  # never recorded
    assert _row(admin_sql, tenant)["last_uid"] == 0  # the cursor did not pass it
    documents = _documents(admin_sql, tenant)
    assert len(documents) == 1

    _make_due(admin_sql, tenant)
    second = await poller.poll(mailbox)
    assert (second.outcome, second.taken, second.replayed, second.created) == ("ok", 0, 0, 0)
    assert server.body_fetches == [uid]  # not read again: it is no longer in the folder
    assert _documents(admin_sql, tenant) == documents  # none duplicated, none lost
    assert _messages(admin_sql, tenant) == []


async def test_a_refused_flag_is_counted_and_the_message_is_still_recorded(
    poller_for: Callable[[FakeServer], MailboxPoller],
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    """The negative case: a server that answers NO to the STORE (not transient) does not hold
    the mailbox back; the message is recorded once and left unflagged."""
    tenant = new_tenant()
    server = FlakyServer(seen_errors=[ImapError("FlagRefused", transient=False)])
    uid = server.add(_receipt(3))
    poller = poller_for(server)

    report = await poller.poll(_mailbox(tenant))
    assert (report.outcome, report.taken, report.after_failed) == ("ok", 1, 1)
    assert server.flags[uid] == set()
    assert _messages(admin_sql, tenant) == [(1001, uid, "taken", None, 1)]
    _make_due(admin_sql, tenant)
    again = await poller.poll(_mailbox(tenant))
    assert (again.outcome, again.taken, again.replayed) == ("ok", 0, 0)  # not read again


async def test_a_known_message_is_flagged_before_the_cursor_passes_it(
    poller_for: Callable[[FakeServer], MailboxPoller],
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    """After a UIDVALIDITY reset, a known message whose flag fails transiently is flagged by
    the next pass, not skipped for good."""
    tenant = new_tenant()
    server = FlakyServer()
    server.add(_receipt(4))
    poller = poller_for(server)
    assert (await poller.poll(_mailbox(tenant))).taken == 1

    server.renumber(2002)
    server.seen_errors.append(ImapError("ProtocolAbort", transient=True))
    _make_due(admin_sql, tenant)
    cut = await poller.poll(_mailbox(tenant))
    assert (cut.outcome, cut.cursor_reset) == ("retrying", True)
    [renumbered] = server.messages
    assert server.flags[renumbered] == set()

    _make_due(admin_sql, tenant)
    again = await poller.poll(_mailbox(tenant))
    assert (again.outcome, again.duplicates) == ("ok", 1)
    assert server.flags[renumbered] == {"\\Seen"}
    assert server.body_fetches == [1]  # the known message was never fetched again


# -- follow-up 197: GET /integrations/imap ----------------------------------------------------


@asynccontextmanager
async def _api(tenant: UUID, peer: str = "127.0.0.1") -> AsyncIterator[httpx.AsyncClient]:
    """The API as `create_app` builds it, acting for `tenant` (a loopback caller with no key):
    nothing mounted by hand, so a route app.py does not mount is a 404 here."""
    app = create_app(api_settings(dev_tenant_id=tenant))
    transport = httpx.ASGITransport(app=app, client=(peer, 50000))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client,
    ):
        yield client


def test_the_app_mounts_the_imap_status_read() -> None:
    """The runbook, ADR 0022 and the threat model cite `GET /integrations/imap`: the real app
    serves it (it was built and tested but not mounted, a 404). Read from the app's OpenAPI
    paths: FastAPI includes routers lazily, so `app.routes` does not list their paths."""
    paths = create_app(api_settings()).openapi()["paths"]
    assert "get" in paths["/integrations/imap"]


async def test_the_status_read_shows_counts_and_states_only_for_the_callers_tenant(
    poller_for: Callable[[FakeServer], MailboxPoller],
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    tenant, other = new_tenant(), new_tenant()
    server = FakeServer()
    server.add(_receipt(5))
    server.add(_receipt(6, message_id=None))
    await poller_for(server).poll(_mailbox(tenant))
    other_server = FakeServer()
    other_server.add(_receipt(7))
    await poller_for(other_server).poll(_mailbox(other, name="elsewhere"))

    async with _api(tenant) as client:
        response = await client.get("/integrations/imap")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    [mailbox] = body["mailboxes"]  # the other tenant's mailbox is not in it
    assert mailbox["name"] == "receipts"
    assert (mailbox["status"], mailbox["overdue"], mailbox["action"]) == ("active", False, None)
    assert (mailbox["messages_taken"], mailbox["documents_created"]) == (2, 2)
    assert body["action"] is None
    # Counts and states only: no server, account, folder or cursor value.
    for absent in ("imap.example.test", "receipts@example.test", "INBOX", PASSWORD):
        assert absent not in response.text
    assert not {"uidvalidity", "last_uid", "poll_lease", "source_hash", "id"} & set(mailbox)


async def test_the_status_read_says_what_to_do_for_a_dead_letter_or_a_stopped_poller(
    poller_for: Callable[[FakeServer], MailboxPoller],
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    tenant = new_tenant()
    server = FakeServer(connect_errors=[ImapError("LoginRefused", transient=False)])
    await poller_for(server).poll(_mailbox(tenant))
    async with _api(tenant) as client:
        failed = (await client.get("/integrations/imap")).json()
    [mailbox] = failed["mailboxes"]
    assert (mailbox["status"], mailbox["last_error_class"]) == ("failed", "LoginRefused")
    assert "python -m intake_api.imap retry receipts" in mailbox["action"]
    assert failed["action"] == mailbox["action"]

    admin_sql.execute(
        "UPDATE imap_mailboxes SET status = 'active', next_poll_at = now() - interval '1 hour'"
        " WHERE tenant_id = %s",
        (tenant,),
    )
    async with _api(tenant) as client:
        stale = (await client.get("/integrations/imap")).json()
    assert stale["mailboxes"][0]["overdue"] is True
    assert "is the IMAP poller running" in stale["action"]

    # Due, but within OVERDUE_S: not overdue (a running poller claims it within a tick).
    _make_due(admin_sql, tenant)
    async with _api(tenant) as client:
        due = (await client.get("/integrations/imap")).json()
    assert (due["mailboxes"][0]["overdue"], due["action"]) == (False, None)


async def test_the_status_read_without_a_mailbox_and_without_a_caller(
    new_tenant: Callable[[], UUID],
) -> None:
    tenant = new_tenant()
    async with _api(tenant) as client:
        body = (await client.get("/integrations/imap")).json()
    assert body["mailboxes"] == []
    assert "no mailbox is configured" in body["action"]

    # The negative case: a caller from another address with no key is refused, as for Drive.
    async with _api(tenant, peer="203.0.113.9") as client:
        response = await client.get("/integrations/imap")
    assert response.status_code == 401
    assert "mailboxes" not in response.text


# -- follow-up 198: the tables live in schema.py ---------------------------------------------


def test_the_imap_tables_are_schema_tables() -> None:
    assert imap.imap_mailboxes is schema.imap_mailboxes
    assert imap.imap_messages is schema.imap_messages
    assert {"imap_mailboxes", "imap_messages"} <= set(schema.metadata.tables)
    [fk] = schema.imap_messages.foreign_key_constraints
    assert [e.target_fullname for e in fk.elements] == [
        "imap_mailboxes.tenant_id",
        "imap_mailboxes.id",
    ]
