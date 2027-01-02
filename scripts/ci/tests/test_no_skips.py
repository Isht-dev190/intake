from pathlib import Path

import no_skips

PASSED = '<testcase classname="tests.test_parse_sandbox" name="test_a" time="0.1"/>'
SKIPPED = (
    '<testcase classname="tests.test_parse_sandbox" name="test_b" time="0">'
    '<skipped type="pytest.skip" message="compose service \'parser\' is not running"/>'
    "</testcase>"
)


def _report(tmp_path: Path, *cases: str) -> Path:
    path = tmp_path / "report.xml"
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest">'
        + "".join(cases)
        + "</testsuite></testsuites>",
        encoding="utf-8",
    )
    return path


def test_a_report_with_only_passes_is_ok(tmp_path: Path) -> None:
    assert no_skips.main([str(_report(tmp_path, PASSED, PASSED))]) == 0


def test_a_skipped_test_fails(tmp_path: Path, capsys) -> None:
    assert no_skips.main([str(_report(tmp_path, PASSED, SKIPPED))]) == 1
    out = capsys.readouterr().out
    assert "::error::skipped: tests.test_parse_sandbox::test_b" in out
    assert "not running" in out


def test_an_empty_report_fails(tmp_path: Path) -> None:
    assert no_skips.main([str(_report(tmp_path))]) == 1


def test_a_missing_report_fails(tmp_path: Path) -> None:
    assert no_skips.main([str(tmp_path / "absent.xml")]) == 1


def test_wrong_usage_is_exit_2() -> None:
    assert no_skips.main([]) == 2
