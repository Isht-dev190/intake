"""The IMAP poller's transport and config (S6.3): the capped stdlib client against a scripted
server on 127.0.0.1 (the loopback-only plain test mode), TLS settings, and config validation.
No connection leaves the machine; every value is synthetic."""

import socketserver
import ssl
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from intake_api.imap import (
    FETCH_OVERHEAD,
    ImapConfigError,
    ImapError,
    ImapSettings,
    MailboxConfig,
    MailboxesFile,
    MailboxSession,
    ResponseTooLarge,
    connect,
    load_mailboxes,
    read_password,
    tls_context,
)
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID

PASSWORD = "pw-123"  # noqa: S105 (a synthetic test value)
USER = "user@example.test"
RAW = {
    1: b"Message-ID: <t-1@example.com>\r\nSubject: one\r\n\r\nfirst body\r\n",
    2: b"Message-ID: <t-2@example.com>\r\n\r\n" + b"x" * 200_000 + b"\r\n",
}


class FakeImap(socketserver.ThreadingTCPServer):
    """A few IMAP4rev1 commands, scripted; `mode` picks a hostile behaviour."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, mode: str = "normal") -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.mode = mode
        self.lines: list[bytes] = []
        self.stored: list[bytes] = []

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A client that hangs up mid-answer (the TLS and watchdog tests) is expected."""


class _Handler(socketserver.StreamRequestHandler):
    server: FakeImap

    def handle(self) -> None:
        server, write = self.server, self.wfile.write
        if server.mode == "drip":  # a greeting that never ends: one byte at a time
            write(b"* OK")
            for _ in range(200):
                time.sleep(0.05)
                try:
                    write(b"x")
                except OSError:
                    return
            return
        write(b"* OK [CAPABILITY IMAP4rev1 MOVE] fake ready\r\n")
        while line := self.rfile.readline(65536):
            server.lines.append(line)
            parts = line.rstrip(b"\r\n").split(b" ")
            tag, command = parts[0], (parts[1].upper() if len(parts) > 1 else b"")
            if command == b"CAPABILITY":
                write(b"* CAPABILITY IMAP4rev1 MOVE\r\n" + tag + b" OK done\r\n")
            elif command == b"LOGIN":
                ok = parts[2:] == [b'"' + USER.encode() + b'"', b'"' + PASSWORD.encode() + b'"']
                write(tag + (b" OK done" if ok else b" NO [AUTHENTICATIONFAILED] no") + b"\r\n")
            elif command == b"SELECT":
                write(
                    b"* 2 EXISTS\r\n* OK [UIDVALIDITY 3857529045] ok\r\n* OK [UIDNEXT 3] ok\r\n"
                    + tag
                    + b" OK [READ-WRITE] done\r\n"
                )
            elif command == b"UID" and parts[2].upper() == b"SEARCH":
                write(b"* SEARCH 1 2\r\n" + tag + b" OK done\r\n")
            elif command == b"STATUS":
                if server.mode == "no_uidnext":
                    write(b'* STATUS "INBOX" (MESSAGES 2)\r\n' + tag + b" OK done\r\n")
                else:
                    write(b'* STATUS "INBOX" (UIDNEXT 3)\r\n' + tag + b" OK done\r\n")
            elif command == b"UID" and parts[2].upper() == b"FETCH" and parts[3] == b"*":
                if server.mode == "flood":  # an answer far over its budget
                    write(b"* 1 FETCH (UID 1 X " + b"y" * 200_000 + b")\r\n")
                elif server.mode != "no_uidnext":
                    # An unsolicited flag update with a lower UID first, then the last message.
                    write(b"* 1 FETCH (UID 1 FLAGS (\\Seen))\r\n* 2 FETCH (UID 2)\r\n")
                write(tag + b" OK done\r\n")
            elif command == b"UID" and parts[2].upper() == b"FETCH":
                uid = int(parts[3])
                raw = RAW[uid]
                if b"HEADER.FIELDS" in line:
                    if server.mode == "bomb":
                        write(
                            b"* 1 FETCH (UID 1 RFC822.SIZE 10"
                            b" BODY[HEADER.FIELDS (MESSAGE-ID)] {2000000000}\r\n"
                        )
                        return
                    header = raw.split(b"\r\n", 1)[0] + b"\r\n\r\n"
                    write(
                        b"* %d FETCH (UID %d RFC822.SIZE %d BODY[HEADER.FIELDS (MESSAGE-ID)] {%d}"
                        b"\r\n"
                        % (uid, uid, len(raw), len(header))
                        + header
                        + b")\r\n"
                        + tag
                        + b" OK done\r\n"
                    )
                else:
                    # An unsolicited flag update first; the UID after the literal, as some
                    # servers order it.
                    write(b"* 7 FETCH (FLAGS (\\Seen))\r\n")
                    write(b"* %d FETCH (BODY[] {%d}\r\n" % (uid, len(raw)) + raw)
                    write(b" UID %d)\r\n" % uid + tag + b" OK done\r\n")
            elif command == b"UID" and parts[2].upper() == b"STORE":
                server.stored.append(line)
                write(tag + b" OK done\r\n")
            elif command == b"LOGOUT":
                write(b"* BYE\r\n" + tag + b" OK done\r\n")
                return
            else:
                write(tag + b" BAD unknown\r\n")


