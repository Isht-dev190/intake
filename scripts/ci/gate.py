"""The all-checks gate (ADR 0008), the only required check.

Reads the workflow's `needs` context as JSON from $NEEDS. It passes only when `changes` succeeded,
every other job succeeded or was skipped, and no job that the path filter asked for was skipped.
"""

import json
import os
import sys
from typing import Any

# Job -> the `changes` output that makes it run. Unlisted jobs run on every event, or on every PR.
FILTERED_JOBS = {
    "backend": "backend",
    "eval-gate": "backend",
    "frontend": "frontend",
    "parser": "parser",
    "zizmor": "ci",
    "ci-scripts": "ci",
}


def problems(needs: dict[str, Any]) -> list[str]:
    if not needs:
        return ["The needs context is empty."]
    found = []
    changes = needs.get("changes", {})
    if changes.get("result") != "success":
        found.append("The changes job did not succeed, so the path filter can't be trusted.")
    for job, info in sorted(needs.items()):
        result = info.get("result")
        if result not in ("success", "skipped"):
            found.append(f"{job} ended '{result}'.")
    outputs = changes.get("outputs", {})
    for job, output in FILTERED_JOBS.items():
        wanted = outputs.get(output) == "true"
        if job in needs and wanted and needs[job].get("result") == "skipped":
            found.append(f"{job} was needed ({output}=true) but skipped.")
    return found


def main() -> int:
    needs = json.loads(os.environ.get("NEEDS") or "{}")
    for job, info in sorted(needs.items()):
        print(f"{job}: {info.get('result')}")
    found = problems(needs)
    for problem in found:
        print(f"::error::{problem}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
