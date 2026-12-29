"""IMAP mailbox intake (S6.3, ADR 0022 amendment) against real Postgres and SeaweedFS, with the
mail server replaced by a scripted session: no connection leaves the machine. Every message,
address and password here is synthetic (example.com / example.test)."""

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from pydantic import ValidationError

from intake_api.blobstore import UPLOADS, BlobUnavailableError, S3BlobStore, sha256_hex
from intake_api.imap import (
    FolderState,
    ImapError,
    ImapSettings,
    MailboxConfig,
    MailboxPoller,
    MessageMeta,
    ResponseTooLarge,
    header_hash,
    header_key,
    retry_mailbox,
    sender_allowed,
)
from intake_api.maintenance import SWEPT_WINDOW_S
from tests.conftest import SessionsFor, api_settings
from tests.test_email_intake import PDF, PNG, _attachment, _message

pytestmark = pytest.mark.anyio

PASSWORD = "synthetic-imap-password"  # noqa: S105 (a synthetic test value)


def _receipt(n: int, *, message_id: str | None = "default") -> bytes:
    mid = f"<receipt-{n}@example.com>" if message_id == "default" else message_id
    return _message(_attachment(PNG + str(n).encode(), filename=f"r{n}.png"), message_id=mid)


# The header-only fetch's fields (`ImaplibSession.fetch_meta`; Date and From since follow-up 212).
_META_FIELDS = (b"message-id:", b"date:", b"from:")


def _header_fields(raw: bytes) -> bytes:
    """What a server answers for BODY.PEEK[HEADER.FIELDS (MESSAGE-ID DATE FROM)]: those lines, as
    stored."""
    head = raw.split(b"\n\n", 1)[0].split(b"\n")
    out: list[bytes] = []
    keep = False
    for line in head:
        if line[:1] in (b" ", b"\t"):
            if keep:
                out.append(line)
            continue
        keep = line.lower().startswith(_META_FIELDS)
        if keep:
            out.append(line)
    return b"".join(line + b"\r\n" for line in out) + b"\r\n"


@dataclass
class FakeServer:
    """One folder of one account, scripted. UIDs ascend from 1 as a server assigns them."""

    uidvalidity: int = 1001
    messages: dict[int, bytes] = field(default_factory=dict)
    sizes: dict[int, int] = field(default_factory=dict)  # RFC822.SIZE answers other than len
    flags: dict[int, set[str]] = field(default_factory=dict)
    moved: dict[int, str] = field(default_factory=dict)
    next_uid: int = 1
    # Raised by connect, in order (then connect succeeds).
    connect_errors: list[ImapError] = field(default_factory=list)
    logins: list[str] = field(default_factory=list)
    meta_fetches: list[int] = field(default_factory=list)
    body_fetches: list[int] = field(default_factory=list)
    searches: list[tuple[int, int | None]] = field(default_factory=list)
    selected_readonly: list[bool] = field(default_factory=list)
    closed: int = 0

    def add(self, raw: bytes) -> int:
        uid = self.next_uid
        self.next_uid += 1
        self.messages[uid] = raw
        self.flags[uid] = set()
        return uid

    def renumber(self, uidvalidity: int) -> None:
        """The server rebuilt the folder (RFC 3501 §2.3.1.1): same messages, new UIDs."""
        old = [self.messages[u] for u in sorted(self.messages)]
        self.uidvalidity = uidvalidity
        self.messages, self.flags, self.sizes, self.moved = {}, {}, {}, {}
        self.next_uid = 1
        for raw in old:
            self.add(raw)

    def connect(
        self, mailbox: MailboxConfig, password: str, settings: ImapSettings, deadline: float
    ) -> "FakeSession":
        if self.connect_errors:
            raise self.connect_errors.pop(0)
        self.logins.append(password)
        return FakeSession(self)


@dataclass
class FakeSession:
    server: FakeServer

    def select(self, folder: str, readonly: bool) -> FolderState:
        self.server.selected_readonly.append(readonly)
        return FolderState(self.server.uidvalidity, self.server.next_uid)

    def search(self, low: int, high: int | None) -> list[int]:
        self.server.searches.append((low, high))
        top = high if high is not None else self.server.next_uid
        return [u for u in sorted(self.server.messages) if low <= u <= top]

    def status_uidnext(self, folder: str) -> int | None:
        return self.server.next_uid

    def highest_uid(self) -> int | None:
        return max(self.server.messages, default=None)

    def fetch_meta(self, uid: int) -> MessageMeta | None:
        self.server.meta_fetches.append(uid)
        raw = self.server.messages.get(uid)
        if raw is None:
            return None
        return MessageMeta(self.server.sizes.get(uid, len(raw)), _header_fields(raw))

    def fetch_message(self, uid: int, max_bytes: int) -> bytes | None:
        self.server.body_fetches.append(uid)
        raw = self.server.messages.get(uid)
        if raw is not None and len(raw) > max_bytes:
            raise ResponseTooLarge
        return raw

    def mark_seen(self, uid: int) -> None:
        self.server.flags[uid].add("\\Seen")

    def move(self, uid: int, folder: str) -> None:
        self.server.moved[uid] = folder

    def close(self) -> None:
        self.server.closed += 1


class DownStore:
    """An object store that is unreachable."""

    async def put(self, bucket: str, key: str, data: bytes, content_type: str) -> None:
        raise BlobUnavailableError("synthetic outage")


def _mailbox(tenant: UUID, name: str = "receipts", **overrides: Any) -> MailboxConfig:
    values: dict[str, Any] = {
        "name": name,
        "tenant_id": tenant,
        "host": "imap.example.test",
        "username": "receipts@example.test",
        "password_file": "password",
        # The tests put mail in the folder before the first pass; the default (`new`) would
        # skip it (test_start_new_never_reads_mail_already_in_the_folder).
        "start": "all",
    }
    return MailboxConfig(**(values | overrides))


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    (tmp_path / "password").write_text(PASSWORD + "\n", encoding="utf-8", newline="\n")
    return tmp_path


Make = Callable[..., MailboxPoller]


