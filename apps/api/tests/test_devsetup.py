"""`intake-dev credentials` (ADR 0013): one identity per service, nothing for the parser."""

import json
import stat
import sys
from pathlib import Path

from intake_api.devsetup import S3_ACTIONS, credentials_dir, generate


def _keys(root: Path, service: str) -> tuple[str, str]:
    d = credentials_dir(service, root)
    return (
        (d / "intake_s3_access_key_id").read_text(),
        (d / "intake_s3_secret_access_key").read_text(),
    )


def test_identities_match_key_files_and_exclude_the_parser(tmp_path: Path) -> None:
    assert generate(tmp_path)
    identities = json.loads((tmp_path / "seaweedfs" / "s3.json").read_text())["identities"]
    assert {i["name"] for i in identities} == set(S3_ACTIONS) == {"api", "parse_driver", "extract"}
    for identity in identities:
        cred = identity["credentials"][0]
        assert (cred["accessKey"], cred["secretKey"]) == _keys(tmp_path, identity["name"])
        assert identity["actions"] == S3_ACTIONS[identity["name"]]
    assert len({_keys(tmp_path, s)[1] for s in S3_ACTIONS}) == len(S3_ACTIONS)
    if sys.platform != "win32":
        key_file = credentials_dir("api", tmp_path) / "intake_s3_secret_access_key"
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600


def test_keeps_keys_unless_rotated(tmp_path: Path) -> None:
    generate(tmp_path)
    before = _keys(tmp_path, "api")
    assert not generate(tmp_path)
    assert _keys(tmp_path, "api") == before
    assert generate(tmp_path, rotate=True)
    assert _keys(tmp_path, "api") != before


def test_recovers_from_a_directory_docker_created_or_a_missing_key(tmp_path: Path) -> None:
    (tmp_path / "seaweedfs" / "s3.json").mkdir(parents=True)
    assert generate(tmp_path)
    assert (tmp_path / "seaweedfs" / "s3.json").is_file()
    (credentials_dir("extract", tmp_path) / "intake_s3_access_key_id").unlink()
    assert generate(tmp_path)
    assert (credentials_dir("extract", tmp_path) / "intake_s3_access_key_id").is_file()
