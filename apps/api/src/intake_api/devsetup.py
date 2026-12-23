"""Local development setup: `intake-dev credentials` generates per-service object-store keys.

Nothing here is committed. The keys are random, written once to the gitignored `infra/local/`
folder, and read from there by SeaweedFS (its identity file) and by each service (one file per
setting, the Docker-secrets layout pydantic-settings reads). Each service gets only the
buckets and actions ADR 0013 lists for it; the parser gets none.
"""

import argparse
import json
import os
import secrets
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
LOCAL_DIR = REPO_ROOT / "infra" / "local"

# ADR 0013. The API writes uploads without reading them back: keys are content hashes, so a
# repeated put stores the same bytes and no existence check is needed.
S3_ACTIONS: dict[str, list[str]] = {
    "api": ["Write:uploads", "Read:artefacts"],
    "parse_driver": ["Read:uploads", "Write:artefacts"],
    "extract": ["Read:artefacts"],
}


def credentials_dir(service: str, root: Path = LOCAL_DIR) -> Path:
    return root / "credentials" / service


def _write_private(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)


def generate(root: Path = LOCAL_DIR, *, rotate: bool = False) -> bool:
    """Write the SeaweedFS identity file and each service's key files. Returns False if they
    already exist and `rotate` is not set."""
    identity_file = root / "seaweedfs" / "s3.json"
    key_files = [
        credentials_dir(service, root) / name
        for service in S3_ACTIONS
        for name in ("intake_s3_access_key_id", "intake_s3_secret_access_key")
    ]
    if identity_file.is_dir():
        # Docker creates a directory when it bind-mounts a missing file (compose.yaml now
        # refuses to); it holds nothing, so replace it.
        identity_file.rmdir()
    if identity_file.is_file() and all(f.is_file() for f in key_files) and not rotate:
        return False
    identities = []
    for service, actions in S3_ACTIONS.items():
        access_key = "intk" + secrets.token_hex(8)
        secret_key = secrets.token_urlsafe(30)
        identities.append(
            {
                "name": service,
                "credentials": [{"accessKey": access_key, "secretKey": secret_key}],
                "actions": actions,
            }
        )
        service_dir = credentials_dir(service, root)
        _write_private(service_dir / "intake_s3_access_key_id", access_key)
        _write_private(service_dir / "intake_s3_secret_access_key", secret_key)
    # Read by the SeaweedFS container, which runs as its own user: readable, but only ever
    # inside the gitignored folder.
    identity_file.parent.mkdir(parents=True, exist_ok=True)
    identity_file.write_text(json.dumps({"identities": identities}, indent=2), encoding="utf-8")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(prog="intake-dev")
    parser.add_argument("action", choices=["credentials"])
    parser.add_argument("--rotate", action="store_true", help="replace existing keys")
    args = parser.parse_args()
    if generate(rotate=args.rotate):
        print(f"wrote object-store keys under {LOCAL_DIR} (restart the s3 service to load them)")
    else:
        print(f"keys already exist under {LOCAL_DIR}; pass --rotate to replace them")
        sys.exit(0)
