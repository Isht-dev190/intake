"""Local development setup: `intake-dev credentials` generates per-service object-store keys
and the database passwords.

Nothing here is committed. The keys are random, written once to the gitignored `infra/local/`
folder, and read from there by SeaweedFS (its identity file) and by each service (one file per
setting, the Docker-secrets layout pydantic-settings reads). Each service gets only the
buckets and actions ADR 0013 lists for it; the parser and the exporter get none. Each
database role gets its own password, and the Compose Postgres superuser one in `postgres.env`.
On a Linux host, the containers' uid is then given read access to the files they mount, by an
ACL entry for that uid alone (`grant_container_reads`, follow-up 562).
"""

import argparse
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from intake_api import logs

REPO_ROOT = Path(__file__).resolve().parents[4]
LOCAL_DIR = REPO_ROOT / "infra" / "local"

# ADR 0013. The API writes uploads without reading them back: keys are content hashes, so a
# repeated put stores the same bytes and no existence check is needed. Its rights are a policy
# (`S3_POLICY_NAMES`, follow-up 14): put on uploads (not the `Write` action, which includes
# delete) and read on artefacts. No actions: SeaweedFS 4.59 ignores an identity's actions once
# it names a policy.
S3_ACTIONS: dict[str, list[str]] = {
    "api": [],
    "parse_driver": ["Read:uploads", "Write:artefacts"],
    "extract": ["Read:artefacts"],
    # Maintainer decision 2026-12-24 (amends ADR 0013): validate reads the parsed text the
    # extraction cites, to check each value is grounded in it (D36).
    "validate": ["Read:artefacts"],
    # The dataset importer (ADR 0017) stores each public-samples file it imports, as the API
    # stores uploads: write only, no read, no artefacts.
    "importer": ["Write:uploads"],
    # The orphan sweep (maintainer decision A12 of 2026-12-27, ADR 0013 amendment): list both
    # buckets and delete orphans. SeaweedFS has no delete-only action: `Write` is put, overwrite
    # and delete (ADR 0013's known gap), so the maintenance keys could also put. No `Read`: the
    # sweep never reads an object's bytes; it looks at an object again by listing its key.
    "maintenance": ["List:uploads", "List:artefacts", "Write:uploads", "Write:artefacts"],
}
# Follow-up 14 (ADR 0013 outcome note of 2026-12-30): SeaweedFS 4.59 identities also take IAM
# policies by name (`policyNames`, defined in the identity file's `policies`). SeaweedFS's
# `Write` action is put, overwrite and delete; a policy allowing `s3:PutObject` alone lets the
# key put and overwrite but not delete, read or list (checked on a scratch 4.59 store and by
# `tests/test_blobstore.py::test_api_cannot_delete_uploads`). Overwrite stays possible: S3 has
# no create-only right short of object lock, and the content-hash key catches a replaced
# object on read.
S3_POLICIES: dict[str, dict[str, object]] = {
    "intake-put-uploads": {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["s3:PutObject"],
                "Resource": ["arn:aws:s3:::uploads/*"],
            },
            {
                "Effect": "Allow",
                "Action": ["s3:GetObject"],
                "Resource": ["arn:aws:s3:::artefacts/*"],
            },
        ],
    },
}
S3_POLICY_NAMES: dict[str, list[str]] = {"api": ["intake-put-uploads"]}
KEY_FILES = ("intake_s3_access_key_id", "intake_s3_secret_access_key")


def credentials_dir(service: str, root: Path = LOCAL_DIR) -> Path:
    return root / "credentials" / service


def sentry_env_file(root: Path = LOCAL_DIR) -> Path:
    """The maintainer's Sentry DSNs (S7.1; `INTAKE_SENTRY_DSN_API`, `_WEB`, `_WORKER` as
    KEY=value lines), written by hand, never by `intake-dev`. Read by `intake_api.observability`
    and `apps/web/next.config.ts` only if it exists; the real environment takes precedence."""
    return root / "sentry.env"


def _write_private(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)


