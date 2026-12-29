"""`intake-dev credentials` lets the containers read their credential files on a Linux host
(follow-up 562): an ACL entry for the image's uid alone, on exactly what compose.yaml mounts,
with `setfacl` when it is installed, else the commands printed; nothing on Windows or macOS."""

import re
import subprocess
from pathlib import Path

import pytest

from intake_api import devsetup
from intake_api.devsetup import (
    CONTAINER_MOUNTS,
    CONTAINER_UID,
    DELIVER_WORKER_FILES,
    DRIVE_POLLER_FILES,
    container_read_commands,
    generate,
    generate_database_passwords,
    grant_container_reads,
)

REPO = devsetup.REPO_ROOT


def _credentials(root: Path, *, hand_written: bool = True) -> None:
    generate(root)
    generate_database_passwords(root)
    if hand_written:
        (root / "credentials" / "api" / "google_oauth_client.json").write_text("{}", "utf-8")
        (root / "credentials" / "deliver" / "google_oauth_client.json").write_text("{}", "utf-8")
        imap = root / "credentials" / "imap"
        imap.mkdir()
        (imap / "mailboxes.json").write_text("[]", "utf-8")


class FakeSetfacl:
    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[list[str]] = []
        self.fail_on = fail_on

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("check") is False
        self.calls.append(argv)
        failed = self.fail_on is not None and self.fail_on in argv[-1]
        return subprocess.CompletedProcess(
            argv, 1 if failed else 0, "", "setfacl: Operation not permitted" if failed else ""
        )


def test_the_uid_is_the_api_images_user() -> None:
    dockerfile = (REPO / "apps" / "api" / "Dockerfile").read_text("utf-8")
    assert f"USER {CONTAINER_UID}:{CONTAINER_UID}" in dockerfile


def test_the_mounts_are_compose_yamls() -> None:
    """Every credentials-folder bind in compose.yaml, by service, and nothing else."""
    compose = (REPO / "compose.yaml").read_text("utf-8")
    found: dict[str, set[str]] = {}
    service = None
    for line in compose.splitlines():
        if m := re.fullmatch(r"  ([a-z][a-z0-9-]*):", line):
            service = m.group(1)
        if m := re.fullmatch(r"\s+source: \./infra/local/credentials/(\S+)", line):
            assert service is not None
            found.setdefault(service, set()).add(m.group(1))
    assert found == {name: set(mounts) for name, mounts in CONTAINER_MOUNTS.items()}
    # Every one of those services is built from the API image, whose user is CONTAINER_UID.
    for name in CONTAINER_MOUNTS:
        block = compose.split(f"\n  {name}:\n", 1)[1].split("\n\n", 1)[0]
        assert "dockerfile: apps/api/Dockerfile" in block, name


def test_commands_grant_the_uid_read_only_and_never_widen(tmp_path: Path) -> None:
    _credentials(tmp_path)
    commands, missing = container_read_commands(tmp_path)
    assert missing == []
    targets = [Path(c[-1]) for c in commands]
    creds = tmp_path / "credentials"
    assert sorted(targets) == sorted(
        [creds / "parse_driver", creds / "deliver", creds / "imap"]
        + [creds / "api" / name for name in DRIVE_POLLER_FILES]
        # The deliver worker's one file (follow-up 78), beside the Sheets exporter's folder.
        + [creds / "deliver" / name for name in DELIVER_WORKER_FILES]
    )
    for command in commands:
        assert command[0] == "setfacl"
        entries = [command[i + 1] for i, arg in enumerate(command) if arg == "-m"]
        assert entries, command
        for entry in entries:
            # A named-user entry for the image's uid, read (and folder search) only: no group,
            # other or mask entry, never write.
            assert re.fullmatch(rf"(d:)?u:{CONTAINER_UID}:rX?", entry), entry
        folder = Path(command[-1]).is_dir()
        assert ("-R" in command) == folder
        # A folder is walked physically: a symlink inside it is never followed (`-P`).
        assert ("-P" in command) == folder
        assert "-L" not in command
        assert any(e.startswith("d:") for e in entries) == folder
    # The API's own folder is never shared whole: only the files the pollers mount.
    assert creds / "api" not in targets


def test_missing_hand_written_files_are_named_not_granted(tmp_path: Path) -> None:
    _credentials(tmp_path, hand_written=False)
    commands, missing = container_read_commands(tmp_path)
    creds = tmp_path / "credentials"
    assert sorted(missing) == sorted([creds / "api" / "google_oauth_client.json", creds / "imap"])
    assert all(Path(c[-1]).exists() for c in commands)


def test_a_symlink_is_never_followed(tmp_path: Path) -> None:
    _credentials(tmp_path, hand_written=False)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    link = tmp_path / "credentials" / "imap"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this host can't create symlinks")
    commands, missing = container_read_commands(tmp_path)
    assert link in missing
    assert all(Path(c[-1]) != link for c in commands)


def test_runs_setfacl_on_linux(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _credentials(tmp_path)
    fake = FakeSetfacl()
    assert grant_container_reads(
        tmp_path, platform="linux", which=lambda _: "/usr/bin/setfacl", run=fake
    )
    expected, _ = container_read_commands(tmp_path)
    assert fake.calls == [["/usr/bin/setfacl", *c[1:]] for c in expected]
    out = capsys.readouterr().out
    assert "can read their credential files" in out
    # No file content reaches the output: only paths.
    password = (tmp_path / "credentials" / "api" / "intake_database_password").read_text("utf-8")
    assert password not in out


def test_without_setfacl_prints_the_commands_and_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _credentials(tmp_path)
    fake = FakeSetfacl()
    assert not grant_container_reads(tmp_path, platform="linux", which=lambda _: None, run=fake)
    assert fake.calls == []
    out = capsys.readouterr().out
    assert "setfacl not found" in out
    for command in container_read_commands(tmp_path)[0]:
        assert command[-1] in out


def test_a_failed_setfacl_is_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _credentials(tmp_path)
    fake = FakeSetfacl(fail_on="deliver")
    assert not grant_container_reads(
        tmp_path, platform="linux", which=lambda _: "/usr/bin/setfacl", run=fake
    )
    out = capsys.readouterr().out
    assert "setfacl failed (1)" in out and "deliver" in out
    # The others were still granted.
    assert len(fake.calls) == len(container_read_commands(tmp_path)[0])


@pytest.mark.parametrize("platform", ["win32", "darwin", "cygwin"])
def test_does_nothing_off_linux(tmp_path: Path, platform: str) -> None:
    _credentials(tmp_path)
    fake = FakeSetfacl()
    assert grant_container_reads(
        tmp_path, platform=platform, which=lambda _: "/usr/bin/setfacl", run=fake
    )
    assert fake.calls == []


def test_the_files_stay_owner_only(tmp_path: Path) -> None:
    """The grant adds an ACL entry; the mode bits `intake-dev` writes stay 0600 (POSIX only)."""
    if not hasattr(__import__("os"), "geteuid"):
        pytest.skip("POSIX mode bits only")
    _credentials(tmp_path)
    grant_container_reads(tmp_path, platform="linux", which=lambda _: "/x", run=FakeSetfacl())
    path = tmp_path / "credentials" / "api" / "intake_database_password"
    assert path.stat().st_mode & 0o077 == 0
