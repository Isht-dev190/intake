"""CI path filter (ADR 0008): decide which jobs a pull request needs.

Git does the path matching (no parsing of `--name-only` output), renames count on both sides,
and any git error makes every job run, so the filter fails closed.
"""

import os
import secrets
import subprocess
import sys

FILTERS: dict[str, list[str]] = {
    "backend": [
        "apps/api",
        "packages/schemas",
        "evals",
        # Linted by the backend job (scripts/ci has its own filter below).
        "scripts/fetch_cord.py",
        "scripts/parse_soak.py",
        "scripts/fault_drill.py",
        # Tested by apps/api/tests/test_e2e_slice.py; imports fault_drill.
        "scripts/e2e_slice.py",
        # Tested by apps/api/tests/test_runbook_drill.py; imports fault_drill and reads
        # the runbooks whose commands it runs.
        "scripts/runbook_drill.py",
        "docs/runbooks",
        "scripts/probe_ollama.py",
        "scripts/probe_deliver_network.py",
        # The dev-stack probes (follow-ups 324, 362, 367) and the helper they load by path.
        "scripts/probe_record.py",
        "scripts/probe_parse_pages.py",
        "scripts/probe_large_upload.py",
        "scripts/probe_cord_orientation.py",
        # Tested by apps/api/tests/test_sessions_scrypt_timing.py (follow-up 111).
        "scripts/time_scrypt.py",
        # Tested by apps/api/tests/test_grounding_vectors.py (follow-up 462): it makes the
        # vectors' Unicode parts and the web's fold table.
        "scripts/grounding_vectors.py",
        # Read by apps/api/tests/test_n8n_example.py.
        "examples/n8n",
        "ruff.toml",
        "compose.yaml",
        ".github/workflows/ci.yml",
        # Recorded runs: the eval-gate job (which follows this output) re-scores and gates them.
        "docs/runs",
    ],
    "frontend": [
        "apps/web",
        ".github/workflows/ci.yml",
        # Read by apps/web/scripts/sentry.test.mjs too, against the web's redaction copy.
        "apps/api/tests/data/redaction-cases.json",
        # Read by apps/web/scripts/field-boxes.test.mjs, against validate's grounding (441).
        "apps/api/tests/data/grounding-vectors.json",
    ],
    # compose.yaml: the parser job runs the tests with its `parser` service's sandbox flags.
    # It also starts the parser stack for the Compose-level sandbox tests (follow-up 25), so
    # their file, the driver's image, the driver's parse code and the modules the driver and
    # the job's setup run (settings, store, tenancy, credentials, database setup) count too;
    # any other change to the driver is covered by the full run on every push to main.
    "parser": [
        "apps/parser",
        ".dockerignore",
        "compose.yaml",
        ".github/workflows/ci.yml",
        "apps/api/Dockerfile",
        "apps/api/tests/test_parse_sandbox.py",
        "apps/api/src/intake_api/parse.py",
        "apps/api/src/intake_api/worker.py",
        "apps/api/src/intake_api/settings.py",
        "apps/api/src/intake_api/blobstore.py",
        "apps/api/src/intake_api/tenancy.py",
        "apps/api/src/intake_api/devsetup.py",
        "apps/api/src/intake_api/dbadmin.py",
    ],
    # The probe's tests and the Tailscale policy's callers live under scripts/ci (follow-up 225).
    # The probe loads the recorders' tree-state helper by path (follow-up 591), so a change to
    # the helper runs the probe's tests too. The deliver network probe's tests too (follow-up 78).
    "ci": [
        ".github",
        "scripts/ci",
        "scripts/probe_ollama.py",
        "evals/src/intake_evals/tree_state.py",
        "scripts/probe_deliver_network.py",
        # The dev-stack probes' tests (follow-ups 324, 362, 367) and the helper they share, whose
        # copy of the fault drill's `revision_record` is checked against the drill's own.
        "scripts/probe_record.py",
        "scripts/fault_drill.py",
        "scripts/probe_parse_pages.py",
        "scripts/probe_large_upload.py",
        "scripts/probe_cord_orientation.py",
        "infra/tailscale",
    ],
}


class DiffError(RuntimeError):
    pass


def _changed(base: str, head: str, paths: list[str]) -> bool:
    # --quiet exits 0 for no change, 1 for a change, anything else for an error.
    # --no-renames so a file moved out of a folder still counts as a change to that folder.
    result = subprocess.run(
        ["git", "diff", "--quiet", "--no-renames", base, head, "--", *paths], check=False
    )
    if result.returncode not in (0, 1):
        raise DiffError(f"git diff exited {result.returncode}")
    return result.returncode == 1


def _changed_files(base: str, head: str) -> list[str]:
    result = subprocess.run(
        ["git", "-c", "core.quotePath=false", "diff", "--name-only", "--no-renames", base, head],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if result.returncode != 0:
        raise DiffError(result.stderr.strip() or f"git diff exited {result.returncode}")
    return result.stdout.splitlines()


def decide(event: str, base: str = "HEAD^1", head: str = "HEAD") -> dict[str, bool]:
    """On a PR, HEAD is the merge commit and its first parent is the base it merges into."""
    if event != "pull_request":
        print(f"Full run on {event or 'an unknown event'}.")
        return dict.fromkeys(FILTERS, True)
    try:
        files = _changed_files(base, head)
        outputs = {job: _changed(base, head, paths) for job, paths in FILTERS.items()}
    except (OSError, DiffError) as exc:
        print(f"::warning::Could not diff against the base commit ({exc}); running every job.")
        return dict.fromkeys(FILTERS, True)
    # File names are PR-controlled: stop workflow-command parsing while they are printed.
    token = secrets.token_hex(16)
    print(f"Changed files ({len(files)}):")
    print(f"::stop-commands::{token}")
    for name in files:
        print(f"  {name}")
    print(f"::{token}::")
    return outputs


def main() -> int:
    outputs = decide(os.environ.get("GITHUB_EVENT_NAME", ""))
    lines = [f"{job}={str(run).lower()}" for job, run in outputs.items()]
    print("\n".join(lines))
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