def _existing_keys(service: str, root: Path) -> tuple[str, str] | None:
    files = [credentials_dir(service, root) / name for name in KEY_FILES]
    if not all(f.is_file() for f in files):
        return None
    access_key, secret_key = (f.read_text(encoding="utf-8").strip() for f in files)
    return (access_key, secret_key) if access_key and secret_key else None


def generate(root: Path = LOCAL_DIR, *, rotate: bool = False) -> bool:
    """Write the SeaweedFS identity file and each service's key files. Keys a service already
    has are kept (unless `rotate` is set); a service without a complete pair gets a new one.
    Returns False if nothing changed."""
    identity_file = root / "seaweedfs" / "s3.json"
    if identity_file.is_dir():
        # Docker creates a directory when it bind-mounts a missing file (compose.yaml now
        # refuses to); it holds nothing, so replace it.
        identity_file.rmdir()
    identities = []
    added = False
    for service, actions in S3_ACTIONS.items():
        keys = None if rotate else _existing_keys(service, root)
        if keys is None:
            keys = ("intk" + secrets.token_hex(8), secrets.token_urlsafe(30))
            service_dir = credentials_dir(service, root)
            for name, value in zip(KEY_FILES, keys, strict=True):
                _write_private(service_dir / name, value)
            added = True
        identity: dict[str, object] = {
            "name": service,
            "credentials": [{"accessKey": keys[0], "secretKey": keys[1]}],
            "actions": actions,
        }
        if service in S3_POLICY_NAMES:
            identity["policyNames"] = S3_POLICY_NAMES[service]
        identities.append(identity)
    policies = [
        {"name": name, "content": json.dumps(document, separators=(",", ":"))}
        for name, document in S3_POLICIES.items()
    ]
    content = json.dumps({"identities": identities, "policies": policies}, indent=2)
    if not added and identity_file.is_file() and identity_file.read_text("utf-8") == content:
        return False
    # Read by the SeaweedFS container, which runs as its own user: readable, but only ever
    # inside the gitignored folder.
    identity_file.parent.mkdir(parents=True, exist_ok=True)
    identity_file.write_text(content, encoding="utf-8")
    return True


# Postgres logins (ADR 0017; runbook docs/runbooks/local-db-auth.md). The Compose `db` service
# reads the superuser password from `postgres.env`; each role's password is a secrets file in
# its credentials folder, which the service reads as `INTAKE_DATABASE_PASSWORD` and
# `intake-db setup` applies to the role.
DATABASE_ROLES = (
    "migrator",
    "api",
    "parse_driver",
    "extract",
    "validate",
    "deliver",
    "importer",
    "maintenance",
    # Reads the public-samples tenant only, for the showcase export (migration 0026, ADR 0023);
    # no object-store keys.
    "exporter",
)
DATABASE_PASSWORD_FILE = "intake_database_password"  # noqa: S105 (a file name)

# The files of the API's credentials folder each poller process mounts in Compose, one bind per
# file (follow-up 210, CLAUDE.md §8: each credential only where it is used). Both pollers run as
# the `api` role with the API's object-store keys; only the Drive poller uses the OAuth client
# file (`drive.CLIENT_FILE`, written by hand: docs/runbooks/google-drive.md). The others are
# written by `generate` and `generate_database_passwords`, so no copy of them is needed.
IMAP_POLLER_FILES = (DATABASE_PASSWORD_FILE, *KEY_FILES)
DRIVE_POLLER_FILES = (*IMAP_POLLER_FILES, "google_oauth_client.json")
# The deliver worker's Compose service (follow-up 78) mounts its database password alone: it has
# no object-store keys, and the deliver folder's OAuth client file is the Sheets exporter's.
DELIVER_WORKER_FILES = (DATABASE_PASSWORD_FILE,)

