import re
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


def test_the_scrypt_timing_script_runs_the_backend_job(repo: Path) -> None:
    # Its tests are apps/api/tests/test_sessions_scrypt_timing.py (follow-up 111), run by backend.
    (repo / "scripts").mkdir()
    (repo / "scripts/time_scrypt.py").write_text("x = 1\n", encoding="utf-8")
    _commit(repo, "timing script")
    result = changes.decide("pull_request")
    assert result["backend"] is True
    assert result["ci"] is False
    assert result["frontend"] is False


def test_the_grounding_vector_generator_runs_the_backend_job(repo: Path) -> None:
    # Follow-up 462: its tests are apps/api/tests/test_grounding_vectors.py, run by backend.
    (repo / "scripts").mkdir()
    (repo / "scripts/grounding_vectors.py").write_text("x = 1\n", encoding="utf-8")
    _commit(repo, "generator")
    result = changes.decide("pull_request")
    assert result["backend"] is True
    assert result["frontend"] is False
    assert result["ci"] is False


def test_the_grounding_vectors_run_the_frontend_job_too(repo: Path) -> None:
    # Follow-up 441: apps/web/scripts/field-boxes.test.mjs reads them.
    path = repo / "apps/api/tests/data/grounding-vectors.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    _commit(repo, "vectors")
    result = changes.decide("pull_request")
    assert result["frontend"] is True
    assert result["backend"] is True


def test_another_api_test_file_does_not_run_the_frontend_job(repo: Path) -> None:
    # Negative: only the data files the web tests read.
    path = repo / "apps/api/tests/data/other-cases.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    _commit(repo, "other data")
    assert changes.decide("pull_request")["frontend"] is False


def test_a_compose_change_runs_the_parser_job(repo: Path) -> None:
    # The parser job tests with compose.yaml's sandbox flags (follow-up 32).
    (repo / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    _commit(repo, "compose")
    result = changes.decide("pull_request")
    assert result["parser"] is True
    assert result["backend"] is True


@pytest.mark.parametrize(
    ("path", "backend"),
    [
        ("scripts/probe_ollama.py", True),
        ("scripts/probe_deliver_network.py", True),
        ("scripts/probe_record.py", True),
        ("scripts/probe_parse_pages.py", True),
        ("scripts/probe_large_upload.py", True),
        ("scripts/probe_cord_orientation.py", True),
        # probe_record.py copies its revision_record; a parity test in scripts/ci checks it.
        ("scripts/fault_drill.py", True),
        ("infra/tailscale/policy.hujson", False),
    ],
)
def test_the_ollama_probe_and_tailscale_policy_run_the_ci_scripts_job(
    repo: Path, path: str, backend: bool
) -> None:
    # Follow-up 225: the probe's tests run in ci-scripts, and ruff over the probe in backend.
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text("{}\n", encoding="utf-8")
    _commit(repo, "probe or policy")
    result = changes.decide("pull_request")
    assert result["ci"] is True
    assert result["backend"] is backend


def test_a_script_with_no_tests_in_scripts_ci_does_not_run_the_ci_scripts_job(repo: Path) -> None:
    # Negative: only the probes whose tests live in scripts/ci (and their shared helper).
    (repo / "scripts").mkdir()
    (repo / "scripts/upload_dataset.py").write_text("x = 1\n", encoding="utf-8")
    _commit(repo, "another script")
    assert changes.decide("pull_request")["ci"] is False


def test_the_tree_state_helper_the_probe_loads_runs_the_ci_scripts_job(repo: Path) -> None:
    # Follow-up 591: scripts/probe_ollama.py loads it by path.
    path = repo / "evals/src/intake_evals/tree_state.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n", encoding="utf-8")
    _commit(repo, "tree state")
    assert changes.decide("pull_request")["ci"] is True


def test_another_eval_module_does_not_run_the_ci_scripts_job(repo: Path) -> None:
    # Negative: only the helper the probe loads, not the eval package.
    path = repo / "evals/src/intake_evals/harness.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n", encoding="utf-8")
    _commit(repo, "harness")
    assert changes.decide("pull_request")["ci"] is False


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


# -- the workflow itself (the real files in this repo) --------------------------------------

REPO = Path(__file__).resolve().parents[3]
CI = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")


def test_ci_takes_its_service_images_from_compose_only() -> None:
    """Follow-up 20: Postgres and the object store start from compose.yaml (the digests
    Dependabot updates), so the workflow names no image of its own that could drift: no job
    `services:`, no `container:`, no image digest."""
    assert "docker compose up" in CI
    assert not re.search(r"^\s+(services|container):", CI, re.MULTILINE)
    assert "@sha256:" not in CI


def test_ci_runs_the_parser_tests_with_composes_sandbox_flags() -> None:
    """Follow-up 32: the parser job uses apps/parser/compose.test.yaml, which extends the
    `parser` service; the sandbox flags are not repeated by hand in the workflow."""
    assert "docker compose -f apps/parser/compose.test.yaml run" in CI
    assert "docker run" not in CI
    for flag in ("--read-only", "--cap-add", "--cap-drop", "--ipc", "--pids-limit", "--tmpfs"):
        assert flag not in CI, flag
    test_compose = (REPO / "apps/parser/compose.test.yaml").read_text(encoding="utf-8")
    assert re.search(r"extends:\s+file: \.\./\.\./compose\.yaml\s+service: parser", test_compose)
    # Only the image, the network, the healthcheck and the restart policy differ.
    overridden = set(re.findall(r"^    (\w+):", test_compose, re.MULTILINE))
    assert overridden == {
        "extends",
        "build",
        "image",
        "network_mode",
        "networks",
        "healthcheck",
        "restart",
    }


def test_ci_warns_on_extraction_changes_without_a_recorded_run() -> None:
    """Follow-up 103: the eval-gate job runs `gate-changes` on pull requests, against the merge
    commit's first parent, which its depth-2 checkout fetches."""
    job = CI.split("\n  eval-gate:\n", 1)[1].split("\n  frontend:\n", 1)[0]
    assert "fetch-depth: 2" in job
    # A parser-only PR changes a watched path (child.py, its lock file): the job runs for it too.
    assert (
        "if: needs.changes.outputs.backend == 'true' || needs.changes.outputs.parser == 'true'"
        in job
    )
    step = job.split("- name: Extraction changed without a new recorded run", 1)[1]
    step = step.split("\n      - ", 1)[0]
    assert "if: github.event_name == 'pull_request'" in step
    assert "python -m intake_evals gate-changes --base HEAD^1" in step
