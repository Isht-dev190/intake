"""Follow-up 523 in the script recorders (`scripts/e2e_slice.py`, `export_recorded.py`,
`parse_soak.py`, `time_scrypt.py`): each keeps its old dirty flag with its old meaning and adds
the `intake_evals.tree_state` block, in which an untracked run record is not a code change and a
git failure is unknown, not clean. No database, no network: temporary git repositories only."""

import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from intake_evals import tree_state

REPO = Path(__file__).resolve().parents[3]
SCRIPTS = REPO / "scripts"
WEB_FIXTURE = REPO / "apps" / "web" / "fixtures" / "showcase-test-snapshot.json"


def _load(script: str, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


def _git(root: Path, *args: str) -> None:
    # Fixed arguments, git from PATH, in a temporary folder of its own.
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)  # noqa: S603, S607


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A committed repository with an earlier run's record left untracked in docs/runs/."""
    _git(tmp_path, "init", "-q")
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    _git(tmp_path, "add", "a.txt")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "a")
    (tmp_path / "docs" / "runs").mkdir(parents=True)
    (tmp_path / "docs" / "runs" / "e2e-20261228-090000-000-abcd.json").write_text(
        "{}\n", encoding="utf-8"
    )
    return tmp_path


e2e = _load("e2e_slice.py", "e2e_slice_tree")
export = _load("export_recorded.py", "export_recorded_tree")
timing = _load("time_scrypt.py", "time_scrypt_tree")


def _soak() -> ModuleType:
    """parse_soak draws with Pillow, which the API environment doesn't install (the soak runs
    with `uv run --with pillow`): stand-ins for the three names it imports."""
    pil = ModuleType("PIL")
    for name in ("Image", "ImageDraw", "ImageFont"):
        setattr(pil, name, ModuleType(f"PIL.{name}"))
    saved = {k: sys.modules.get(k) for k in ("PIL",)}
    sys.modules["PIL"] = pil
    try:
        return _load("parse_soak.py", "parse_soak_tree")
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value


soak = _soak()


def test_e2e_an_earlier_record_alone_leaves_the_tree_clean(repo: Path) -> None:
    commit, dirty, tree = e2e.git_snapshot(repo)
    assert dirty is True  # the old flag keeps its meaning
    assert tree["untracked_records"] == ["docs/runs/e2e-20261228-090000-000-abcd.json"]
    assert e2e.tree_clean({"tree_dirty": dirty, "working_tree": tree})
    assert e2e.git_state(repo) == (commit, True)

    (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    _, _, tree = e2e.git_snapshot(repo)
    assert not e2e.tree_clean({"tree_dirty": True, "working_tree": tree})


def test_e2e_clean_check_negative_cases(repo: Path) -> None:
    """Negative: a stray untracked file outside docs/runs/ is dirty; an unverified block (git
    failed) or none at all falls back to the old flag, which is dirty on a failure."""
    (repo / "notes.txt").write_text("x\n", encoding="utf-8")
    _, _, tree = e2e.git_snapshot(repo)
    assert tree["dirty"] is True and "notes.txt" not in json.dumps(tree)
    assert not e2e.tree_clean({"tree_dirty": True, "working_tree": tree})
    unknown = tree_state.unknown()
    assert not e2e.tree_clean({"tree_dirty": True, "working_tree": unknown})
    assert e2e.tree_clean({"tree_dirty": False})  # a record written before the block
    assert not e2e.tree_clean({"tree_dirty": True})


def test_export_source_carries_the_block_and_validate_checks_it() -> None:
    snapshot: dict[str, Any] = json.loads(WEB_FIXTURE.read_text(encoding="utf-8"))
    export.validate_snapshot(snapshot)  # the committed fixture has no block: still valid
    block = tree_state.tree_state("?? docs/runs/eval-20261228-090000-000-abcd.json\0")
    snapshot["source"] = {**snapshot["source"], "working_tree": block}
    export.validate_snapshot(snapshot)
    for bad in (
        {**block, "untracked_records": ["apps/private.txt"]},
        {**block, "dirty": True},
        {"verified": True},
    ):
        snapshot["source"]["working_tree"] = bad
        with pytest.raises(export.SnapshotError, match="working_tree"):
            export.validate_snapshot(snapshot)


def test_export_options_default_to_no_block() -> None:
    opts = export.Options(commit="0" * 40, tree_dirty=False, exported_at=datetime.now(UTC))
    assert opts.working_tree is None


def test_soak_snapshot(repo: Path) -> None:
    sha, dirty, tree = soak.git_snapshot(repo)
    assert len(sha) >= 7 and dirty is True and tree_state.is_clean(tree)


def test_scrypt_record_keeps_the_old_flag_and_adds_the_block(repo: Path) -> None:
    sha, dirty, tree = timing.git_snapshot(repo)
    assert dirty is True and tree_state.is_clean(tree)
    started = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
    kwargs: dict[str, Any] = {
        "run_id": "scrypt-timing-x",
        "started": started,
        "params": timing.sessions.SCRYPT,
        "repeats": 5,
        "timings": {},
    }
    record = timing.build_record(git=(sha, dirty, tree), **kwargs)
    assert (record["working_tree_dirty"], record["working_tree"]) == (True, tree)
    record = timing.build_record(git=("abc1234", False), **kwargs)
    assert record["working_tree"] == tree_state.unknown()


def test_scrypt_git_failure_is_unknown(tmp_path: Path) -> None:
    """Negative: outside a repository the SHA is unknown, the old flag dirty, the block
    unverified."""
    assert timing.git_snapshot(tmp_path) == ("unknown", True, tree_state.unknown())