# Container reads of the credential files on a Linux host (follow-up 562). Docker enforces file
# ownership on bind mounts there: the files above are 0600 and owned by the host user, and every
# container built from apps/api/Dockerfile runs as its `USER 10002:10002`, so none could read
# them. Docker Desktop on Windows and macOS doesn't enforce it. `intake-dev credentials` gives
# that uid read access with a POSIX ACL entry for it alone (`setfacl`), which keeps the owner's
# access (`intake-db setup` reads the passwords) and never adds group or other bits. A host
# account that happens to have uid 10002 could read them too. What each container mounts from
# `credentials/` (compose.yaml): a folder whole (a name without "/") or single files. The parser
# mounts none, and the seaweedfs identity file is not a credentials-folder file.
CONTAINER_UID = 10002
CONTAINER_MOUNTS: dict[str, tuple[str, ...]] = {
    "parse-driver": ("parse_driver",),
    "deliver": tuple(f"deliver/{name}" for name in DELIVER_WORKER_FILES),
    "drive-poller": tuple(f"api/{name}" for name in DRIVE_POLLER_FILES),
    "sheets-exporter": ("deliver",),
    "imap-poller": (*(f"api/{name}" for name in IMAP_POLLER_FILES), "imap"),
}


def container_read_commands(root: Path = LOCAL_DIR) -> tuple[list[list[str]], list[Path]]:
    """The `setfacl` commands that let `CONTAINER_UID` read each mounted path that exists (a
    folder recursively, with a default entry so its folders pass it on), and the mounted paths
    not there yet (the hand-written OAuth client file and IMAP folder). Each path once."""
    uid = CONTAINER_UID
    commands: list[list[str]] = []
    missing: list[Path] = []
    seen: set[str] = set()
    for mounts in CONTAINER_MOUNTS.values():
        for mount in mounts:
            if mount in seen:
                continue
            seen.add(mount)
            path = root / "credentials" / mount
            if path.is_symlink():
                # Never follow a link out of the folder with an ACL change.
                missing.append(path)
            elif path.is_dir():
                # `-P`: a physical walk, so a link inside the folder is not followed either
                # (setfacl's own default for links met while walking, made explicit; not yet
                # run on a Linux host, follow-up 562).
                commands.append(
                    ["setfacl", "-R", "-P", "-m", f"u:{uid}:rX", "-m", f"d:u:{uid}:rX", str(path)]
                )
            elif path.is_file():
                commands.append(["setfacl", "-m", f"u:{uid}:r", str(path)])
            else:
                missing.append(path)
    return commands, missing


