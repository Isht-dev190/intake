"""Follow-up 25: CI runs the Compose-level sandbox tests, and a skip there fails the job."""

import subprocess
from pathlib import Path

import changes
import pytest

REPO = Path(__file__).resolve().parents[3]
CI = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
PARSER_JOB = CI.split("\n  parser:\n", 1)[1].split("\n  ci-scripts:\n", 1)[0]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", message)


def test_the_parser_job_starts_the_stack_and_runs_the_sandbox_tests() -> None:
    steps = [
        "uv run intake-dev credentials",
        "docker compose up -d --wait --wait-timeout 120 db s3",
        "uv run intake-db setup",
        "docker compose up -d --build --wait --wait-timeout 360 parser parse-driver",
        'uv run pytest tests/test_parse_sandbox.py -q -rA --junitxml="$RUNNER_TEMP/sandbox.xml"',
        'python3 scripts/ci/no_skips.py "$RUNNER_TEMP/sandbox.xml"',
    ]
    at = [PARSER_JOB.index(step) for step in steps]
    assert at == sorted(at), "the steps run in this order"
    # The in-container tests still run first, from the image whose runtime stage the stack reuses.
    assert PARSER_JOB.index("compose.test.yaml build parser-test") < at[0]
    sandbox = PARSER_JOB.split("- name: Sandbox tests (Compose level)", 1)[1].split("- name:", 1)[0]
    assert 'INTAKE_REQUIRE_DB_AUTH: "1"' in sandbox
    # The parser's dependency audit runs before the stack, so a failed or unhealthy stack
    # can't skip it.
    assert PARSER_JOB.index("- name: Dependency audit") < at[0]
    # No secret: the credentials are generated in the job.
    assert "secrets." not in PARSER_JOB


@pytest.mark.parametrize(
    "path",
    [
        "apps/api/tests/test_parse_sandbox.py",
        "apps/api/Dockerfile",
        "apps/api/src/intake_api/parse.py",
        "apps/api/src/intake_api/worker.py",
        "apps/api/src/intake_api/settings.py",
        "apps/api/src/intake_api/blobstore.py",
        "apps/api/src/intake_api/tenancy.py",
        "apps/api/src/intake_api/devsetup.py",
        "apps/api/src/intake_api/dbadmin.py",
    ],
)
def test_a_change_to_the_sandbox_tests_or_the_driver_runs_the_parser_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/notes.md").write_text("x\n", encoding="utf-8")
    _commit(tmp_path, "base")
    target = tmp_path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")
    _commit(tmp_path, "change")
    monkeypatch.chdir(tmp_path)
    result = changes.decide("pull_request")
    assert result["parser"] is True
    assert result["backend"] is True


def test_another_api_change_does_not_run_the_parser_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The negative case: the parser job (a 3 GB image) is not run for every API change; the
    full run on main covers the rest of the driver."""
    _git(tmp_path, "init", "-q")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/notes.md").write_text("x\n", encoding="utf-8")
    _commit(tmp_path, "base")
    target = tmp_path / "apps/api/src/intake_api/review.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")
    _commit(tmp_path, "change")
    monkeypatch.chdir(tmp_path)
    result = changes.decide("pull_request")
    assert result["parser"] is False
    assert result["backend"] is True
