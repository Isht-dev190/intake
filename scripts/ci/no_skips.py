"""Fail a CI step when a pytest JUnit report has a skipped test, or no test at all.

The Compose-level sandbox tests (apps/api/tests/test_parse_sandbox.py) skip when the parser stack
isn't running, which is right on a laptop and wrong in the CI job that starts that stack for
them (follow-up 25): there a skip means the job tested nothing. pytest has no "fail on skip", so
the job writes `--junitxml` and this reads it.

    python3 scripts/ci/no_skips.py report.xml
"""

import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def problems(report: Path) -> list[str]:
    root = ET.parse(report).getroot()  # noqa: S314 - the job's own pytest output
    cases = list(root.iter("testcase"))
    if not cases:
        return ["the report has no test case: nothing was tested"]
    out = []
    for case in cases:
        name = f"{case.get('classname', '')}::{case.get('name', '')}"
        skipped = case.find("skipped")
        if skipped is not None:
            out.append(f"skipped: {name} ({skipped.get('message', '')})")
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: no_skips.py <junit report>", file=sys.stderr)
        return 2
    report = Path(argv[0])
    if not report.is_file():
        print(f"::error::no JUnit report at {report}")
        return 1
    found = problems(report)
    for line in found:
        print(f"::error::{line}")
    if found:
        return 1
    print(f"{report.name}: no skipped test")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
