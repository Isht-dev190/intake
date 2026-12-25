"""Checks between compose.yaml and the code it configures, read as files: no Docker, no database.
(The checks against the running containers are in test_parse_sandbox.py.)"""

import ast
import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
COMPOSE = (REPO / "compose.yaml").read_text(encoding="utf-8")
SUPERVISOR = REPO / "apps" / "parser" / "src" / "intake_parser" / "supervisor.py"


def _service(name: str) -> str:
    """The text of one top-level service block in compose.yaml."""
    match = re.search(rf"^  {re.escape(name)}:\n((?:    .*\n|\s*\n)+)", COMPOSE, re.MULTILINE)
    assert match is not None, name
    return match.group(1)


def _supervisor_constant(name: str) -> object:
    tree = ast.parse(SUPERVISOR.read_text(encoding="utf-8"))
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value is not None
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {SUPERVISOR}")


def test_the_parser_healthcheck_is_the_command_its_cleanup_spares() -> None:
    """Follow-up 33: the supervisor's cleanup leaves Docker's healthcheck running only when its
    command line is exactly HEALTHCHECK_ARGV; a changed healthcheck would be killed again."""
    line = re.search(r"^      test: (\[.*\])$", _service("parser"), re.MULTILINE)
    assert line is not None
    test = json.loads(line.group(1))
    assert test[0] == "CMD"
    assert tuple(test[1:]) == _supervisor_constant("HEALTHCHECK_ARGV")


def test_the_parser_healthcheck_runs_isolated_and_is_spared_only_for_its_timeout() -> None:
    """Review of 2026-12-25 (High): the healthcheck runs as root in /tmp, which children write, so
    it must be `python -I` (no current directory on sys.path, no PYTHON* variables). The cleanup
    spares it for at most HEALTHCHECK_TIMEOUT_S, which must be the Compose timeout."""
    argv = _supervisor_constant("HEALTHCHECK_ARGV")
    assert isinstance(argv, tuple)
    assert argv[:4] == ("python", "-I", "-B", "-c")
    timeout = re.search(r"^      timeout: (\d+)s$", _service("parser"), re.MULTILINE)
    assert timeout is not None
    assert float(timeout.group(1)) == _supervisor_constant("HEALTHCHECK_TIMEOUT_S")


def test_the_parser_image_is_labelled_with_its_commit() -> None:
    """Follow-up 44: compose.yaml passes the commit as a build argument, and the parser image's
    runtime stage turns it into the OCI revision label."""
    assert "GIT_REVISION: ${INTAKE_GIT_REVISION:-unknown}" in _service("parser")
    dockerfile = (REPO / "apps" / "parser" / "Dockerfile").read_text(encoding="utf-8")
    runtime = dockerfile.split("FROM base AS runtime", 1)[1].split("\nFROM ", 1)[0]
    assert "ARG GIT_REVISION=unknown" in runtime
    assert "LABEL org.opencontainers.image.revision=$GIT_REVISION" in runtime
