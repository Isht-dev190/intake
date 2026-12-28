"""Follow-up 141, the readers' own key check: every function that loads an object from the
store by a row's key (`<store>.get(UPLOADS | ARTEFACTS, ...)` or `.stream(...)`) also calls
`blobstore.key_matches` before it, so a row whose key isn't `{tenant_id}/{sha256}` is never read.
A source scan of the API and eval packages, so a new reader without the check fails here; the
behaviour of each check has its own negative test (`test_sweep_c.py`, `test_sweep_followups.py`,
`test_page_image_stream.py`, `test_extract_role_reader_key.py`)."""

import ast
from pathlib import Path

REPO = Path(__file__).parents[3]
PACKAGES = (
    REPO / "apps" / "api" / "src" / "intake_api",
    REPO / "evals" / "src" / "intake_evals",
)
BUCKETS = {"UPLOADS", "ARTEFACTS"}
# The readers known to have the check: the scan must find each of them, so a scan that
# silently matches nothing fails.
KNOWN = {
    "intake_api.parse:ParseStage._parse",
    "intake_api.extract:ExtractStage._read",
    "intake_api.validate:ValidateStage._read",
    "intake_api.page_images:page_image",
    "intake_api.page_images:page_layout",
    "intake_evals.adapters:ExtractRoleReader.read",
}
# Readers without the check yet, each an open follow-up: remove one when it is fixed. Empty
# since follow-up 141 closed: a new reader without the check fails the scan.
OPEN: set[str] = set()


def _reads_by_key(node: ast.AST) -> bool:
    for call in ast.walk(node):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
            continue
        if call.func.attr not in ("get", "stream") or not call.args:
            continue
        bucket = call.args[0]
        if isinstance(bucket, ast.Name) and bucket.id in BUCKETS:
            return True
    return False


def _checks_key(node: ast.AST) -> bool:
    return any(
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "key_matches"
        for call in ast.walk(node)
    )


def _readers() -> dict[str, bool]:
    """Each function reading an object by key, by `module:Class.function`, and whether it
    checks the key."""
    found: dict[str, bool] = {}
    for package in PACKAGES:
        for path in sorted(package.rglob("*.py")):
            module = f"{package.name}.{path.stem}"
            tree = ast.parse(path.read_text(encoding="utf-8"))
            scopes: list[tuple[str, ast.AST]] = []
            for top in tree.body:
                if isinstance(top, ast.ClassDef):
                    scopes += [
                        (f"{top.name}.{f.name}", f)
                        for f in top.body
                        if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef)
                    ]
                elif isinstance(top, ast.FunctionDef | ast.AsyncFunctionDef):
                    scopes.append((top.name, top))
            for name, function in scopes:
                if _reads_by_key(function):
                    found[f"{module}:{name}"] = _checks_key(function)
    return found


def test_every_reader_by_key_checks_the_key_first() -> None:
    readers = _readers()
    assert set(readers) >= KNOWN | OPEN, set(readers)
    unchecked = {name for name, checked in readers.items() if not checked}
    assert not unchecked - OPEN, f"readers without key_matches: {sorted(unchecked - OPEN)}"
    fixed = sorted(OPEN - unchecked)
    assert not fixed, f"now checked: remove from OPEN and close follow-up 141: {fixed}"


def test_the_scan_sees_a_reader_without_the_check() -> None:
    """Negative: the scan itself tells a reader without the check from one with it."""
    bad = ast.parse("async def read(store, row):\n    return await store.get(ARTEFACTS, row.k)\n")
    good = ast.parse(
        "async def read(store, row):\n"
        "    if not key_matches(row.k, row.t, row.s):\n"
        "        raise ValueError\n"
        "    return await store.get(ARTEFACTS, row.k)\n"
    )
    assert _reads_by_key(bad) and not _checks_key(bad)
    assert _reads_by_key(good) and _checks_key(good)
