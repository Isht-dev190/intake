"""--showcase-only: the static showcase checked without the app (follow-up 126).

A separate module: main() starts its own Playwright. The app URL points at a closed port, so a
run that touched the app at all would be a setup error.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path

import check_screens as cs
import pytest


def _closed_port_url() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


def _record(folder: Path) -> dict:
    files = list(folder.glob("browser-check-*.json"))
    assert len(files) == 1
    return json.loads(files[0].read_text(encoding="utf-8"))


def test_showcase_only_checks_the_showcase_and_never_the_app(base_url: str, tmp_path: Path) -> None:
    code = cs.main(
        [
            "--web-url",
            _closed_port_url(),
            "--showcase-only",
            "--showcase-url",
            base_url,
            "--screens",
            "/good.html",
            "--no-screenshots",
            "--record-dir",
            str(tmp_path),
        ]
    )
    assert code == 0
    record = _record(tmp_path)
    assert record["showcase_only"] is True
    assert record["screens_checked"] == ["showcase:/good.html"]  # no app screen, no interactions
    assert [s["build"] for s in record["screens"]] == ["showcase"]
    assert record["ok"] is True


def test_showcase_only_fails_a_failing_showcase_page(base_url: str, tmp_path: Path) -> None:
    code = cs.main(
        [
            "--showcase-only",
            "--showcase-url",
            base_url,
            "--screens",
            "/console_error.html",
            "--no-screenshots",
            "--record-dir",
            str(tmp_path),
        ]
    )
    assert code == 1
    assert _record(tmp_path)["summary"]["failed"] == 1


def test_showcase_only_without_a_showcase_url_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        cs.main(["--showcase-only", "--record-dir", str(tmp_path)])
    assert exc.value.code == 2
    assert not list(tmp_path.glob("browser-check-*.json"))


def test_an_unreachable_showcase_is_a_setup_error_without_a_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cs.main(
        [
            "--showcase-only",
            "--showcase-url",
            _closed_port_url(),
            "--no-screenshots",
            "--record-dir",
            str(tmp_path),
        ]
    )
    assert code == 2
    assert not list(tmp_path.glob("browser-check-*.json"))
    assert "ERR_CONNECTION_REFUSED" in capsys.readouterr().err


def test_the_showcase_list_covers_every_showcase_route() -> None:
    """The `*.showcase.tsx` routes (docs/showcase.md), with the build's trailing slashes."""
    assert cs.SHOWCASE_SCREENS == ["/", "/documents/", "/runs/", "/review/", "/sign-in/"]
