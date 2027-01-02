"""Follow-up 210: each poller's Compose service mounts only the API credential files it uses
(CLAUDE.md §8), one bind per file, read as compose.yaml text: no Docker, no database."""

import re
from pathlib import Path

import pytest

from intake_api.devsetup import (
    DATABASE_PASSWORD_FILE,
    DRIVE_POLLER_FILES,
    IMAP_POLLER_FILES,
    KEY_FILES,
)
from intake_api.drive import CLIENT_FILE

COMPOSE = (Path(__file__).resolve().parents[3] / "compose.yaml").read_text(encoding="utf-8")
API_FOLDER = "./infra/local/credentials/api"
BIND = re.compile(
    r"      - type: bind\n"
    r"        source: (?P<source>\S+)\n"
    r"        target: (?P<target>\S+)\n"
    r"        read_only: true\n"
    r"        bind:\n"
    r"          create_host_path: false\n"
)


def _service(name: str) -> str:
    match = re.search(rf"^  {re.escape(name)}:\n((?:    .*\n|\s*\n)+)", COMPOSE, re.MULTILINE)
    assert match is not None, name
    return match.group(1)


def _binds(name: str) -> dict[str, str]:
    """source -> target of a service's bind mounts; every `source:` line must be one of them
    (read-only, never creating a missing host path)."""
    block = _service(name)
    binds = {m["source"]: m["target"] for m in BIND.finditer(block)}
    assert block.count("source: ") == len(binds), f"{name}: a bind not read-only or not checked"
    return binds


def test_the_poller_file_lists_are_what_the_pollers_use() -> None:
    assert (DATABASE_PASSWORD_FILE, *KEY_FILES) == IMAP_POLLER_FILES
    assert (*IMAP_POLLER_FILES, CLIENT_FILE) == DRIVE_POLLER_FILES
    assert CLIENT_FILE not in IMAP_POLLER_FILES  # the IMAP poller never calls Google


@pytest.mark.parametrize(
    ("service", "files", "others"),
    [
        ("imap-poller", IMAP_POLLER_FILES, {"./infra/local/credentials/imap": "/run/intake/imap"}),
        ("drive-poller", DRIVE_POLLER_FILES, {}),
    ],
)
def test_each_poller_mounts_only_its_own_api_credential_files(
    service: str, files: tuple[str, ...], others: dict[str, str]
) -> None:
    binds = _binds(service)
    expected = {f"{API_FOLDER}/{name}": f"/run/intake/credentials/{name}" for name in files}
    assert binds == expected | others
    assert "INTAKE_CREDENTIALS_DIR: /run/intake/credentials\n" in _service(service)


def test_no_poller_mounts_the_whole_api_folder_or_the_oauth_file_it_does_not_use() -> None:
    """The negative case: the old whole-folder mount, or the OAuth client file in the IMAP
    poller, would fail here."""
    for service in ("imap-poller", "drive-poller"):
        assert API_FOLDER not in _binds(service)
    assert f"{API_FOLDER}/{CLIENT_FILE}" not in _binds("imap-poller")
