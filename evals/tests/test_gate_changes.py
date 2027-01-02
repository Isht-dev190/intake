"""`gate-changes` (follow-up 103): a warning when extraction code changes and no run is recorded."""

import subprocess

import pytest

from intake_evals.__main__ import main
from intake_evals.gate import (
    EXTRACTION_PATHS,
    WARN_UNRECORDED,
    check_changes,
    git_diff,
    unrecorded_extraction_changes,
)

PROMPT = "apps/api/src/intake_api/extract.py"
SCHEMA = "packages/schemas/src/intake_schemas/receipt.py"
# Committed records: a run on the dev selection sample, and one on the dev holdout.
DEV_RECORD = "docs/runs/eval-20261231-135027-894-b5b3.json"
HOLDOUT_RECORD = "docs/runs/eval-20261231-173111-084-0d0f.json"


def test_every_watched_path_exists() -> None:
    """A renamed file would silently drop out of the check."""
    from intake_evals.harness import REPO_ROOT

    assert [p for p in EXTRACTION_PATHS if not (REPO_ROOT / p).is_file()] == []


def test_an_extraction_change_without_a_new_record_warns(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    changes = [("M", PROMPT), ("M", SCHEMA), ("M", "docs/STATUS.md")]
    assert check_changes("main", lambda base: changes) == 0
    out = capsys.readouterr().out
    assert f"{WARN_UNRECORDED} ({PROMPT}, {SCHEMA})" in out
    assert "::warning title=eval gate::" in out
    assert "docs/STATUS.md" not in out


def test_an_added_eval_record_satisfies_the_check(capsys: pytest.CaptureFixture[str]) -> None:
    changes = [("M", PROMPT), ("A", DEV_RECORD)]
    assert unrecorded_extraction_changes(changes) == []
    assert check_changes("main", lambda base: changes) == 0
    assert "no extraction change without a recorded run" in capsys.readouterr().out


@pytest.mark.parametrize(
    "record",
    [
        ("M", DEV_RECORD),  # an edited record is not a run
        ("D", DEV_RECORD),
        ("A", HOLDOUT_RECORD),  # the gate pairs it with no baseline
        ("A", "docs/runs/eval-20261225-090000-000-abcd.json"),  # no such file: nothing was read
        ("A", "docs/runs/parse-soak-20261225-090000.json"),  # not an eval record
        ("A", "evals/tests/fixtures/gate/eval-x.json"),  # not in docs/runs
        ("A", "docs/runs/stopped-eval-20261226-124737-331-c63f.json"),  # a failure record
    ],
)
def test_only_an_added_eval_record_counts_as_a_new_run(record: tuple[str, str]) -> None:
    """Negative: editing, deleting or adding another kind of record still warns."""
    assert unrecorded_extraction_changes([("M", PROMPT), record]) == [PROMPT]


def test_a_prompt_candidate_record_is_not_the_new_run() -> None:
    """Negative (review of 2027-01-01): it did not send the prompt the extract stage runs."""
    candidate = ("A", "docs/runs/eval-20270101-070020-287-db8e.json")
    control = ("A", "docs/runs/eval-20270101-064116-264-235e.json")
    assert unrecorded_extraction_changes([("M", PROMPT), candidate]) == [PROMPT]
    assert unrecorded_extraction_changes([("M", PROMPT), candidate, control]) == []


def test_a_holdout_record_beside_a_dev_record_does_not_hide_it() -> None:
    changes = [("M", PROMPT), ("A", HOLDOUT_RECORD), ("A", DEV_RECORD)]
    assert unrecorded_extraction_changes(changes) == []


def test_parser_and_dependency_lock_changes_warn() -> None:
    """Review of 2026-12-25 (Low): a Docling bump (apps/parser/uv.lock) changes parsed text and a
    provider SDK bump (apps/api/uv.lock) changes model calls; both are extraction changes."""
    for path in (
        "apps/parser/uv.lock",
        "apps/api/uv.lock",
        "apps/parser/src/intake_parser/child.py",
    ):
        assert unrecorded_extraction_changes([("M", path)]) == [path]


@pytest.mark.parametrize("path", ["apps/parser/Dockerfile", "apps/parser/models.sha256"])
def test_parser_image_changes_warn(path: str) -> None:
    """Review of 2026-12-26 (Low): Dependabot moves the parser's base-image digest weekly, and
    tesseract-ocr comes from that image's apt; the model manifest pins Docling's models. Either
    can change the OCR text every recorded mode reads."""
    assert unrecorded_extraction_changes([("M", path)]) == [path]


def test_changes_outside_extraction_never_warn() -> None:
    changes = [("M", "apps/api/src/intake_api/review.py"), ("A", "evals/src/intake_evals/x.py")]
    assert unrecorded_extraction_changes(changes) == []


def test_a_failed_diff_is_refused_not_passed(capsys: pytest.CaptureFixture[str]) -> None:
    """Negative: a shallow clone or a bad ref must not read as "nothing changed"."""

    def broken(base: str) -> list[tuple[str, str]]:
        raise subprocess.CalledProcessError(128, ["git", "diff"])

    assert check_changes("no-such-ref", broken) == 2
    assert "changes not checked" in capsys.readouterr().out


def test_the_real_diff_runs_against_this_checkout(capsys: pytest.CaptureFixture[str]) -> None:
    """HEAD against itself: git answers, and nothing between them changed."""
    assert git_diff("HEAD") == []
    assert main(["gate-changes", "--base", "HEAD"]) == 0
    assert main(["gate-changes", "--base", "refs/heads/no-such-branch-x"]) == 2
    assert main(["gate-changes", "--base=--output=x"]) == 2  # an option is never passed on
    assert "changes not checked" in capsys.readouterr().out
