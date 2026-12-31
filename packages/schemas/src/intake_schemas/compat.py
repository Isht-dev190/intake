"""Which receipt schemas event version 1 has carried, and the rule between them (ADR 0026,
follow-up 965): within an event version a new receipt version only adds fields.

Each version's schema is published once, as `receipt.vN.schema.json` beside this file, and then
frozen; `receipt.schema.json` is always the current one. tests/test_schemas.py runs
`additive_problems` over consecutive versions in CI, so removing, renaming or retyping a receipt
field fails until the event's `CONTRACT_VERSION` is bumped, with a new entry here. It can't see
a change of meaning: a field that keeps its name and type but gets another `description` passes,
and is for the reviewer to catch.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Final

# Per event version, the receipt versions it has carried, oldest first. Event version 1 began
# with receipt-v2 (6.6); receipt-v1 was never sent under it.
RECEIPT_VERSIONS: Final[dict[int, tuple[str, ...]]] = {1: ("receipt-v2", "receipt-v3")}

# Prose, and a rule about unknown keys that an added field changes by itself.
_IGNORED: Final = frozenset({"description", "additionalProperties"})


def receipt_schema_file(version: str) -> Path:
    """`receipt-v3` is published as `receipt.v3.schema.json`."""
    return Path(__file__).with_name(f"{version.replace('-', '.')}.schema.json")


def additive_problems(old: Any, new: Any, path: str = "receipt") -> list[str]:
    """Why `new` is not `old` with fields added; empty when it is. A field that was always sent
    (`required`) must still be. Anything else that differs is a problem, a wider type too: a
    receiver built for text or null breaks on a number. That includes any schema keyword this
    function doesn't know."""
    problems: list[str] = []
    if not isinstance(old, dict) or not isinstance(new, dict):
        return [] if old == new else [f"{path}: changed"]
    for keyword in sorted((old.keys() | new.keys()) - _IGNORED):
        before, after = old.get(keyword), new.get(keyword)
        if keyword == "properties" and isinstance(before, dict) and isinstance(after, dict):
            for name, schema in before.items():
                if name not in after:
                    problems.append(f"{path}.{name}: removed or renamed")
                else:
                    problems += additive_problems(schema, after[name], f"{path}.{name}")
        elif keyword == "required" and isinstance(before, list) and isinstance(after, list):
            problems += [f"{path}.{n}: no longer always sent" for n in before if n not in after]
        elif keyword == "items":
            problems += additive_problems(before, after, f"{path}[]")
        elif before != after:
            problems.append(f"{path}: {keyword} changed")
    return problems