@pytest.fixture
def make_poller(
    sessions_for: SessionsFor, store_for: Callable[[str], S3BlobStore], config_dir: Path
) -> Make:
    def make(server: FakeServer, store: Any = None, **overrides: Any) -> MailboxPoller:
        imap_fields = {
            k: overrides.pop(k) for k in list(overrides) if k in ImapSettings.model_fields
        }
        return MailboxPoller(
            sessions_for("api"),
            store if store is not None else store_for("api"),
            api_settings(**overrides),
            ImapSettings(config_dir=config_dir, **imap_fields),
            connector=server.connect,
            rng=random.Random(7),
        )

    return make


def _row(admin: psycopg.Connection, tenant: UUID) -> dict[str, Any]:
    cursor = admin.execute(
        "SELECT status, uidvalidity, last_uid, consecutive_failures, last_error_class,"
        " cursor_resets, messages_taken, messages_refused, documents_created, poll_lease,"
        " next_poll_at <= now() AS due FROM imap_mailboxes WHERE tenant_id = %s",
        (tenant,),
    )
    row = cursor.fetchone()
    assert row is not None and cursor.description is not None
    return dict(zip([d.name for d in cursor.description], row, strict=True))


def _messages(admin: psycopg.Connection, tenant: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT uidvalidity, uid, outcome, reason, documents_created FROM imap_messages"
        " WHERE tenant_id = %s ORDER BY uidvalidity, uid",
        (tenant,),
    ).fetchall()


def _documents(admin: psycopg.Connection, tenant: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT source, filename, idempotency_key FROM documents WHERE tenant_id = %s"
        " ORDER BY created_at, filename",
        (tenant,),
    ).fetchall()


def _make_due(admin: psycopg.Connection, tenant: UUID) -> None:
    admin.execute("UPDATE imap_mailboxes SET next_poll_at = now() WHERE tenant_id = %s", (tenant,))


