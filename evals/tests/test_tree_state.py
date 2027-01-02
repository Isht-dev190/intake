"""Follow-up 523: recorders keep tracked changes and untracked paths apart (`tree_state`), name
only untracked records under docs/runs/ and docs/incidents/, and read a git failure as unknown.
The eval harness stores the block beside its old `working_tree_dirty`, whose meaning is kept."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from intake_evals import tree_state
from intake_evals.harness import RunConfig, StopRun, run_eval, stopped_record
from intake_evals.types import Prediction, Sample
from intake_schemas.receipt import Receipt

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)


def test_porcelain_samples() -> None:
    clean = tree_state.tree_state("")
    assert clean == {
        "verified": True,
        "dirty": False,
        "dirty_tracked": False,
        "untracked_count": 0,
        "untracked_other_count": 0,
        "untracked_records": [],
    }
    assert tree_state.is_clean(clean) and not tree_state.legacy_dirty(clean)

    # Only earlier runs' records untracked: clean beyond records, dirty the old way.
    records = tree_state.tree_state(
        "?? docs/runs/eval-20261228-090000-000-abcd.json\0"
        "?? docs/incidents/fault-drill-20261228-090000.md\0!! apps/api/.venv/\0"
    )
    assert records["dirty"] is False and records["dirty_tracked"] is False
    assert records["untracked_count"] == 2 and records["untracked_other_count"] == 0
    assert records["untracked_records"] == [
        "docs/incidents/fault-drill-20261228-090000.md",
        "docs/runs/eval-20261228-090000-000-abcd.json",
    ]
    assert tree_state.is_clean(records) and tree_state.legacy_dirty(records)

    # A stray untracked file elsewhere is dirty and never named.
    stray = tree_state.tree_state(
        "?? notes/private name.txt\0?? docs/runs/eval-20261228-090000-000-abcd.json\0"
    )
    assert stray["dirty"] is True and stray["untracked_other_count"] == 1
    assert stray["untracked_records"] == ["docs/runs/eval-20261228-090000-000-abcd.json"]
    assert "private" not in str(stray)

    # Tracked changes: modified, staged, a rename (whose source path is the next entry).
    for porcelain in (" M a.py\0", "M  a.py\0", "R  new.py\0old.py\0", " D gone.py\0"):
        found = tree_state.tree_state(porcelain)
        assert found["dirty_tracked"] is True and found["dirty"] is True, porcelain
        assert found["untracked_count"] == 0, porcelain
        tree_state.check(found)


@pytest.mark.parametrize(
    "path",
    [
        "docs/runs/eval-20261227-161641-598-2228.json",
        "docs/runs/stopped-eval-20261226-124737-331-c63f.json",
        "docs/runs/eval-adversarial-20261228-090000-000-abcd.json",
        "docs/runs/browser-check-20261228-071838-0029.json",
        "docs/runs/parse-soak-20261225-090000.json",
        "docs/runs/scrypt-timing-20261228-090000-000-abcd.json",
        "docs/incidents/fault-drill-20261227-084148.json",
        "docs/incidents/fault-drill-20261227-084148.md",
    ],
)
def test_a_recorders_file_in_a_record_folder_is_a_record(path: str) -> None:
    assert tree_state.is_record(path)
    block = tree_state.tree_state(f"?? {path}\0")
    assert block["dirty"] is False and block["untracked_records"] == [path]
    tree_state.check(block)


@pytest.mark.parametrize(
    "path",
    [
        "docs/runs/helper.py",  # a script dropped beside the records
        "docs/runs/notes.json",  # not a recorder's name
        "docs/runs/eval-copy.json",  # a recorder's prefix without a run timestamp
        "docs/runs/eval-20261227-161641-598-2228.json.bak",
        "docs/runs/eval-20261227-161641-598-2228.yaml",
        "docs/runs/old/eval-20261227-161641-598-2228.json",  # a subfolder
        "docs/incidents/postmortem-notes.md",
        "docs/runs-eval-20261227-161641-598-2228.json",
        "apps/eval-20261227-161641-598-2228.json",
    ],
)
def test_any_other_untracked_path_in_a_record_folder_is_dirty_and_unnamed(path: str) -> None:
    """Negative (wave 16 review): only a recorder's own file name is a record; anything else
    under docs/runs/ or docs/incidents/ makes the tree dirty and is never named."""
    assert not tree_state.is_record(path)
    block = tree_state.tree_state(f"?? {path}\0")
    assert block["dirty"] is True and block["untracked_other_count"] == 1
    assert block["untracked_records"] == []
    assert not tree_state.is_clean(block)
    tree_state.check(block)
    with pytest.raises(ValueError):
        tree_state.check({**block, "untracked_records": [path], "untracked_other_count": 0})


def test_git_status_takes_no_optional_locks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`git status` must not take index.lock (another git command at the same moment would fail)."""
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(tree_state.subprocess, "run", fake_run)
    assert tree_state.git_status_z(tmp_path) == ""
    assert seen == [
        ["git", "--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all"]
    ]


