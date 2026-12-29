"""Follow-up 523 in scripts/probe_ollama.py: the record keeps `working_tree_dirty` with its old
meaning and adds the `tree_state` block (loaded by path, so the probe still needs no installed
package), and the "dirty tree" note ignores an earlier run's untracked record.

Standard library and pytest only: the CI `ci-scripts` job runs these with no other package.
"""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_probe_ollama import MODEL, FakeOllama, _no_ambient_config, ollama, probe

__all__ = ["_no_ambient_config", "ollama"]  # fixtures, used by name

RECORDS_ONLY: dict[str, Any] = {
    "verified": True,
    "dirty": False,
    "dirty_tracked": False,
    "untracked_count": 1,
    "untracked_other_count": 0,
    "untracked_records": ["docs/runs/ollama-probe-20261228-090000-000-abcd.json"],
}
TRACKED: dict[str, Any] = {
    **RECORDS_ONLY,
    "dirty": True,
    "dirty_tracked": True,
    "untracked_count": 0,
    "untracked_records": [],
}


def test_the_shared_helper_is_the_eval_package_file() -> None:
    assert Path(probe.tree_state.__file__).resolve() == probe.TREE_STATE.resolve()
    assert probe.tree_state.RECORD_DIRS == ("docs/runs/", "docs/incidents/")


def _run(fake: FakeOllama, out: Path, git: Any) -> dict[str, Any]:
    args = ["--url", fake.url, "--model", MODEL, "--allow-loopback", "--out-dir", str(out)]
    probe.main(args, git=git)
    (path,) = out.glob("ollama-probe-*.json")
    record: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return record


@pytest.mark.parametrize(
    ("block", "old_flag", "noted"),
    [(RECORDS_ONLY, True, False), (TRACKED, True, True)],
)
def test_the_record_and_the_note(
    ollama: FakeOllama,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    block: dict[str, Any],
    old_flag: bool,
    noted: bool,
) -> None:
    record = _run(ollama, tmp_path, lambda: ("abc1234", old_flag, block))
    assert record["working_tree_dirty"] is old_flag  # the old meaning, kept
    assert record["working_tree"] == block
    printed = capsys.readouterr().out
    assert ("working tree is dirty" in printed) is noted


def test_a_pair_claims_nothing_and_the_old_flag_decides_the_note(
    ollama: FakeOllama, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Negative: an injected pair (no block) records an unverified block, never a clean tree."""
    record = _run(ollama, tmp_path, lambda: ("abc1234", True))
    assert record["working_tree"]["verified"] is False
    assert record["working_tree"]["dirty"] is None
    assert "working tree is dirty" in capsys.readouterr().out


def test_git_snapshot_outside_a_repository_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(probe, "REPO_ROOT", tmp_path)
    sha, dirty, block = probe.git_snapshot()
    assert (sha, dirty, block["verified"], block["dirty"]) == ("unknown", True, False, None)


def test_git_snapshot_in_a_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def git(*args: str) -> None:
        # Fixed arguments, git from PATH, in a temporary folder of its own.
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    git("add", "a.txt")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "a")
    (tmp_path / "docs" / "runs").mkdir(parents=True)
    (tmp_path / "docs" / "runs" / "ollama-probe-20261228-090000-000-abcd.json").write_text(
        "{}\n", encoding="utf-8"
    )
    monkeypatch.setattr(probe, "REPO_ROOT", tmp_path)
    sha, dirty, block = probe.git_snapshot()
    assert len(sha) >= 7 and dirty is True
    assert block["dirty"] is False and block["untracked_records"] == [
        "docs/runs/ollama-probe-20261228-090000-000-abcd.json"
    ]