async def test_a_pass_takes_new_messages_once_flags_them_and_a_re_poll_fetches_nothing(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer()
    first = server.add(_receipt(1))
    second = server.add(_message(_attachment(PNG + b"2"), _attachment(PDF, "application/pdf")))
    poller = make_poller(server)

    report = await poller.poll(_mailbox(tenant))

    assert (report.outcome, report.taken, report.created) == ("ok", 2, 3)
    assert server.logins == [PASSWORD]
    assert server.closed == 1
    assert server.selected_readonly == [False]
    documents = _documents(admin_sql, tenant)
    assert len(documents) == 3
    assert {d[0] for d in documents} == {"email"}
    assert all(d[2].startswith("email:m-") for d in documents)
    assert server.flags[first] == {"\\Seen"} and server.flags[second] == {"\\Seen"}
    row = _row(admin_sql, tenant)
    assert (row["status"], row["uidvalidity"], row["last_uid"]) == ("active", 1001, 2)
    assert (row["messages_taken"], row["documents_created"], row["poll_lease"]) == (2, 3, None)
    assert row["due"] is False
    assert _messages(admin_sql, tenant) == [
        (1001, 1, "taken", None, 1),
        (1001, 2, "taken", None, 2),
    ]

    _make_due(admin_sql, tenant)
    again = await poller.poll(_mailbox(tenant))
    assert (again.outcome, again.taken, again.created) == ("ok", 0, 0)
    assert server.body_fetches == [first, second]  # nothing fetched twice
    assert server.meta_fetches == [first, second]
    assert len(_documents(admin_sql, tenant)) == 3


async def test_a_uidvalidity_change_resets_the_cursor_without_duplicates_or_body_fetches(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer()
    server.add(_receipt(1))
    server.add(_message(message_id="<no-receipt@example.com>"))  # refused: no attachments
    poller = make_poller(server)
    assert (await poller.poll(_mailbox(tenant))).taken == 1

    server.renumber(2002)  # the same two messages, now UIDs 1 and 2 under a new UIDVALIDITY
    new = server.add(_receipt(3))
    server.body_fetches.clear()
    _make_due(admin_sql, tenant)
    report = await poller.poll(_mailbox(tenant))

    assert report.cursor_reset is True
    assert (report.taken, report.duplicates, report.created) == (1, 2, 1)
    assert sum(report.refused.values()) == 0  # the refused one is not recorded twice
    assert server.body_fetches == [new]  # known messages are recognised from their headers
    assert len(_documents(admin_sql, tenant)) == 2
    row = _row(admin_sql, tenant)
    assert (row["uidvalidity"], row["last_uid"], row["cursor_resets"]) == (2002, 3, 1)
    assert (row["messages_taken"], row["messages_refused"]) == (2, 1)
    assert _messages(admin_sql, tenant) == [
        (1001, 1, "taken", None, 1),
        (1001, 2, "refused", "no_attachments", 0),
        (2002, 3, "taken", None, 1),
    ]
    assert server.flags[1] == {"\\Seen"}  # the taken copy is flagged again under its new UID
    assert server.flags[2] == set()  # the refused one stays unread for a person


async def test_config_pointing_the_name_at_another_folder_resets_the_cursor(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer()
    server.add(_receipt(1))
    poller = make_poller(server)
    await poller.poll(_mailbox(tenant))
    _make_due(admin_sql, tenant)

    report = await poller.poll(_mailbox(tenant, folder="Receipts"))

    assert report.cursor_reset is True
    assert (report.duplicates, report.created) == (1, 0)
    assert _row(admin_sql, tenant)["cursor_resets"] == 1


async def test_an_oversize_message_is_refused_without_fetching_it_and_recorded_once(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer()
    big = server.add(_receipt(1))
    small = server.add(_receipt(2))
    server.sizes[big] = 10_000_000
    poller = make_poller(server, max_message_bytes=1_000_000)

    report = await poller.poll(_mailbox(tenant))

    assert dict(report.refused) == {"too_large": 1}
    assert report.taken == 1
    assert server.body_fetches == [small]
    assert server.flags[big] == set()
    assert _messages(admin_sql, tenant)[0] == (1001, big, "refused", "too_large", 0)

    server.renumber(1002)
    server.sizes[1] = 10_000_000
    server.body_fetches.clear()
    _make_due(admin_sql, tenant)
    again = await poller.poll(_mailbox(tenant))
    assert sum(again.refused.values()) == 0 and again.duplicates == 2
    assert server.body_fetches == []
    assert [m[2] for m in _messages(admin_sql, tenant)] == ["refused", "taken"]


async def test_an_oversized_message_without_message_id_is_recorded_once_across_a_reset(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Follow-up 195: a message over the size cap with no Message-ID has no key (its body is
    never read), so after a cursor reset it is known by its size and its Date and From hash
    and not recorded again. One with no Date can't be told apart that way: recorded again."""
    tenant = new_tenant()
    server = FakeServer()
    dated = server.add(_message(message_id=None, headers="Date: Mon, 28 Dec 2026 10:00:00 +0000\n"))
    undated = server.add(_message(message_id=None, b="c"))
    server.sizes[dated] = server.sizes[undated] = 10_000_000
    poller = make_poller(server, max_message_bytes=1_000_000)

    first = await poller.poll(_mailbox(tenant))
    assert dict(first.refused) == {"too_large": 2}
    assert server.body_fetches == []

    server.renumber(1002)
    server.sizes[1] = server.sizes[2] = 10_000_000
    _make_due(admin_sql, tenant)
    again = await poller.poll(_mailbox(tenant))
    assert (again.duplicates, dict(again.refused)) == (1, {"too_large": 1})
    assert server.body_fetches == []
    assert [(m[0], m[1], m[3]) for m in _messages(admin_sql, tenant)] == [
        (1001, dated, "too_large"),
        (1001, undated, "too_large"),
        (1002, 2, "too_large"),  # the undated one: no Date, so no stand-in for a key
    ]
    row = _row(admin_sql, tenant)
    assert (row["messages_refused"], row["last_uid"]) == (3, 2)


async def test_a_server_sending_more_than_the_cap_is_refused_and_the_pass_stops(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """RFC822.SIZE says small, the bytes are not: the capped read refuses it (the real session
    raises ResponseTooLarge before reading a literal over its budget, test_imap_transport)."""
    tenant = new_tenant()
    server = FakeServer()
    liar = server.add(_receipt(1))
    after = server.add(_receipt(2))
    server.sizes[liar] = 100
    poller = make_poller(server, max_message_bytes=200)

    report = await poller.poll(_mailbox(tenant))

    assert report.outcome == "partial"  # the connection is unusable after a refused answer
    assert dict(report.refused) == {"too_large": 1}
    assert _row(admin_sql, tenant)["last_uid"] == liar
    assert _row(admin_sql, tenant)["due"] is True
    server.sizes.clear()
    poller.imap = poller.imap.model_copy(update={"max_message_bytes": None})
    again = await poller.poll(_mailbox(tenant))
    assert (again.outcome, again.taken) == ("ok", 1)
    assert server.body_fetches == [liar, after]


async def test_messages_the_intake_refuses_are_recorded_once_with_their_reason(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer()
    server.add(_message(message_id="<a@example.com>"))
    server.add(_message(_attachment(b"not a receipt", "text/csv", "x.csv"), message_id="<b@x>"))
    server.add(b"\xff" * 40 + b"\n")  # no header, no Message-ID: keyed by its bytes
    poller = make_poller(server)

    report = await poller.poll(_mailbox(tenant))

    assert report.taken == 0
    assert dict(report.refused) == {"no_attachments": 2, "no_accepted_attachment": 1}
    assert [m[3] for m in _messages(admin_sql, tenant)] == [
        "no_attachments",
        "no_accepted_attachment",
        "no_attachments",
    ]
    assert all(flags == set() for flags in server.flags.values())
    keys = admin_sql.execute(
        "SELECT message_key FROM imap_messages WHERE tenant_id = %s ORDER BY uid", (tenant,)
    ).fetchall()
    assert keys[0][0].startswith("m-") and keys[2][0].startswith("r-")

    server.renumber(1002)
    server.body_fetches.clear()
    _make_due(admin_sql, tenant)
    again = await poller.poll(_mailbox(tenant))
    assert sum(again.refused.values()) == 0 and again.duplicates == 3
    assert server.body_fetches == [3]  # only the one without a Message-ID is read again
    assert len(_messages(admin_sql, tenant)) == 3


async def test_a_reused_message_id_with_other_content_is_still_read(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """A copy (same Message-ID, same size) is skipped unread; a message reusing the Message-ID
    with a different attachment is fetched and its attachment becomes a document (ADR 0022:
    a reused Message-ID can't hide a different attachment)."""
    tenant = new_tenant()
    server = FakeServer()
    original = _receipt(1, message_id="<same@example.com>")
    server.add(original)
    server.add(original)
    spoof = server.add(_receipt(22, message_id="<same@example.com>"))
    poller = make_poller(server)

    report = await poller.poll(_mailbox(tenant))

    assert (report.taken, report.duplicates, report.created) == (2, 1, 2)
    assert server.body_fetches == [1, spoof]
    assert len(_documents(admin_sql, tenant)) == 2


async def test_a_pass_is_bounded_and_the_next_one_goes_on_at_once(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer()
    for n in range(5):
        server.add(_receipt(n))
    poller = make_poller(server, max_messages_per_pass=2)

    first = await poller.poll(_mailbox(tenant))
    assert (first.outcome, first.taken) == ("partial", 2)
    row = _row(admin_sql, tenant)
    assert (row["last_uid"], row["due"], row["poll_lease"]) == (2, True, None)
    assert [(await poller.poll(_mailbox(tenant))).outcome for _ in range(2)] == ["partial", "ok"]
    assert len(_documents(admin_sql, tenant)) == 5


async def test_an_empty_sparse_uid_range_moves_the_cursor_to_uidnext(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer(next_uid=50_000)  # UIDs 1-49,999 were used and expunged long ago
    poller = make_poller(server, search_window=10_000, max_search_windows=3)

    first = await poller.poll(_mailbox(tenant))
    assert first.outcome == "partial"  # three windows searched, two more to go
    assert _row(admin_sql, tenant)["last_uid"] == 30_000
    uid = server.add(_receipt(1))
    second = await poller.poll(_mailbox(tenant))
    assert (second.outcome, second.taken) == ("ok", 1)
    assert _row(admin_sql, tenant)["last_uid"] == uid
    assert server.searches[:3] == [(1, 10_000), (10_001, 20_000), (20_001, 30_000)]


@dataclass
class NoUidnextSession(FakeSession):
    """A server whose SELECT answer has no UIDNEXT (RFC 3501 requires it). Its STATUS answer
    may carry one (`NoUidnextServer.status_uidnext`); `UID FETCH * (UID)` names the last
    message's UID, or nothing on a server that misbehaves (`fetch_star_empty`)."""

    server: "NoUidnextServer"

    def select(self, folder: str, readonly: bool) -> FolderState:
        self.server.selected_readonly.append(readonly)
        return FolderState(self.server.uidvalidity, None, len(self.server.messages))

    def status_uidnext(self, folder: str) -> int | None:
        self.server.asked.append("status")
        return self.server.next_uid if self.server.status_uidnext else None

    def highest_uid(self) -> int | None:
        self.server.asked.append("fetch *")
        if self.server.fetch_star_empty or not self.server.messages:
            return None
        return max(self.server.messages)


@dataclass
class NoUidnextServer(FakeServer):
    status_uidnext: bool = False
    fetch_star_empty: bool = False
    asked: list[str] = field(default_factory=list)

    def connect(
        self, mailbox: MailboxConfig, password: str, settings: ImapSettings, deadline: float
    ) -> FakeSession:
        self.logins.append(password)
        return NoUidnextSession(self)


async def test_without_uidnext_the_search_is_windowed_up_to_the_last_messages_uid(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Follow-up 194: no UIDNEXT in SELECT or STATUS: the last message's UID is asked for
    (`UID FETCH * (UID)`), then the same windows as with UIDNEXT; no search asks for `n:*`."""
    tenant = new_tenant()
    server = NoUidnextServer(next_uid=25_000)  # UIDs below 25,000 were expunged long ago
    uid = server.add(_receipt(1))
    poller = make_poller(server, search_window=10_000, max_search_windows=2)

    first = await poller.poll(_mailbox(tenant))
    assert first.outcome == "partial"  # two windows, one more to go
    assert server.asked == ["status", "fetch *"]
    assert server.searches == [(1, 10_000), (10_001, 20_000)]
    assert _row(admin_sql, tenant)["last_uid"] == 20_000
    _make_due(admin_sql, tenant)
    second = await poller.poll(_mailbox(tenant))
    assert (second.outcome, second.taken) == ("ok", 1)
    assert server.searches[2:] == [(20_001, uid)]
    assert _row(admin_sql, tenant)["last_uid"] == uid
    assert all(high is not None for _, high in server.searches)


async def test_without_uidnext_in_select_status_supplies_it(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = NoUidnextServer(status_uidnext=True)
    server.add(_receipt(1))
    report = await make_poller(server).poll(_mailbox(tenant))
    assert (report.outcome, report.taken) == ("ok", 1)
    assert server.asked == ["status"]  # no FETCH * needed
    assert server.searches == [(1, 1)]


async def test_without_uidnext_start_new_begins_after_the_highest_uid(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Follow-up 211: `start: new` on a server without UIDNEXT no longer reads from UID 1: it
    starts after the last message's UID, and mail that arrives later is taken."""
    tenant = new_tenant()
    server = NoUidnextServer()
    server.add(_receipt(1))
    server.add(_receipt(2))
    poller = make_poller(server)
    mailbox = _mailbox(tenant, start="new")

    report = await poller.poll(mailbox)
    assert (report.outcome, report.taken) == ("ok", 0)
    assert server.meta_fetches == [] and server.body_fetches == []
    assert _row(admin_sql, tenant)["last_uid"] == 2

    late = server.add(_receipt(3))
    _make_due(admin_sql, tenant)
    again = await poller.poll(mailbox)
    assert (again.taken, again.created) == (1, 1)
    assert server.body_fetches == [late]


async def test_without_uidnext_an_empty_folder_reads_nothing(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = NoUidnextServer()
    report = await make_poller(server).poll(_mailbox(tenant))
    assert (report.outcome, report.taken) == ("ok", 0)
    assert server.asked == ["status"]  # EXISTS 0: no FETCH * on an empty folder
    assert server.searches == []
    assert _row(admin_sql, tenant)["last_uid"] == 0


async def test_without_uidnext_a_full_folder_with_no_last_uid_dead_letters(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Review of wave 23A: SELECT counts messages but neither STATUS nor `FETCH *` gives a
    UID. Reading nothing would look like an empty folder for good; the mailbox goes `failed`
    (`NoHighestUid`, not retried) where the status shows it."""
    tenant = new_tenant()
    server = NoUidnextServer(fetch_star_empty=True)
    server.add(_receipt(1))
    report = await make_poller(server).poll(_mailbox(tenant))
    assert (report.outcome, report.error_class) == ("failed", "NoHighestUid")
    row = _row(admin_sql, tenant)
    assert (row["status"], row["last_error_class"], row["last_uid"]) == (
        "failed",
        "NoHighestUid",
        0,
    )
    assert server.searches == [] and server.body_fetches == []


async def test_move_after_success_and_none_selects_read_only(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer()
    uid = server.add(_receipt(1))
    poller = make_poller(server)
    await poller.poll(_mailbox(tenant, after="move", move_to="Processed"))
    assert server.moved == {uid: "Processed"}
    assert server.flags[uid] == set()

    other = new_tenant()
    server2 = FakeServer()
    uid2 = server2.add(_receipt(2))
    await make_poller(server2).poll(_mailbox(other, after="none"))
    assert server2.selected_readonly == [True]
    assert server2.flags[uid2] == set() and server2.moved == {}


async def test_login_refused_dead_letters_at_once_and_retry_re_arms(
    make_poller: Make,
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    tenant = new_tenant()
    server = FakeServer(connect_errors=[ImapError("LoginRefused", transient=False)])
    server.add(_receipt(1))
    poller = make_poller(server)

    report = await poller.poll(_mailbox(tenant))
    assert (report.outcome, report.error_class) == ("failed", "LoginRefused")
    row = _row(admin_sql, tenant)
    assert (row["status"], row["last_error_class"], row["consecutive_failures"]) == (
        "failed",
        "LoginRefused",
        1,
    )
    _make_due(admin_sql, tenant)
    assert (await poller.poll(_mailbox(tenant))).outcome == "not_due"  # never tried again

    assert await retry_mailbox(sessions_for("api"), _mailbox(tenant)) is True
    assert await retry_mailbox(sessions_for("api"), _mailbox(tenant)) is False
    again = await poller.poll(_mailbox(tenant))
    assert (again.outcome, again.taken) == ("ok", 1)
    assert _row(admin_sql, tenant)["consecutive_failures"] == 0


async def test_transient_failures_back_off_then_dead_letter(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer(
        connect_errors=[ImapError("ConnectFailed", transient=True) for _ in range(3)]
    )
    poller = make_poller(server, max_failures=3)

    outcomes = []
    for _ in range(3):
        outcomes.append((await poller.poll(_mailbox(tenant))).outcome)
        row = _row(admin_sql, tenant)
        if row["status"] == "active":
            assert row["due"] is False  # backed off
        _make_due(admin_sql, tenant)
    assert outcomes == ["retrying", "retrying", "failed"]
    assert _row(admin_sql, tenant)["consecutive_failures"] == 3


async def test_an_unreadable_password_file_dead_letters_without_connecting(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer()
    missing = _mailbox(tenant, password_file="missing")  # noqa: S106 (a file name)
    report = await make_poller(server).poll(missing)
    assert (report.outcome, report.error_class) == ("failed", "PasswordUnreadable")
    assert server.logins == []


async def test_one_failing_mailbox_does_not_stop_another(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    bad, good = new_tenant(), new_tenant()
    server = FakeServer(connect_errors=[ImapError("TlsCertificateRefused", transient=False)])
    server.add(_receipt(1))
    poller = make_poller(server)

    reports = await poller.poll_all([_mailbox(bad, "bad"), _mailbox(good, "good")])

    assert {name: r.outcome for name, r in reports.items()} == {"bad": "failed", "good": "ok"}
    assert len(_documents(admin_sql, bad)) == 0
    assert len(_documents(admin_sql, good)) == 1
    # Each tenant's rows are its own (RLS: test_rls_matrix covers the tables generically).
    assert _row(admin_sql, bad)["status"] == "failed"
    assert _row(admin_sql, good)["status"] == "active"


async def test_a_mailbox_for_a_tenant_that_does_not_exist_is_skipped(
    make_poller: Make,
) -> None:
    report = await make_poller(FakeServer()).poll(
        _mailbox(UUID("0000dead-0000-4000-8000-000000000000"))
    )
    assert report.outcome == "no_tenant"


async def test_the_tenant_write_limit_stops_the_pass_before_anything_is_created(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    # The tenant's counter already holds 9 of its 10 (a window start later than the current one
    # keeps the count, `ratelimit._HIT`); a limit below 10 is refused by the settings (281).
    admin_sql.execute(
        "INSERT INTO rate_limits (tenant_id, scope, window_start, hits)"
        " VALUES (%s, 'tenant', now() + interval '1 hour', 9)",
        (tenant,),
    )
    server = FakeServer()
    server.add(_message(_attachment(PNG + b"a"), _attachment(PDF, "application/pdf")))
    poller = make_poller(server, rate_limit_tenant_writes=10)

    report = await poller.poll(_mailbox(tenant))

    assert report.outcome == "rate_limited"
    assert _documents(admin_sql, tenant) == []
    row = _row(admin_sql, tenant)
    assert (row["last_uid"], row["due"], row["consecutive_failures"]) == (0, False, 0)
    assert _messages(admin_sql, tenant) == []
    # All or nothing: the refused charge of two was rolled back.
    assert _hits(admin_sql, tenant, "tenant") == 9


async def test_a_store_outage_backs_off_and_leaves_the_message_for_the_next_pass(
    make_poller: Make,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    tenant = new_tenant()
    server = FakeServer()
    server.add(_receipt(1))

    down = await make_poller(server, store=DownStore()).poll(_mailbox(tenant))
    assert (down.outcome, down.error_class) == ("retrying", "StoreUnavailable")
    assert _row(admin_sql, tenant)["last_uid"] == 0
    assert _messages(admin_sql, tenant) == []

    _make_due(admin_sql, tenant)
    up = await make_poller(server).poll(_mailbox(tenant))
    assert (up.outcome, up.taken) == ("ok", 1)


async def test_a_claimed_mailbox_is_not_polled_by_a_second_pass(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer()
    server.add(_receipt(1))
    poller = make_poller(server)
    mailbox_id = await poller._ensure(_mailbox(tenant))
    assert mailbox_id is not None
    claim = await poller._claim(tenant, mailbox_id)
    assert claim is not None

    assert (await poller.poll(_mailbox(tenant))).outcome == "not_due"
    assert server.logins == []


async def test_a_message_sent_by_post_emails_and_read_by_imap_is_one_document(
    make_poller: Make,
    client_for: Any,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    tenant = new_tenant()
    raw = _receipt(1)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        sent = await client.post("/emails", content=raw, headers={"Content-Type": "message/rfc822"})
    assert sent.status_code == 201
    server = FakeServer()
    server.add(raw)

    report = await make_poller(server).poll(_mailbox(tenant))

    assert (report.replayed, report.created) == (1, 0)
    assert len(_documents(admin_sql, tenant)) == 1
    assert _messages(admin_sql, tenant) == [(1001, 1, "replayed", None, 0)]


def test_header_key_matches_the_key_the_whole_message_gets() -> None:
    from intake_api.email_intake import plan_message
    from intake_api.imap import message_key

    for raw in (
        _receipt(1),
        _receipt(2, message_id="<folded\n @example.com>"),
    ):
        assert header_key(_header_fields(raw)) == message_key(plan_message(raw, 1024 * 1024))
    two_ids = _message(_attachment(PNG), headers="Message-ID: <x@y>\n")
    assert header_key(_header_fields(two_ids)) is None


# -- review of 2026-12-27 (Medium: no sender control; Low: a first pass read the whole folder) --


async def test_start_new_never_reads_mail_already_in_the_folder(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """The default: a new mailbox starts at UIDNEXT, so years of mail already in the folder are
    neither fetched nor charged; mail that arrives later is taken."""
    tenant = new_tenant()
    server = FakeServer()
    server.add(_receipt(1))
    server.add(_receipt(2))
    poller = make_poller(server)
    mailbox = _mailbox(tenant, start="new")
    assert MailboxConfig.model_fields["start"].default == "new"

    report = await poller.poll(mailbox)

    assert (report.outcome, report.taken, report.created) == ("ok", 0, 0)
    assert server.meta_fetches == [] and server.body_fetches == []
    assert _row(admin_sql, tenant)["last_uid"] == 2
    assert _documents(admin_sql, tenant) == []

    late = server.add(_receipt(3))
    _make_due(admin_sql, tenant)
    again = await poller.poll(mailbox)
    assert (again.taken, again.created) == (1, 1)
    assert server.body_fetches == [late]


def _from(raw: bytes, sender: bytes) -> bytes:
    return raw.replace(b"sender@example.com", sender, 1)


async def test_the_sender_allow_list_refuses_other_senders_before_any_write(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer()
    ok = "Return-Path: <bounce@example.com>\n"
    allowed = server.add(_message(_attachment(PNG + b"1"), message_id="<1@x>", headers=ok))
    refused = [
        # no Return-Path
        server.add(_message(_attachment(PNG + b"2"), message_id="<2@x>")),
        # Return-Path in another domain
        server.add(
            _message(
                _attachment(PNG + b"3"),
                message_id="<3@x>",
                headers="Return-Path: <x@evil.example>\n",
            )
        ),
        # From in another domain (a subdomain is another domain)
        server.add(
            _from(
                _message(_attachment(PNG + b"4"), message_id="<4@x>", headers=ok),
                b"sender@mail.example.com",
            )
        ),
        # two From addresses
        server.add(
            _from(
                _message(_attachment(PNG + b"5"), message_id="<5@x>", headers=ok),
                b"sender@example.com>, <other@evil.example",
            )
        ),
        # the null sender (a bounce)
        server.add(
            _message(_attachment(PNG + b"6"), message_id="<6@x>", headers="Return-Path: <>\n")
        ),
    ]
    poller = make_poller(server)

    report = await poller.poll(_mailbox(tenant, allowed_sender_domains=("example.com",)))

    assert (report.taken, report.created) == (1, 1)
    assert dict(report.refused) == {"sender_not_allowed": len(refused)}
    assert [m[2:4] for m in _messages(admin_sql, tenant)] == [("taken", None)] + [
        ("refused", "sender_not_allowed")
    ] * len(refused)
    assert len(_documents(admin_sql, tenant)) == 1
    assert server.flags[allowed] == {"\\Seen"}
    assert all(server.flags[uid] == set() for uid in refused)  # left for a person to see
    row = _row(admin_sql, tenant)
    assert (row["messages_taken"], row["messages_refused"]) == (1, len(refused))
    # Without the list every one of them is taken, as before.
    other = new_tenant()
    open_report = await make_poller(server).poll(_mailbox(other, name="open"))
    assert (open_report.taken, sum(open_report.refused.values())) == (1 + len(refused), 0)


def test_sender_domains_must_be_listed_as_lowercase_domain_names() -> None:
    tenant = UUID(int=7)
    for bad in ((), ("Example.com",), ("example",), ("*.example.com",), ("a@example.com",)):
        with pytest.raises(ValueError):
            _mailbox(tenant, allowed_sender_domains=bad)
    raw = _message(_attachment(PNG), headers="Return-Path: <b@example.com>\n")
    assert sender_allowed(raw, ("example.com",))
    assert not sender_allowed(raw, ("example.org",))
    assert not sender_allowed(b"\xff\xfe not a message", ("example.com",))


MX = "mx.provider.test"


def _authenticated(n: int, *results: str, sender: bytes = b"sender@example.com") -> bytes:
    """A receipt from `sender`, as the receiving provider stored it: its own
    `Authentication-Results` headers on top, in the order given."""
    head = "".join(f"Authentication-Results: {r}\n" for r in results)
    head += "Return-Path: <bounce@example.com>\n"
    raw = _message(_attachment(PNG + f"auth {n}".encode()), message_id=f"<a{n}@x>", headers=head)
    return _from(raw, sender)


def test_with_a_trusted_authserv_id_only_a_dmarc_pass_for_the_from_domain_is_allowed() -> None:
    """Follow-up 209: the From header can be forged; the provider's DMARC verdict can't, as
    long as only its own topmost header is read."""
    domains = ("example.com",)
    passed = f"{MX}; spf=pass smtp.mailfrom=example.com; dmarc=pass header.from=example.com"
    assert sender_allowed(_authenticated(1, passed), domains, MX)
    # Without the id the header is not looked at, as before.
    assert sender_allowed(_authenticated(2), domains)
    for raw in (
        _authenticated(3),  # no verdict at all
        _authenticated(4, f"{MX}; dmarc=fail header.from=example.com"),
        _authenticated(5, "other.test; dmarc=pass header.from=example.com"),
        # The sender's own header, claiming the provider's id, below the provider's fail.
        _authenticated(6, f"{MX}; dmarc=fail header.from=example.com", passed),
        # A pass for another domain than the From names.
        _authenticated(7, f"{MX}; dmarc=pass header.from=example.org"),
        # A listed domain that passed DMARC, but the From is not in the list.
        _authenticated(8, f"{MX}; dmarc=pass header.from=evil.test", sender=b"x@evil.test"),
    ):
        assert not sender_allowed(raw, domains, MX)
    assert not sender_allowed(_authenticated(9, passed), ("example.org",), MX)


# Review of wave 23A (High): encoded words that a decoding parser turns into a pass. The first
# adds `; dmarc=pass header.from=example.com` inside a property value; the second wraps the
# provider's own `dmarc=fail` in a comment and adds a pass after it.
ENCODED_PASS = (
    f"{MX}; dkim=pass header.s==?utf-8?q?x;_dmarc=3Dpass_header.from=3Dexample.com?=",
    f"{MX}; dkim=pass header.s==?utf-8?q?=28?= dmarc=fail header.from=example.com"
    " header.b==?utf-8?q?=29;_dmarc=3Dpass_header.from=3Dexample.com?=",
)


@pytest.mark.parametrize("header", ENCODED_PASS)
def test_an_encoded_word_never_makes_a_dmarc_pass(header: str) -> None:
    raw = _authenticated(10, header)
    assert not sender_allowed(raw, ("example.com",), MX)
    # Folded across lines, as a provider may store it.
    folded = _authenticated(11, header.replace(" header.b=", "\n\theader.b=", 1))
    assert not sender_allowed(folded, ("example.com",), MX)


def test_a_folded_genuine_header_is_unfolded_before_it_is_read() -> None:
    folded = f"{MX}; spf=pass smtp.mailfrom=example.com;\n\tdmarc=pass header.from=example.com"
    assert sender_allowed(_authenticated(12, folded), ("example.com",), MX)


async def test_the_poller_refuses_a_forged_listed_sender_with_a_trusted_authserv_id(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer()
    server.add(_authenticated(1, f"{MX}; dmarc=pass header.from=example.com"))
    forged = server.add(_authenticated(2, f"{MX}; dmarc=fail header.from=example.com"))
    mailbox = _mailbox(tenant, allowed_sender_domains=("example.com",), trusted_authserv_id=MX)
    report = await make_poller(server).poll(mailbox)
    assert (report.taken, dict(report.refused)) == (1, {"sender_not_allowed": 1})
    assert [m[1:4] for m in _messages(admin_sql, tenant)] == [
        (1, "taken", None),
        (forged, "refused", "sender_not_allowed"),
    ]


def test_a_trusted_authserv_id_needs_the_allow_list_and_a_host_name() -> None:
    tenant = UUID(int=7)
    with pytest.raises(ValueError, match="needs allowed_sender_domains"):
        _mailbox(tenant, trusted_authserv_id=MX)
    for bad in ("", "mx provider", "mx;dmarc=pass", "-mx.test", "mx.test\n"):
        with pytest.raises(ValueError):
            _mailbox(tenant, allowed_sender_domains=("example.com",), trusted_authserv_id=bad)
    ok = _mailbox(tenant, allowed_sender_domains=("example.com",), trusted_authserv_id=MX)
    assert ok.trusted_authserv_id == MX


# -- follow-ups 200 and 212 (migration 0025) ---------------------------------------------------


def _dated(n: int, date: str, *, message_id: str = "<template@example.com>") -> bytes:
    """A fixed-size template mail: same Message-ID, an attachment of the same length per `n`."""
    return _message(
        _attachment(PNG + str(n).encode(), filename="r.png"),
        message_id=message_id,
        headers=f"Date: {date}\n",
    )


def test_header_hash_covers_date_and_from_only_and_ignores_folding() -> None:
    plain = b"Message-ID: <a@example.com>\r\nDate: Mon, 5 Jan 2026 10:00:00 +0000\r\n"
    plain += b"From: Shop <shop@example.com>\r\n\r\n"
    folded = b"From: Shop\r\n <shop@example.com>\r\nDate: Mon, 5 Jan 2026\r\n\t10:00:00 +0000\r\n"
    folded += b"Message-ID: <other@example.com>\r\n\r\n"
    later = plain.replace(b"10:00:00", b"10:00:01")
    assert header_hash(plain) == header_hash(folded)  # unfolded; the Message-ID is not in it
    assert header_hash(plain) != header_hash(later)
    digest = header_hash(plain)
    assert digest is not None and len(digest) == 32
    assert header_hash(b"") is None


async def test_a_same_size_template_mail_with_another_date_is_taken_not_skipped(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Follow-up 212: a mailer reusing one Message-ID on fixed-size mails. Same key and size,
    other Date: not a copy, so it is fetched and its attachment becomes a document. A true copy
    (same Date and From too) is still skipped unread."""
    tenant = new_tenant()
    server = FakeServer()
    first = _dated(1, "Mon, 05 Jan 2026 10:00:00 +0000")
    second = _dated(2, "Tue, 06 Jan 2026 10:00:00 +0000")
    assert len(first) == len(second)
    server.add(first)
    later = server.add(second)
    copy = server.add(first)
    poller = make_poller(server)

    report = await poller.poll(_mailbox(tenant))

    assert (report.taken, report.duplicates, report.created) == (2, 1, 2)
    assert server.body_fetches == [1, later]  # the copy is never fetched
    assert server.flags[copy] == {"\\Seen"}
    assert len(_documents(admin_sql, tenant)) == 2
    keys = admin_sql.execute(
        "SELECT message_key, size_bytes, header_hash FROM imap_messages WHERE tenant_id = %s"
        " ORDER BY uid",
        (tenant,),
    ).fetchall()
    assert keys[0][:2] == keys[1][:2]  # one key, one size: ADR 0022's key is unchanged
    assert len(keys[0][2]) == 32 and keys[0][2] != keys[1][2]  # a hash, never the headers
    documents = _documents(admin_sql, tenant)
    assert all(d[2].startswith("email:m-") for d in documents)


async def test_a_row_recorded_without_a_header_hash_still_matches_on_key_and_size(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """A message recorded before migration 0025 (no hash) is still recognised after a cursor
    reset by its key and size alone, as it was then."""
    tenant = new_tenant()
    server = FakeServer()
    server.add(_dated(1, "Mon, 05 Jan 2026 10:00:00 +0000"))
    poller = make_poller(server)
    assert (await poller.poll(_mailbox(tenant))).taken == 1
    admin_sql.execute("UPDATE imap_messages SET header_hash = NULL WHERE tenant_id = %s", (tenant,))

    server.renumber(2002)
    server.body_fetches.clear()
    _make_due(admin_sql, tenant)
    report = await poller.poll(_mailbox(tenant))

    assert (report.taken, report.duplicates) == (0, 1)
    assert server.body_fetches == []


def _hits(admin: psycopg.Connection, tenant: UUID, scope: str) -> int | None:
    row = admin.execute(
        "SELECT hits FROM rate_limits WHERE tenant_id = %s AND scope = %s", (tenant, scope)
    ).fetchone()
    return None if row is None else int(row[0])


async def test_a_full_mailbox_counter_refuses_while_the_tenants_still_has_room(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Follow-up 200: the mailbox has a write counter of its own (`imap:<name>`), taken before
    the tenant's, so one busy mailbox can't use the tenant's whole budget. Over it, nothing is
    created and neither counter is charged (all or nothing)."""
    tenant = new_tenant()
    # The mailbox's counter already holds 9 of its 10 (a window start later than the current
    # one keeps the count, `ratelimit._HIT`), so a 2-write message doesn't fit.
    admin_sql.execute(
        "INSERT INTO rate_limits (tenant_id, scope, window_start, hits)"
        " VALUES (%s, 'imap:receipts', now() + interval '1 hour', 9)",
        (tenant,),
    )
    server = FakeServer()
    server.add(_message(_attachment(PNG + b"a"), _attachment(PDF, "application/pdf")))
    poller = make_poller(server, rate_limit_writes=10, rate_limit_tenant_writes=300)

    report = await poller.poll(_mailbox(tenant))

    assert report.outcome == "rate_limited"
    assert _documents(admin_sql, tenant) == []
    assert _messages(admin_sql, tenant) == []
    assert _hits(admin_sql, tenant, "imap:receipts") == 9  # rolled back whole
    assert _hits(admin_sql, tenant, "tenant") is None  # never reached: room left
    row = _row(admin_sql, tenant)
    assert (row["last_uid"], row["due"], row["consecutive_failures"]) == (0, False, 0)


async def test_each_message_is_charged_to_the_mailbox_and_the_tenant(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    server = FakeServer()
    server.add(_message(_attachment(PNG + b"a"), _attachment(PDF, "application/pdf")))
    poller = make_poller(server, rate_limit_writes=10)

    report = await poller.poll(_mailbox(tenant))

    assert (report.outcome, report.created) == ("ok", 2)
    assert _hits(admin_sql, tenant, "imap:receipts") == 2
    assert _hits(admin_sql, tenant, "tenant") == 2


@pytest.mark.parametrize("limit", [1, 5, 9])
def test_a_mailbox_limit_below_one_message_s_charge_is_refused(limit: int) -> None:
    """Negative (fixer review of 2026-12-27): a message charges up to MAX_ATTACHMENTS (10)
    writes at once, all or nothing, so a mailbox limit of 1 to 9 would refuse such a message
    every window, and the cursor would never pass it."""
    with pytest.raises(ValidationError, match="at least 10"):
        ImapSettings(rate_limit_writes=limit)


@pytest.mark.parametrize("limit", [0, 10, 60])
def test_a_mailbox_limit_of_zero_or_one_message_s_charge_is_accepted(limit: int) -> None:
    assert ImapSettings(rate_limit_writes=limit).rate_limit_writes == limit


def test_the_rate_limit_scope_check_admits_a_mailbox_slug_only(
    admin_sql: psycopg.Connection, new_tenant: Callable[[], UUID]
) -> None:
    tenant = new_tenant()
    insert = (
        "INSERT INTO rate_limits (tenant_id, scope, window_start, hits) VALUES (%s, %s, now(), 1)"
    )
    with admin_sql.transaction():
        admin_sql.execute(insert, (tenant, "imap:receipts-2"))
    for bad in ("imap:", "imap:Receipts", "imap:-x", "imap:a b", "imap:" + "a" * 64):
        with pytest.raises(psycopg.errors.CheckViolation), admin_sql.transaction():
            admin_sql.execute(insert, (tenant, bad))


async def test_an_attachment_the_sweep_guard_refuses_waits_out_the_window_without_a_failure(
    make_poller: Make, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Follow-up 315: the orphan sweep removed this attachment's stored copy 100 s ago, so
    migration 0026's guard refuses its row (`documents.SweptObjectError`). The pass is no
    failure: no failure counted, no error class, the cursor stays, and the next poll is due when
    the guard's window ends. Once it has, the message goes in. (A store outage is still a
    counted failure: `test_a_store_outage_backs_off_and_leaves_the_message_for_the_next_pass`.)"""
    tenant = new_tenant()
    data = PNG + b"swept imap attachment"
    key = f"{tenant}/{sha256_hex(data)}"
    admin_sql.execute(
        "INSERT INTO swept_objects (tenant_id, bucket, blob_key, swept_at)"
        " VALUES (%s, %s, %s, now() - interval '100 seconds')",
        (tenant, UPLOADS, key),
    )
    server = FakeServer()
    server.add(_message(_attachment(data)))

    report = await make_poller(server).poll(_mailbox(tenant))

    assert (report.outcome, report.created, report.error_class) == ("swept_wait", 0, None)
    row = _row(admin_sql, tenant)
    assert (row["last_uid"], row["consecutive_failures"], row["last_error_class"]) == (0, 0, None)
    assert (row["due"], row["poll_lease"], row["status"]) == (False, None, "active")
    waits = admin_sql.execute(
        "SELECT extract(epoch FROM next_poll_at - now()) FROM imap_mailboxes WHERE tenant_id = %s",
        (tenant,),
    ).fetchone()
    assert waits is not None
    assert SWEPT_WINDOW_S - 100 - 15 <= float(waits[0]) <= SWEPT_WINDOW_S - 100
    assert _documents(admin_sql, tenant) == []
    assert _messages(admin_sql, tenant) == []

    admin_sql.execute(
        "UPDATE swept_objects SET swept_at = now() - make_interval(secs => %s) WHERE blob_key = %s",
        (SWEPT_WINDOW_S + 1, key),
    )
    _make_due(admin_sql, tenant)
    again = await make_poller(server).poll(_mailbox(tenant))
    assert (again.outcome, again.created) == ("ok", 1)
