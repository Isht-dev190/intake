"""What the dev-stack probes share (follow-ups 324, 362, 367): the commit and working tree beside a
record, its run ID, writing it once, and naming the image a running Compose service was started
from. Loaded by path by `scripts/probe_parse_pages.py`, `probe_large_upload.py` and
`probe_cord_orientation.py`, as they load the recorders' `tree_state` helper. Standard library
only, so the CI `ci-scripts` job tests them without installing anything.

Docker is called through a `Runner` (argv after `docker`, optional stdin bytes, a timeout) that
returns bytes, so a test can hand in a fake and no call reaches a real Docker.

Exit codes the probes share: 0 pass (or complete), 1 fail, 2 refused (nothing sent),
3 incomplete, 4 sent but the record could not be written (`EXIT_NOT_RECORDED`): the run ID (and
anything a probe left behind, such as the large-upload document) is printed before the write, so
that run can still be traced.
"""

from __future__ import annotations

import importlib.util
import ipaddress
import json
import re
import secrets
import subprocess
import sys
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Final, Protocol

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
RUNS_DIR: Final = REPO_ROOT / "docs" / "runs"
COMPOSE_FILE: Final = REPO_ROOT / "compose.yaml"
TREE_STATE: Final = REPO_ROOT / "evals" / "src" / "intake_evals" / "tree_state.py"
REVISION_LABEL: Final = "org.opencontainers.image.revision"
# compose.yaml's `name:`: the dev stack these probes look at (never started or stopped by them).
DEV_PROJECT: Final = "intake"
# A `run_docker` call that ran out of time: no process exit code is negative and this one is
# never Docker's, so a probe can tell a timeout from a failed call (`timed_out`).
TIMEOUT_RETURNCODE: Final = -1000
EXIT_NOT_RECORDED: Final = 4


class Refused(Exception):
    """A state a probe will not send anything in."""


class Runner(Protocol):
    def __call__(
        self, args: Sequence[str], *, stdin: bytes | None = None, timeout: float = 120.0
    ) -> subprocess.CompletedProcess[bytes]: ...