@pytest.fixture
def fake_imap(request: pytest.FixtureRequest) -> Iterator[FakeImap]:
    server = FakeImap(getattr(request, "param", "normal"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _mailbox(port: int, **overrides: Any) -> MailboxConfig:
    values: dict[str, Any] = {
        "name": "test",
        "tenant_id": uuid4(),
        "host": "127.0.0.1",
        "port": port,
        "username": USER,
        "password_file": "password",
        "tls": "plain_loopback_test",
    }
    return MailboxConfig(**(values | overrides))


def _session(server: FakeImap, deadline_s: float = 30.0, **overrides: Any) -> MailboxSession:
    settings = ImapSettings(timeout_s=5.0)
    return connect(
        _mailbox(server.port, **overrides), PASSWORD, settings, time.monotonic() + deadline_s
    )


def test_the_capped_client_logs_in_quoted_selects_searches_and_fetches(
    fake_imap: FakeImap,
) -> None:
    session = _session(fake_imap)
    try:
        state = session.select("INBOX", False)
        assert (state.uidvalidity, state.uidnext) == (3857529045, 3)
        assert session.search(1, 2) == [1, 2]
        meta = session.fetch_meta(1)
        assert meta is not None
        assert meta.size == len(RAW[1])
        assert meta.header == b"Message-ID: <t-1@example.com>\r\n\r\n"
        assert session.fetch_message(1, 1024) == RAW[1]  # the unsolicited FETCH is ignored
        session.mark_seen(1)
    finally:
        session.close()
    assert f'LOGIN "{USER}" "{PASSWORD}"'.encode() in b"".join(fake_imap.lines)
    fetches = [line for line in fake_imap.lines if b" FETCH " in line]
    assert fetches and all(b"BODY.PEEK[" in line for line in fetches)  # never marks as read
    assert fake_imap.stored == [fake_imap.stored[0]]
    assert b"+FLAGS.SILENT (\\Seen)" in fake_imap.stored[0]


def test_status_and_the_last_uid_are_read_for_a_server_without_uidnext(
    fake_imap: FakeImap,
) -> None:
    """Follow-up 194 (and the review of wave 23A): `STATUS "INBOX" (UIDNEXT)`, then `UID FETCH
    * (UID)`, each one small answer; SELECT's EXISTS count is kept."""
    session = _session(fake_imap)
    try:
        assert session.select("INBOX", False).exists == 2
        assert session.status_uidnext("INBOX") == 3
        assert session.highest_uid() == 2  # the unsolicited lower UID is not taken
    finally:
        session.close()
    sent = b"".join(fake_imap.lines)
    assert b'STATUS "INBOX" (UIDNEXT)' in sent and b"UID FETCH * (UID)" in sent


@pytest.mark.parametrize("fake_imap", ["no_uidnext"], indirect=True)
def test_answers_without_a_uidnext_or_uid_are_none(fake_imap: FakeImap) -> None:
    session = _session(fake_imap)
    try:
        session.select("INBOX", False)
        assert session.status_uidnext("INBOX") is None
        assert session.highest_uid() is None
    finally:
        session.close()


@pytest.mark.parametrize("fake_imap", ["flood"], indirect=True)
def test_a_flood_for_the_last_uid_is_refused(fake_imap: FakeImap) -> None:
    session = _session(fake_imap)
    try:
        session.select("INBOX", False)
        with pytest.raises(ResponseTooLarge):
            session.highest_uid()
    finally:
        session.close()


def test_a_wrong_password_is_login_refused_not_retried(fake_imap: FakeImap) -> None:
    with pytest.raises(ImapError) as refused:
        connect(_mailbox(fake_imap.port), "wrong", ImapSettings(), time.monotonic() + 30)
    assert (refused.value.error_class, refused.value.transient) == ("LoginRefused", False)


@pytest.mark.parametrize("fake_imap", ["bomb"], indirect=True)
def test_a_literal_announced_over_the_budget_is_refused_before_it_is_read(
    fake_imap: FakeImap,
) -> None:
    session = _session(fake_imap)
    try:
        session.select("INBOX", False)
        started = time.monotonic()
        with pytest.raises(ResponseTooLarge):
            session.fetch_meta(1)  # announces a 2 GB literal
        assert time.monotonic() - started < 2  # refused at the announcement, nothing read
        with pytest.raises(ImapError, match="ConnectionBroken"):
            session.search(1, 2)  # the connection is not used again
    finally:
        session.close()


def test_a_message_over_the_cap_is_refused(fake_imap: FakeImap) -> None:
    session = _session(fake_imap)
    try:
        session.select("INBOX", False)
        with pytest.raises(ResponseTooLarge):
            session.fetch_message(1, 10)  # read (within the budget), then over the cap
    finally:
        session.close()
    session = _session(fake_imap)
    try:
        session.select("INBOX", False)
        assert len(RAW[2]) > 1000 + FETCH_OVERHEAD
        with pytest.raises(ResponseTooLarge):
            session.fetch_message(2, 1000)  # over the command's budget: refused unread
    finally:
        session.close()


@pytest.mark.parametrize("fake_imap", ["drip"], indirect=True)
def test_the_watchdog_ends_a_server_that_drips_bytes(fake_imap: FakeImap) -> None:
    """Each byte arrives within the socket timeout, so only the pass deadline stops it."""
    started = time.monotonic()
    with pytest.raises(ImapError) as stopped:
        _session(fake_imap, deadline_s=1.0)
    assert stopped.value.error_class == "PassTimeout"
    assert time.monotonic() - started < 5


def test_implicit_tls_to_a_plain_text_server_fails_without_sending_the_login(
    fake_imap: FakeImap,
) -> None:
    with pytest.raises(ImapError) as refused:
        _session(fake_imap, tls="implicit")
    assert refused.value.error_class == "TlsFailed"
    assert not any(b"LOGIN" in line or PASSWORD.encode() in line for line in fake_imap.lines)


def test_plain_imap_is_refused_for_any_host_but_a_loopback_ip_literal() -> None:
    for host in ("imap.example.test", "localhost", "10.0.0.5"):
        with pytest.raises(ValidationError, match="loopback"):
            _mailbox(143, host=host)
    # Built around validation, the connector still refuses it, before any socket.
    sneaky = MailboxConfig.model_construct(
        **{**_mailbox(143).model_dump(), "host": "imap.example.test"}
    )
    with pytest.raises(ImapError, match="PlainRefused"):
        connect(sneaky, PASSWORD, ImapSettings(), time.monotonic() + 30)


def test_the_tls_context_verifies_the_certificate_and_the_host_name(tmp_path: Path) -> None:
    context = tls_context(_mailbox(993, tls="implicit", host="imap.example.test"), tmp_path)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2
    with pytest.raises(ImapError, match="CaFileUnreadable"):
        tls_context(_mailbox(993, tls="implicit", host="h.test", ca_file="missing.pem"), tmp_path)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("username", "user\r\nA1 LOGOUT", "printable ASCII"),
        ("username", "us er", "without spaces"),
        ("folder", "INBOX\r\nA1 DELETE INBOX", "printable ASCII"),
        ("folder", 'IN"BOX', "quotes"),
        ("folder", "Reçus", "printable ASCII"),
        ("password_file", "pass\nword", "control"),
        ("name", "Not A Slug", "pattern"),
    ],
)
def test_config_values_that_could_reach_a_command_line_are_refused(
    field: str, value: str, message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        _mailbox(993, tls="implicit", host="imap.example.test", **{field: value})


def test_config_consistency_rules() -> None:
    base: dict[str, Any] = {"tls": "implicit", "host": "imap.example.test"}
    with pytest.raises(ValidationError, match="move_to"):
        _mailbox(993, after="move", **base)
    with pytest.raises(ValidationError, match="move_to"):
        _mailbox(993, after="move", move_to="INBOX", **base)
    with pytest.raises(ValidationError, match="public-samples"):
        _mailbox(993, tenant_id=PUBLIC_SAMPLES_TENANT_ID, **base)
    tenant = UUID("0000000a-0000-4000-8000-00000000000a")
    one = _mailbox(993, tenant_id=tenant, **base).model_dump()
    with pytest.raises(ValidationError, match="one mailbox per tenant"):
        MailboxesFile.model_validate({"mailboxes": [one, {**one, "name": "second"}]})
    with pytest.raises(ValidationError, match="unique"):
        MailboxesFile.model_validate({"mailboxes": [one, {**one, "tenant_id": str(uuid4())}]})


def test_the_mailboxes_file_errors_name_fields_never_values(tmp_path: Path) -> None:
    settings = ImapSettings(config_dir=tmp_path)
    with pytest.raises(ImapConfigError, match="can't be read"):
        load_mailboxes(settings)
    (tmp_path / "mailboxes.json").write_text(
        '{"mailboxes": [{"name": "m", "tenant_id": "0000000a-0000-4000-8000-00000000000a",'
        ' "host": "imap.example.test", "username": "secret-user\\nx",'
        ' "password_file": "p"}]}',
        encoding="utf-8",
    )
    with pytest.raises(ImapConfigError) as invalid:
        load_mailboxes(settings)
    assert "mailboxes.0.username" in str(invalid.value)
    assert "secret-user" not in str(invalid.value)
    (tmp_path / "mailboxes.json").write_text(
        '{"mailboxes": [{"name": "m", "tenant_id": "0000000a-0000-4000-8000-00000000000a",'
        ' "host": "imap.example.test", "username": "u@example.test", "password_file": "p"}]}',
        encoding="utf-8",
    )
    [mailbox] = load_mailboxes(settings)
    assert (mailbox.port, mailbox.tls, mailbox.after, mailbox.folder) == (
        993,
        "implicit",
        "flag",
        "INBOX",
    )


@pytest.mark.parametrize(
    ("content", "result"),
    [
        (b"s3cret\n", "s3cret"),
        (b"s3cret\r\n", "s3cret"),
        (b"s3cret", "s3cret"),
        (b"", "PasswordInvalid"),
        (b"two\nlines\n", "PasswordInvalid"),
        (b"cr\rinside", "PasswordInvalid"),
        ("caf\u00e9".encode(), "PasswordInvalid"),
        (b"x" * 2000, "PasswordInvalid"),
    ],
)
def test_the_password_file_is_one_printable_ascii_line(
    tmp_path: Path, content: bytes, result: str
) -> None:
    (tmp_path / "password").write_bytes(content)
    mailbox = _mailbox(993, tls="implicit", host="imap.example.test")
    if result == "PasswordInvalid":
        with pytest.raises(ImapError, match=result):
            read_password(mailbox, tmp_path)
    else:
        assert read_password(mailbox, tmp_path) == result
    with pytest.raises(ImapError, match="PasswordUnreadable"):
        read_password(mailbox, tmp_path / "nowhere")


# -- the poller process -----------------------------------------------------------------------


def test_intake_worker_imap_runs_the_imap_poller(monkeypatch: pytest.MonkeyPatch) -> None:
    from intake_api import imap, worker

    calls: list[bool] = []

    async def fake_poller(*, once: bool = False) -> int:
        calls.append(once)
        return 0

    monkeypatch.setattr(imap, "run_poller", fake_poller)
    monkeypatch.setattr("sys.argv", ["intake-worker", "imap", "--once"])
    with pytest.raises(SystemExit) as exit_:
        worker.main()
    assert exit_.value.code == 0
    assert calls == [True]


def test_the_compose_imap_poller_is_behind_its_profile_with_its_own_config_folder() -> None:
    import re

    compose = (Path(__file__).resolve().parents[3] / "compose.yaml").read_text(encoding="utf-8")
    match = re.search(r"^  imap-poller:\n((?:    .*\n|\s*\n)+)", compose, re.MULTILINE)
    assert match is not None
    block = match.group(1)
    assert "    profiles: [imap]\n" in block  # a plain `docker compose up` leaves it out
    assert 'command: ["intake-worker", "imap"]' in block
    assert "postgresql+psycopg://api@db:5432/intake" in block
    assert "source: ./infra/local/credentials/imap\n" in block
    assert "INTAKE_IMAP_CONFIG_DIR: /run/intake/imap" in block
    assert "read_only: true" in block and "cap_drop: [ALL]" in block
    # No other service mounts the mailbox passwords.
    assert compose.count("./infra/local/credentials/imap") == 1
