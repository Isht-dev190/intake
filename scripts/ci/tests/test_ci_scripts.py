import subprocess
from pathlib import Path

import changes
import gate
import pytest


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", message)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo whose HEAD^1 is a base with one file per area. Tests add a second commit on top."""
    _git(tmp_path, "init", "-q")
    for name in ("apps/api/mod.py", "apps/web/page.tsx", "docs/notes.md"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    _commit(tmp_path, "base")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_docs_only_change_skips_every_filtered_job(repo: Path) -> None:
    (repo / "docs/notes.md").write_text("changed\n", encoding="utf-8")
    _commit(repo, "docs")
    assert changes.decide("pull_request") == {
        "backend": False,
        "frontend": False,
        "parser": False,
        "ci": False,
    }


def test_rename_out_of_an_app_counts_for_that_app(repo: Path) -> None:
    (repo / "evals").mkdir()
    _git(repo, "mv", "apps/api/mod.py", "evals/mod.py")
    _commit(repo, "move")
    assert changes.decide("pull_request")["backend"] is True


def test_linted_repo_script_counts_for_backend(repo: Path) -> None:
    # The backend job runs ruff over scripts/ (ci.yml), so a change there must trigger it.
    (repo / "scripts").mkdir()
    (repo / "scripts/fetch_cord.py").write_text("x = 1\n", encoding="utf-8")
    _commit(repo, "script")
    result = changes.decide("pull_request")
    assert result["backend"] is True
    assert result["ci"] is False


def test_non_ascii_path_still_matches(repo: Path) -> None:
    (repo / "apps/api/reçu.json").write_text("{}\n", encoding="utf-8")
    _commit(repo, "non-ascii")
    assert changes.decide("pull_request")["backend"] is True


def test_large_change_list_still_matches(repo: Path) -> None:
    bulk = repo / "docs/bulk"
    bulk.mkdir()
    for i in range(6000):
        (bulk / f"file-with-a-long-enough-name-{i:05}.md").write_text("x\n", encoding="utf-8")
    (repo / "apps/web/page.tsx").write_text("changed\n", encoding="utf-8")
    _commit(repo, "bulk")
    result = changes.decide("pull_request")
    assert result["frontend"] is True
    assert result["backend"] is False


def test_failed_diff_runs_every_job(repo: Path) -> None:
    # Only one commit exists, so HEAD^1 can't be resolved.
    assert changes.decide("pull_request") == dict.fromkeys(changes.FILTERS, True)


def test_push_runs_every_job(repo: Path) -> None:
    assert changes.decide("push") == dict.fromkeys(changes.FILTERS, True)


def _needs(**results: str) -> dict[str, dict[str, object]]:
    needs: dict[str, dict[str, object]] = {
        "changes": {
            "result": "success",
            "outputs": {"backend": "false", "frontend": "false", "parser": "false", "ci": "false"},
        }
    }
    for job, result in results.items():
        needs[job.replace("_", "-")] = {"result": result, "outputs": {}}
    return needs


def test_gate_passes_when_filtered_jobs_are_skipped() -> None:
    needs = _needs(backend="skipped", frontend="skipped", pre_commit="success", gitleaks="success")
    assert gate.problems(needs) == []


@pytest.mark.parametrize("result", ["failure", "cancelled", None])
def test_gate_fails_on_a_job_that_did_not_succeed(result: str | None) -> None:
    needs = _needs(gitleaks="success")
    needs["backend"] = {"result": result}
    assert gate.problems(needs)


def test_gate_fails_when_changes_failed() -> None:
    needs = _needs(backend="skipped", frontend="skipped")
    needs["changes"]["result"] = "failure"
    assert gate.problems(needs)


def test_gate_fails_when_a_needed_job_was_skipped() -> None:
    needs = _needs(backend="skipped")
    needs["changes"]["outputs"] = {
        "backend": "true",
        "frontend": "false",
        "parser": "false",
        "ci": "false",
    }
    assert gate.problems(needs)


def test_gate_fails_on_empty_needs() -> None:
    assert gate.problems({})
