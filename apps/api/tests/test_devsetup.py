"""`intake-dev credentials` (ADR 0013): one identity per service, nothing for the parser or the
exporter; a database password per role, the exporter's included (migration 0026)."""

import json
import stat
import sys
from pathlib import Path

import pytest

from intake_api.devsetup import (
    DATABASE_ROLES,
    S3_ACTIONS,
    S3_POLICIES,
    credentials_dir,
    database_password,
    generate,
    generate_database_passwords,
)


def _keys(root: Path, service: str) -> tuple[str, str]:
    d = credentials_dir(service, root)
    return (
        (d / "intake_s3_access_key_id").read_text(),
        (d / "intake_s3_secret_access_key").read_text(),
    )


def test_identities_match_key_files_and_exclude_the_parser(tmp_path: Path) -> None:
    assert generate(tmp_path)
    identities = json.loads((tmp_path / "seaweedfs" / "s3.json").read_text())["identities"]
    assert (
        {i["name"] for i in identities}
        == set(S3_ACTIONS)
        == {"api", "parse_driver", "extract", "validate", "importer", "maintenance"}
    )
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


def test_adds_keys_for_a_new_service_and_keeps_the_others(tmp_path: Path) -> None:
    """A service added to S3_ACTIONS gets keys without rotating anyone else's."""
    generate(tmp_path)
    before = {s: _keys(tmp_path, s) for s in S3_ACTIONS if s != "validate"}
    for name in ("intake_s3_access_key_id", "intake_s3_secret_access_key"):
        (credentials_dir("validate", tmp_path) / name).unlink()
    identity_file = tmp_path / "seaweedfs" / "s3.json"
    identity_file.write_text("{}", encoding="utf-8")  # as if written before validate existed
    assert generate(tmp_path)
    assert {s: _keys(tmp_path, s) for s in before} == before
    identities = {i["name"]: i for i in json.loads(identity_file.read_text())["identities"]}
    assert set(identities) == set(S3_ACTIONS)
    cred = identities["validate"]["credentials"][0]
    assert (cred["accessKey"], cred["secretKey"]) == _keys(tmp_path, "validate")
    assert identities["validate"]["actions"] == ["Read:artefacts"]
    assert not generate(tmp_path)  # nothing left to add


def test_rewrites_the_identity_file_when_an_action_list_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    generate(tmp_path)
    before = _keys(tmp_path, "api")
    monkeypatch.setitem(S3_ACTIONS, "api", ["Write:uploads"])
    assert generate(tmp_path)
    identities = json.loads((tmp_path / "seaweedfs" / "s3.json").read_text())["identities"]
    assert next(i for i in identities if i["name"] == "api")["actions"] == ["Write:uploads"]
    assert _keys(tmp_path, "api") == before


def test_maintenance_lists_and_deletes_but_never_reads() -> None:
    """ADR 0013 amendment of 2026-12-27 (follow-up 18): the orphan sweep's keys. `Write` is
    SeaweedFS's put-and-delete action; no `Read` on either bucket."""
    assert S3_ACTIONS["maintenance"] == [
        "List:uploads",
        "List:artefacts",
        "Write:uploads",
        "Write:artefacts",
    ]
    assert not any(a.startswith(("Read", "Admin")) for a in S3_ACTIONS["maintenance"])
    # No other service may list a bucket.
    assert [s for s, actions in S3_ACTIONS.items() if any("List" in a for a in actions)] == [
        "maintenance"
    ]


def test_the_exporter_gets_a_database_password_and_no_object_store_keys(tmp_path: Path) -> None:
    assert "exporter" in DATABASE_ROLES and "exporter" not in S3_ACTIONS
    assert generate_database_passwords(tmp_path)
    assert database_password("exporter", tmp_path)
    generate(tmp_path)
    assert not (credentials_dir("exporter", tmp_path) / "intake_s3_access_key_id").exists()
    passwords = {database_password(r, tmp_path) for r in DATABASE_ROLES}
    assert len(passwords) == len(DATABASE_ROLES)  # each its own


def test_the_api_puts_uploads_through_a_put_only_policy(tmp_path: Path) -> None:
    """Follow-up 14: SeaweedFS ignores an identity's actions once it names a policy (seen on a
    scratch 4.59 store), so the API's whole right is the policy: `s3:PutObject` on uploads
    (put and overwrite, never get, list or delete) and `s3:GetObject` on artefacts (its
    presigned page images and its readiness probe). Negative: no `Write` (which includes
    delete) or list right is left for it anywhere, and no other service names a policy."""
    assert generate(tmp_path)
    written = json.loads((tmp_path / "seaweedfs" / "s3.json").read_text())
    api = next(i for i in written["identities"] if i["name"] == "api")
    assert api["policyNames"] == ["intake-put-uploads"]
    assert api["actions"] == []
    assert [i["name"] for i in written["identities"] if "policyNames" in i] == ["api"]
    [policy] = written["policies"]
    assert policy["name"] == "intake-put-uploads"
    statements = json.loads(policy["content"])["Statement"]
    assert {(tuple(s["Action"]), tuple(s["Resource"])) for s in statements} == {
        (("s3:PutObject",), ("arn:aws:s3:::uploads/*",)),
        (("s3:GetObject",), ("arn:aws:s3:::artefacts/*",)),
    }
    assert all(s["Effect"] == "Allow" for s in statements)
    assert S3_POLICIES["intake-put-uploads"] == json.loads(policy["content"])
