"""Local development setup: `intake-dev credentials` generates per-service object-store keys
and the database passwords.

Nothing here is committed. The keys are random, written once to the gitignored `infra/local/`
folder, and read from there by SeaweedFS (its identity file) and by each service (one file per
setting, the Docker-secrets layout pydantic-settings reads). Each service gets only the
buckets and actions ADR 0013 lists for it; the parser and the exporter get none. Each
database role gets its own password, and the Compose Postgres superuser one in `postgres.env`.
"""

import argparse
import json
import logging
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

from intake_api import logs

REPO_ROOT = Path(__file__).resolve().parents[4]
LOCAL_DIR = REPO_ROOT / "infra" / "local"

# ADR 0013. The API writes uploads without reading them back: keys are content hashes, so a
# repeated put stores the same bytes and no existence check is needed.
S3_ACTIONS: dict[str, list[str]] = {
    "api": ["Write:uploads", "Read:artefacts"],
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
        identities.append(
            {
                "name": service,
                "credentials": [{"accessKey": keys[0], "secretKey": keys[1]}],
                "actions": actions,
            }
        )
    content = json.dumps({"identities": identities}, indent=2)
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
