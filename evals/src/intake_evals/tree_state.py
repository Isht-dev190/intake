"""The working tree beside a recorded run's commit, with tracked changes and untracked paths kept
apart (follow-up 523), for every recorder: the eval harness, the e2e slice, the recorded export,
the parse soak, the Ollama probe, the scrypt timing, the deliver network probe and the dev-stack
probes of `scripts/probe_record.py` (parse pages, large upload, CORD orientation).

`git status --porcelain` counts untracked files, so a second run on a clean commit read dirty
because an earlier run's record sat untracked under docs/runs/. `working_tree()` records instead:

- `verified`: git answered. When it didn't, every other field is None or empty: unknown, never a
  clean tree that was not checked.
- `dirty_tracked`: a tracked file is modified, staged, deleted or renamed.
- `untracked_count`: untracked paths (ignored files are not counted);
  `untracked_other_count`: those that are not a record (`is_record`).
- `untracked_records`: the untracked records (other runs' records and their postmortems, at
  most `MAX_NAMED`). A record is a file directly in `RECORD_DIRS` (docs/runs/, docs/incidents/)
  whose name is a recorder's (`RECORD_NAME`: a recorder's prefix, its run timestamp, `.json` or
  `.md`). Any other untracked path there (a `.py`, a copied config, `notes.json`, a subfolder)
  counts as other, so it makes the tree dirty (follow-up 523 review, wave 16). No other untracked
  path is named: records are published in a public repo and a stray local file name could be
  anything.
- `dirty`: what differs from the commit beyond records: `dirty_tracked`, or an untracked path
  that is not a record. None when git did not answer.

A recorder keeps its own old boolean (`working_tree_dirty`, `tree_dirty`) with its old meaning,
any change at all including untracked files and dirty when git fails (`legacy_dirty`), so a
record written before this module reads as it did; the block above is added beside it.

Standard library only: `scripts/probe_ollama.py` (which the CI `ci-scripts` job runs without
installing anything) loads this file by path.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

REPO_ROOT: Final = Path(__file__).resolve().parents[3]
# Where recorders write: an untracked file here is another run's record, not a code change.
RECORD_DIRS: Final = ("docs/runs/", "docs/incidents/")
# The names recorders give their records: `<prefix>-YYYYMMDD-HHMMSS[-<suffix>...]`, `.json` (the
# record) or `.md` (a drill's postmortem); a stopped eval's failure record is `stopped-eval-...`.
RECORD_PREFIXES: Final = (
    "browser-check",
    "cord-orientation",
    "deliver-network",
    "e2e",
    "eval",
    "eval-adversarial",
    "fault-drill",
    "grounding-report",
    "image-check",
    "label-audit",
    "large-upload",
    "ollama-probe",
    "paired-comparison",
    "parse-pages",
    "parse-soak",
    "runbook-drill",
    "scrypt-timing",
)
RECORD_NAME: Final = re.compile(
    r"(?:stopped-)?(?:" + "|".join(map(re.escape, RECORD_PREFIXES)) + r")"
    r"-[0-9]{8}-[0-9]{6}(?:-[0-9a-z]{1,16})*\.(?:json|md)"
)
MAX_NAMED: Final = 50
FIELDS: Final = (
    "verified",
    "dirty",
    "dirty_tracked",
    "untracked_count",
    "untracked_other_count",
    "untracked_records",
)


def is_record(path: str) -> bool:
    """`path` (repo-relative, `/`-separated) is a file directly in a `RECORD_DIRS` folder with a
    recorder's name (`RECORD_NAME`)."""
    for folder in RECORD_DIRS:
        if path.startswith(folder):
            return RECORD_NAME.fullmatch(path[len(folder) :]) is not None
    return False