def run_docker(
    args: Sequence[str], *, stdin: bytes | None = None, timeout: float = 120.0
) -> subprocess.CompletedProcess[bytes]:
    """`docker <args>` from the repo root, no shell. A timeout is a failed call with
    `TIMEOUT_RETURNCODE`, not an exception, so a probe records it as a timeout. (The `docker`
    client is killed; a process it started inside a container may run on to its own bounds.)"""
    try:
        return subprocess.run(
            ["docker", *args],
            cwd=REPO_ROOT,
            input=stdin,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(["docker", *args], TIMEOUT_RETURNCODE, b"", b"")


def timed_out(done: subprocess.CompletedProcess[bytes]) -> bool:
    return done.returncode == TIMEOUT_RETURNCODE


def text(done: subprocess.CompletedProcess[bytes]) -> str:
    return done.stdout.decode("utf-8", "replace").strip()


def _load_tree_state() -> ModuleType:
    """The recorders' shared `intake_evals.tree_state`, loaded by path (standard library only)."""
    module = sys.modules.get("intake_evals.tree_state")
    if module is None:
        spec = importlib.util.spec_from_file_location("intake_evals_tree_state", TREE_STATE)
        if spec is None or spec.loader is None:  # pragma: no cover - the file is in the repo
            raise ImportError(f"cannot load {TREE_STATE.name}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


tree_state = _load_tree_state()

GitSnapshot = tuple[str, bool, dict[str, Any]]


def git_snapshot() -> GitSnapshot:
    """(short SHA, old dirty flag, `tree_state` block), as the other recorders write them."""
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown", True, tree_state.unknown()
    tree = tree_state.working_tree(REPO_ROOT)
    return sha or "unknown", tree_state.legacy_dirty(tree), tree


def full_sha() -> str | None:
    """The full HEAD SHA, to compare with an image's revision label (which carries 40 hex)."""
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def new_run_id(prefix: str, started: datetime) -> str:
    """`<prefix>-YYYYMMDD-HHMMSS-mmm-<4 hex>`: a name `tree_state.RECORD_NAME` knows."""
    stamp = f"{started:%Y%m%d-%H%M%S}-{started.microsecond // 1000:03d}"
    return f"{prefix}-{stamp}-{secrets.token_hex(2)}"


def write_record(record: Mapping[str, Any], out_dir: Path) -> Path:
    """Write the record once (`x`: an existing file is never overwritten), LF, ASCII-escaped."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{record['run_id']}.json"
    with path.open("x", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(record, indent=2, ensure_ascii=True) + "\n")
    return path


def image_labels(docker: Runner, ref: str) -> dict[str, Any] | None:
    """An image's ID and revision label, by tag or ID; None when Docker doesn't know it."""
    template = '{{.Id}} {{index .Config.Labels "' + REVISION_LABEL + '"}}'
    found = docker(["image", "inspect", "--format", template, ref])
    if found.returncode != 0:
        return None
    image_id, _, revision = text(found).partition(" ")
    return {"image_id": image_id or None, "revision": revision.strip() or None}


def compose_args(*rest: str) -> list[str]:
    """`docker compose` against the dev stack's compose.yaml (project `intake`)."""
    return ["compose", "-p", DEV_PROJECT, "-f", str(COMPOSE_FILE), *rest]


def running_container(docker: Runner, service: str) -> str | None:
    """The ID of the dev stack's running container for `service`, or None."""
    found = docker(compose_args("ps", "-q", "--status", "running", service))
    ids = text(found).split() if found.returncode == 0 else []
    return ids[0] if len(ids) == 1 else None


def container_image(docker: Runner, container: str) -> dict[str, Any]:
    """The image a running container was started from (its ID, the tag it was asked for and that
    image's revision label): a tag rebuilt after the container started names another image."""
    found = docker(["inspect", "--format", "{{.Image}} {{.Config.Image}}", container])
    image_id, _, tag = text(found).partition(" ") if found.returncode == 0 else ("", "", "")
    labels = image_labels(docker, image_id) if image_id else None
    return {
        "image": tag.strip() or None,
        "image_id": image_id or None,
        "revision": labels["revision"] if labels else None,
    }


# A copy of `scripts/fault_drill.py`'s `revision_record` (follow-up 810), which can't be loaded
# here without its module; `test_probe_record.py` checks the two agree case by case.
_MIN_REVISION_CHARS: Final = 7


def revision_record(
    label: str | None, commit: str | None, *, image: str = "parse-driver"
) -> dict[str, Any]:
    """An image's revision label beside the recorded commit, as the fault drill records it.
    `matches_commit` is true only when both name the same commit (one a prefix of the other, at
    least 7 hex characters); an absent or "unknown" label, or no commit, is not a match. A
    mismatch marks the record; it never fails the run. A `<sha>-dirty` label never matches."""
    commit = None if commit is None else commit.strip() or None
    a, b = (label or "").lower(), (commit or "").lower()
    named = (
        len(a) >= _MIN_REVISION_CHARS
        and len(b) >= _MIN_REVISION_CHARS
        and re.fullmatch(r"[0-9a-f]+", a) is not None
        and re.fullmatch(r"[0-9a-f]+", b) is not None
    )
    matches = named and (a.startswith(b) or b.startswith(a))
    note: str | None = None
    if not matches:
        if label is None:
            note = f"the {image} image has no revision label: rebuild it from this commit"
        elif label == "unknown":
            note = (
                f"the {image} image was built without INTAKE_GIT_REVISION: whether it is"
                " this commit's code is not known"
            )
        elif commit is None:
            note = f"no commit recorded to compare the {image} image's revision with"
        elif label.lower().endswith("-dirty"):
            note = (
                f"the {image} image was built from {label}: uncommitted changes on top of"
                " that commit, so it may run parse code no commit holds; rebuild from a clean tree"
            )
        else:
            note = (
                f"the {image} image was built from {label}, not the recorded commit"
                f" {commit}: it may run other parse code"
            )
    return {"label": label, "commit": commit, "matches_commit": matches, "note": note}


def image_block(image: Mapping[str, Any], commit: str | None, name: str) -> dict[str, Any]:
    """The record's block for one image: tag, ID and `revision_record`'s fields."""
    revision = revision_record(image.get("revision"), commit, image=name)
    return {"image": image.get("image"), "image_id": image.get("image_id"), **revision}


LOOPBACK_NAMES: Final = frozenset({"localhost"})


def loopback_url(url: str) -> str:
    """`url` if it is http(s) to a loopback host with no user, query or fragment; else Refused."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise Refused(f"not an http(s) URL: {url!r}")
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise Refused("a URL with a user, password, query or fragment is refused")
    host = parts.hostname.lower()
    if host not in LOOPBACK_NAMES:
        try:
            if not ipaddress.ip_address(host).is_loopback:
                raise Refused(f"not a loopback address: {host}")
        except ValueError:
            raise Refused(f"not a loopback host: {host}") from None
    return url.rstrip("/")


def refuse_unknown_commit(git: Callable[[], GitSnapshot]) -> GitSnapshot:
    found = git()
    if found[0] == "unknown":
        raise Refused("git could not name the commit: a recorded run must carry its SHA")
    return found


def clean_note(record: Mapping[str, Any]) -> str | None:
    if not tree_state.is_clean(record["working_tree"]):
        return "note: the working tree is dirty; re-run on a clean commit before citing it"
    return None