def test_a_git_failure_is_unknown_not_clean(tmp_path: Path) -> None:
    """Negative: no repository (or no git) gives None, never the empty string of a clean tree."""
    assert tree_state.git_status_z(tmp_path) is None
    found = tree_state.working_tree(tmp_path)
    assert found == tree_state.unknown()
    assert found["verified"] is False and found["dirty"] is None
    assert not tree_state.is_clean(found)
    assert tree_state.legacy_dirty(found) is True  # the old flag stays dirty on a failure
    tree_state.check(found)


def test_check_refuses_a_block_that_does_not_add_up() -> None:
    good = tree_state.tree_state("?? docs/runs/eval-20261228-090000-000-abcd.json\0")
    tree_state.check(good)
    for bad in (
        {**good, "untracked_records": ["src/secret.txt"]},
        {**good, "dirty": True},
        {**good, "untracked_other_count": 2},
        {**tree_state.unknown(), "dirty": False},
        {k: v for k, v in good.items() if k != "dirty"},
        "clean",
    ):
        with pytest.raises(ValueError):
            tree_state.check(bad)


def _git(root: Path, *args: str) -> None:
    # Fixed arguments, git from PATH, in a temporary folder of its own.
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)  # noqa: S603, S607


def test_a_real_repository(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    _git(tmp_path, "add", "a.txt")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "a")
    assert tree_state.is_clean(tree_state.working_tree(tmp_path))

    runs = tmp_path / "docs" / "runs"
    runs.mkdir(parents=True)
    (runs / "eval-20261228-090000-000-abcd.json").write_text("{}\n", encoding="utf-8")
    found = tree_state.working_tree(tmp_path)
    assert found["untracked_records"] == ["docs/runs/eval-20261228-090000-000-abcd.json"]
    assert tree_state.is_clean(found) and tree_state.legacy_dirty(found)

    (tmp_path / "a.txt").write_text("changed\n", encoding="utf-8")
    found = tree_state.working_tree(tmp_path)
    assert found["dirty_tracked"] is True and not tree_state.is_clean(found)


SAMPLE = Sample("dev-0001", "dev", Path("unused.png"), Receipt(total="1.00"))
FIXTURE = RunConfig("rules", "test fixture (not a result)", "rules", "rules", False, "dev")


def _extract(sample: Sample) -> Prediction:
    return Prediction(sample.id, sample.truth, 0.1, Decimal(0), None, calls=())


def test_the_run_record_keeps_the_old_flag_and_adds_the_block() -> None:
    block = tree_state.tree_state("?? docs/runs/eval-20261228-090000-000-abcd.json\0")
    record = run_eval(FIXTURE, [SAMPLE], _extract, now=NOW, git=lambda: ("abc1234", True, block))
    assert record["working_tree_dirty"] is True  # the old meaning: an untracked file is dirty
    assert record["working_tree"] == block and block["dirty"] is False

    # An injected pair (older callers and tests) claims nothing about the tree.
    record = run_eval(FIXTURE, [SAMPLE], _extract, now=NOW, git=lambda: ("abc1234", False))
    assert record["working_tree"] == tree_state.unknown()
    assert record["call_provenance"]["predictions_no_call"] == FIXTURE.repeats


def test_the_failure_record_carries_the_block_too() -> None:
    block = tree_state.tree_state(" M x.py\0")
    record = stopped_record(FIXTURE, StopRun("quota"), git=("abc1234", True, block))
    assert record["working_tree"] == block
    record = stopped_record(FIXTURE, StopRun("quota"), git=("abc1234", True))
    assert record["working_tree"] == tree_state.unknown()


def test_the_default_snapshot_is_one_git_call_read_two_ways() -> None:
    from intake_evals import harness

    sha, dirty, block = harness.git_snapshot()
    tree_state.check(block)
    assert dirty == tree_state.legacy_dirty(block)
    assert harness.git_state() == (sha, dirty) or harness.git_state()[0] == sha


def test_the_label_audit_and_the_image_check_records_carry_the_block(tmp_path: Path) -> None:
    """The two other recorders of this package: the old flag as before, the block beside it, and
    a pair (no block) records an unverified one."""
    import httpx
    from test_audit import _snapshot
    from test_model_adapters import DIGEST, ColourModel, _ollama_config

    from intake_api.providers import OllamaProvider
    from intake_evals import audit, image_check

    block = tree_state.tree_state("?? docs/runs/label-audit-20261228-090000-000-abcd.json\0")
    record = audit.run_audit(_snapshot(tmp_path), now=NOW, git=lambda: ("abc1234", True, block))
    assert (record["working_tree_dirty"], record["working_tree"]) == (True, block)
    record = audit.run_audit(_snapshot(tmp_path / "b"), now=NOW, git=lambda: ("abc1234", False))
    assert record["working_tree"] == tree_state.unknown()

    provider = OllamaProvider(_ollama_config(), transport=httpx.MockTransport(ColourModel()))
    kwargs = {
        "run_id": image_check.new_run_id(NOW),
        "started": NOW,
        "finished": NOW,
        "provider": provider,
        "digest": DIGEST,
        "host_class": "tailnet",
        "trials": [],
    }
    record = image_check.build_record(git=("abc1234", True, block), **kwargs)
    assert (record["working_tree_dirty"], record["working_tree"]) == (True, block)
    record = image_check.build_record(git=("abc1234", False), **kwargs)
    assert record["working_tree"] == tree_state.unknown()