def git_status_z(root: Path = REPO_ROOT) -> str | None:
    """`git status --porcelain=v1 -z --untracked-files=all` unstripped (a status code's leading
    space matters), or None when git is missing or fails: an empty string is a clean tree, so a
    failure must not read as one. `--no-optional-locks`: status never takes `index.lock` to
    refresh the index, so a git command running at the same moment (an IDE, a second recorder)
    is not made to fail."""
    try:
        status = ["--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all"]
        return subprocess.run(  # noqa: S603 (fixed arguments)
            ["git", *status],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError, ValueError):
        return None


def unknown() -> dict[str, Any]:
    """The block when git did not answer (or a caller could not ask it): nothing is claimed."""
    return {
        "verified": False,
        "dirty": None,
        "dirty_tracked": None,
        "untracked_count": None,
        "untracked_other_count": None,
        "untracked_records": [],
    }


def tree_state(porcelain_z: str | None) -> dict[str, Any]:
    """The block from `git_status_z()`'s output (None: git failed, so unknown)."""
    if porcelain_z is None:
        return unknown()
    tracked = False
    untracked: list[str] = []
    entries = porcelain_z.split("\0")
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if code == "??":
            untracked.append(path)
            continue
        if code == "!!":
            continue
        tracked = True
        if "R" in code or "C" in code:
            i += 1  # -z puts a rename's or copy's source path in the next entry
    untracked.sort()
    records = [p for p in untracked if is_record(p)]
    others = len(untracked) - len(records)
    return {
        "verified": True,
        "dirty": tracked or others > 0,
        "dirty_tracked": tracked,
        "untracked_count": len(untracked),
        "untracked_other_count": others,
        "untracked_records": records[:MAX_NAMED],
    }


def working_tree(root: Path = REPO_ROOT) -> dict[str, Any]:
    """The block for the tree at `root`, from one `git status` call."""
    return tree_state(git_status_z(root))


def legacy_dirty(state: Mapping[str, Any]) -> bool:
    """The old boolean (`git status --porcelain` not empty): any tracked change or untracked file,
    and dirty when git did not answer, as the recorders wrote it before this module."""
    if state.get("verified") is not True:
        return True
    return bool(state.get("dirty_tracked")) or bool(state.get("untracked_count"))


def is_clean(state: Mapping[str, Any]) -> bool:
    """True only for a verified tree with nothing beyond records: no tracked change and no
    untracked path that is not a record (`is_record`). Unknown is not clean."""
    return state.get("verified") is True and state.get("dirty") is False


def check(state: Any) -> None:
    """Raise ValueError unless `state` is a block this module writes (for a recorder's own schema
    check of a record it reads back)."""
    if not isinstance(state, Mapping) or set(state) != set(FIELDS):
        raise ValueError(f"working_tree: keys must be {sorted(FIELDS)}")
    if not isinstance(state["verified"], bool):
        raise ValueError("working_tree.verified: not a boolean")
    names = state["untracked_records"]
    if not isinstance(names, list) or not all(isinstance(n, str) and is_record(n) for n in names):
        raise ValueError(f"working_tree.untracked_records: only records under {RECORD_DIRS}")
    if not state["verified"]:
        if any(state[k] is not None for k in FIELDS[1:5]) or names:
            raise ValueError("working_tree: an unverified tree claims nothing")
        return
    for key in ("dirty", "dirty_tracked"):
        if not isinstance(state[key], bool):
            raise ValueError(f"working_tree.{key}: not a boolean")
    counts = (state["untracked_count"], state["untracked_other_count"])
    if not all(isinstance(c, int) and not isinstance(c, bool) and c >= 0 for c in counts):
        raise ValueError("working_tree: untracked counts must be non-negative integers")
    if counts[1] > counts[0] or len(names) > counts[0] - counts[1]:
        raise ValueError("working_tree: untracked counts do not add up")
    if state["dirty"] != (state["dirty_tracked"] or counts[1] > 0):
        raise ValueError("working_tree.dirty: not dirty_tracked or an untracked non-record path")