def grant_container_reads(
    root: Path = LOCAL_DIR,
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool:
    """On a Linux host, let the containers read the credential files they mount
    (`container_read_commands`), with `setfacl` if it is installed, or print the commands to
    run. Does nothing on Windows and macOS (Docker Desktop). Returns False if a path was left
    unreadable to the containers. Run after every write: a file created later in a folder gets
    its mode's group bits as its ACL mask (0600: none), so the default entry alone doesn't
    reach it."""
    platform = sys.platform if platform is None else platform
    if not platform.startswith("linux"):
        return True
    commands, missing = container_read_commands(root)
    for path in missing:
        print(
            f"not there yet, so not shared with uid {CONTAINER_UID}: {path}"
            " (run `intake-dev credentials` again after writing it)"
        )
    setfacl = which("setfacl")
    if setfacl is None:
        if commands:
            print(
                f"setfacl not found (package `acl`): the containers (uid {CONTAINER_UID})"
                " can't read their credential files until you run:"
            )
            for command in commands:
                print(f"  {shlex.join(command)}")
        return not commands
    granted = True
    for command in commands:
        result = run([setfacl, *command[1:]], check=False, capture_output=True, text=True)
        if result.returncode != 0:
            granted = False
            # Only the command (paths, no contents) and setfacl's own message.
            print(f"setfacl failed ({result.returncode}): {shlex.join(command)}")
            if result.stderr:
                print(f"  {result.stderr.strip()[:500]}")
    if granted and commands:
        print(f"the containers (uid {CONTAINER_UID}) can read their credential files (setfacl)")
    return granted


# Run by psql over the db container's unix socket (the only trusted path), read from stdin. Like the
# role passwords (`dbadmin.set_role_passwords`), only a client-side SCRAM verifier is sent, so the
# password itself never reaches the server, an argument list, a log line or the screen.
_VERIFIER = re.compile(r"SCRAM-SHA-256\$[0-9]+:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+")


def postgres_env_file(root: Path = LOCAL_DIR) -> Path:
    return root / "postgres.env"


def database_password(role: str, root: Path = LOCAL_DIR) -> str | None:
    path = credentials_dir(role, root) / DATABASE_PASSWORD_FILE
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8").strip() or None


def _new_password() -> str:
    # URL-safe characters only: the password goes into connection URLs and an env file unquoted.
    return secrets.token_urlsafe(32)


def generate_database_passwords(root: Path = LOCAL_DIR, *, rotate: bool = False) -> bool:
    """Write the Postgres superuser's env file and one password file per role. Existing ones
    are kept unless `rotate` is set. Returns False if nothing changed."""
    changed = False
    env_file = postgres_env_file(root)
    if rotate or not env_file.is_file():
        _write_private(env_file, f"POSTGRES_PASSWORD={_new_password()}\n")
        changed = True
    for role in DATABASE_ROLES:
        if rotate or database_password(role, root) is None:
            _write_private(credentials_dir(role, root) / DATABASE_PASSWORD_FILE, _new_password())
            changed = True
    return changed


def superuser_password(root: Path = LOCAL_DIR) -> str | None:
    """POSTGRES_PASSWORD from `postgres.env`, the file Compose passes to the db container."""
    env_file = postgres_env_file(root)
    if not env_file.is_file():
        return None
    for line in env_file.read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition("=")
        if name.strip() == "POSTGRES_PASSWORD":
            return value.strip() or None
    return None


def superuser_password_sql(verifier: str) -> str:
    """The psql script that stores `verifier` as the connected superuser's password."""
    if not _VERIFIER.fullmatch(verifier):
        raise ValueError("not a SCRAM-SHA-256 verifier")
    return (
        f"\\set verifier '{verifier}'\n"
        "ALTER ROLE CURRENT_USER PASSWORD :'verifier';\n"
        "\\echo superuser password set from POSTGRES_PASSWORD in postgres.env, as a verifier\n"
    )


def set_superuser_password(root: Path = LOCAL_DIR) -> int:
    """Set the Compose db superuser's password from `postgres.env`, over the socket."""
    # Imported here: dbadmin imports this module.
    from intake_api.dbadmin import scram_sha256

    password = superuser_password(root)
    if password is None:
        print(f"no POSTGRES_PASSWORD in {postgres_env_file(root)}: run `intake-dev credentials`")
        return 1
    result = subprocess.run(  # noqa: S603 (fixed arguments)
        [
            *("docker", "compose", "exec", "-T", "db"),
            *("psql", "-U", "intake", "-d", "intake", "-q", "-v", "ON_ERROR_STOP=1"),
        ],
        input=superuser_password_sql(scram_sha256(password)),
        text=True,
        cwd=REPO_ROOT,
        check=False,
    )
    return result.returncode


def main() -> None:
    parser = argparse.ArgumentParser(prog="intake-dev")
    parser.add_argument("action", choices=["credentials", "set-db-superuser-password"])
    parser.add_argument("--rotate", action="store_true", help="replace existing object-store keys")
    parser.add_argument(
        "--rotate-db", action="store_true", help="replace existing database passwords"
    )
    args = parser.parse_args()
    # A command a person runs: its output is printed; log lines (its own and its libraries')
    # go through the same redaction backstop as every entry point, as plain text (follow-up 120).
    logs.configure(logging.WARNING, "text")
    if args.action == "set-db-superuser-password":
        sys.exit(set_superuser_password())
    if generate(rotate=args.rotate):
        print(f"wrote object-store keys under {LOCAL_DIR} (restart the s3 service to load them)")
    else:
        print(f"object-store keys already exist under {LOCAL_DIR}; --rotate replaces them")
    if generate_database_passwords(rotate=args.rotate_db):
        print(
            f"wrote database passwords under {LOCAL_DIR} (then: docker compose up -d db,"
            " uv run intake-dev set-db-superuser-password, uv run intake-db setup)"
        )
    else:
        print(f"database passwords already exist under {LOCAL_DIR}; --rotate-db replaces them")
    # Linux hosts only (follow-up 562): the files are written, but a container can't read them.
    if not grant_container_reads():
        sys.exit(1)
