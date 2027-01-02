"""The showcase's link to the results registry (S8.1, S8.2; review of 2026-12-25), read as files.

- Every run the landing page names (`apps/web/src/lib/showcase.ts`) is a row of the registry
  (docs/PROJECT.md §12), and every number in its entry appears in that row, so a registry edit
  that the page doesn't follow fails here instead of drifting silently.
- `pnpm build:showcase` refuses the synthetic fixture without `--fixture`, and a recorded
  snapshot whose id or registry runs aren't registry rows (when node is on the PATH).
"""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]
PROJECT = REPO / "docs" / "PROJECT.md"
SHOWCASE_TS = REPO / "apps" / "web" / "src" / "lib" / "showcase.ts"
WEB = REPO / "apps" / "web"
FIXTURE = WEB / "fixtures" / "showcase-test-snapshot.json"
BUILD = WEB / "scripts" / "build-showcase.mjs"

_NUMBER = re.compile(r"(?<![\w.-])\d+(?:\.\d+)?(?![\w-])")


def _registry_rows() -> dict[str, str]:
    text = PROJECT.read_text(encoding="utf-8")
    section = text.split("\n## 12. Results registry", 1)[1].split("\n## ", 1)[0]
    rows: dict[str, str] = {}
    for line in section.splitlines():
        cell = re.match(r"\| ([a-z0-9][a-z0-9-]{2,99}) \|", line)
        if cell:
            rows[cell.group(1)] = line
    return rows


def _entries() -> list[tuple[str, list[str]]]:
    """(run id, the entry's string literals) for each entry naming a `runId`."""
    text = SHOWCASE_TS.read_text(encoding="utf-8")
    chunks = re.split(r"\brunId: (?=\")", text)[1:]  # values, not the type's `runId: string`
    entries = []
    for chunk in chunks:
        body = chunk.split("}", 1)[0]
        strings = re.findall(r'"((?:[^"\\]|\\.)*)"', body)
        entries.append((strings[0], strings[1:]))
    return entries


def test_every_run_the_landing_page_names_is_a_registry_row_and_its_numbers_are_in_it() -> None:
    rows = _registry_rows()
    entries = _entries()
    assert len(entries) >= 4  # REGISTRY_ENTRIES and FAILED_RUNS
    for run_id, strings in entries:
        assert run_id in rows, f"{run_id} is not a row of the results registry"
        row = rows[run_id]
        for value in strings:
            if value.startswith("docs/"):
                assert (REPO / value).is_file(), value
                continue
            for number in _NUMBER.findall(value):
                assert re.search(rf"(?<![\d.]){re.escape(number)}(?![\d.])", row), (
                    f"{run_id}: {number!r} (in {value!r}) is not in its registry row"
                )


def test_the_landing_page_quotes_no_figure_from_a_measurement_row() -> None:
    """§12: only rows whose purpose is published (test) may be quoted as results; none exists
    yet, so the page carries no figure field (labelled figures are allowed since 2026-12-29;
    none added)."""
    rows = _registry_rows()
    assert "figure" not in SHOWCASE_TS.read_text(encoding="utf-8").split("REGISTRY_ENTRIES")[1]
    for run_id, _ in _entries():
        assert "published (test)" not in rows[run_id].split("|")[3]


def test_the_readme_quotes_no_figure_from_a_measurement_row() -> None:
    """Follow-ups 129 and 134 (review of 2026-12-26): the README names the fault-drill and
    parse-soak runs by ID and quotes no figure from them ("5 of 5", "25 of 25"), as the landing
    page and docs/evals/running.md do, until §12 allows measurement rows to be quoted."""
    text = (REPO / "README.md").read_text(encoding="utf-8")
    start = text.index("Two scripts measure the running stack")
    paragraph = text[start : text.index("\n\n", start)]
    assert "fault-drill-20261225-062043" in paragraph and "parse-soak-20261224-103349" in paragraph
    assert not re.search(r"\d+ of \d+", paragraph), paragraph


def _build(*args: str) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not on the PATH")
    return subprocess.run(  # noqa: S603 (fixed command)
        [node, str(BUILD), *args],
        cwd=WEB,
        capture_output=True,
        encoding="utf-8",  # node writes UTF-8 (the message has a §)
        timeout=60,
        check=False,
    )


def _write(tmp_path: Path, name: str, data: dict[str, Any]) -> str:
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_the_showcase_build_refuses_the_fixture_and_unregistered_snapshots(
    tmp_path: Path,
) -> None:
    """The checks run before `next build`, so every refusal here exits 2 without building."""
    done = _build("--snapshot", str(FIXTURE))
    assert done.returncode == 2 and "synthetic test fixture" in done.stderr

    recorded = json.loads(FIXTURE.read_text(encoding="utf-8"))
    recorded.update(test_fixture=False, snapshot_id="showcase-20261225-000000")
    done = _build("--snapshot", _write(tmp_path, "no-runs.json", recorded))
    assert done.returncode == 2 and "names no results-registry run" in done.stderr

    recorded["related_run_ids"]["registry"] = ["parse-soak-20261224-103349"]
    path = _write(tmp_path, "unregistered.json", recorded)
    done = _build("--snapshot", path)
    assert done.returncode == 2
    missing = done.stderr.split("not in the results registry (docs/PROJECT.md §12): ", 1)[1]
    assert missing.split(". Add", 1)[0] == "showcase-20261225-000000"  # the run is a row

    done = _build("--fixture", "--snapshot", path)
    assert done.returncode == 2 and "is not the test fixture" in done.stderr
