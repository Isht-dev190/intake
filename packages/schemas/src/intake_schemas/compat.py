"""The additive rule of the output contract (ADR 0026): within an event version, the event and
the receipt inside it only gain fields. And which receipt schemas event version 1 has carried.

Each version's schema is published once, as `receipt.vN.schema.json` beside this file, and then
frozen; `receipt.schema.json` is always the current one. tests/test_schemas.py runs
`additive_problems` over consecutive versions in CI, so removing, renaming or retyping a receipt
field fails until the event's `CONTRACT_VERSION` is bumped, with a new entry here. It can't see
a change of meaning: a field that keeps its name and type but gets another `description` passes,
and is for the reviewer to catch.

The event's own schema is held to the same rule (follow-up 1020): tests/test_events.py compares
`document-accepted.v1.schema.json` with every fixed copy of it published so far, in
`apps/api/tests/data`.

Not seen either: `additionalProperties` turning from true to false, or a closed object gaining a
field, which an old receiver that validates would refuse. test_events.py refuses a closed event
schema. The receipt's are closed, so a receiver must validate a receipt against the file its
`receipt_schema_version` names.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Final

# Per event version, the receipt versions it has carried, oldest first. Event version 1 began
# with receipt-v2 (6.6); receipt-v1 was never sent under it.
RECEIPT_VERSIONS: Final[dict[int, tuple[str, ...]]] = {1: ("receipt-v2", "receipt-v3")}

# Prose. `title` is Pydantic's, made from the Python name.
_IGNORED: Final = frozenset({"description", "title"})
# What may stand beside a `$ref` to a definition: any other keyword applies as well as the
# definition's own, which merging the two would hide.
_BESIDE_REF: Final = _IGNORED | {"default", "examples"}


def receipt_schema_file(version: str) -> Path:
    """`receipt-v3` is published as `receipt.v3.schema.json`."""
    return Path(__file__).with_name(f"{version.replace('-', '.')}.schema.json")


def inlined(schema: dict[str, Any]) -> dict[str, Any]:
    """`schema` with each reference to its own `$defs` replaced by what it names, so that a
    change inside a definition shows where it is used and a definition's name doesn't matter. A
    reference to another file (the event's to the receipt schema) stays as it is."""
    defs = schema.get("$defs", {})

    def walk(node: Any, within: tuple[str, ...]) -> Any:
        if isinstance(node, list):
            return [walk(item, within) for item in node]
        if not isinstance(node, dict):
            return node
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            name = ref.removeprefix("#/$defs/")
            if name in within:
                raise ValueError(f"a definition refers to itself: {name}")
            beside = {k: v for k, v in node.items() if k != "$ref"}
            if beside.keys() - _BESIDE_REF:
                raise ValueError(f"a keyword beside the reference to {name} constrains it too")
            return walk({**defs[name], **beside}, (*within, name))
        return {k: walk(v, within) for k, v in node.items()}

    found: dict[str, Any] = walk({k: v for k, v in schema.items() if k != "$defs"}, ())
    return found


def additive_problems(old: Any, new: Any, path: str = "receipt") -> list[str]:
    """Why `new` is not `old` with fields added; empty when it is. A field that was always sent
    (`required`) must still be. Anything else that differs is a problem, a wider type too: a
    receiver built for text or null breaks on a number, and one that knows an enum's values on
    another one. That includes any schema keyword this function doesn't know. References are
    compared as text: pass schemas that have `$defs` through `inlined` first."""
    problems: list[str] = []
    if not isinstance(old, dict) or not isinstance(new, dict):
        return [] if _same(old, new) else [f"{path}: changed"]
    added = (new.get("properties") or {}).keys() - (old.get("properties") or {}).keys()
    if isinstance(old.get("additionalProperties"), dict):
        # Until now such a key was one of the map's values, of their type.
        problems += [f"{path}.{name}: added to a typed map" for name in sorted(added)]
    for keyword in sorted((old.keys() | new.keys()) - _IGNORED):
        before, after = old.get(keyword), new.get(keyword)
        if keyword == "additionalProperties":
            # As a flag, a rule about unknown keys that an added field changes by itself. As a
            # schema, the type of a map's values.
            if isinstance(before, dict) or isinstance(after, dict):
                problems += additive_problems(before, after, f"{path}{{}}")
        elif keyword == "properties" and isinstance(before, dict) and isinstance(after, dict):
            for name, schema in before.items():
                if name not in after:
                    problems.append(f"{path}.{name}: removed or renamed")
                else:
                    problems += additive_problems(schema, after[name], f"{path}.{name}")
        elif keyword == "required" and isinstance(before, list) and isinstance(after, list):
            problems += [f"{path}.{n}: no longer always sent" for n in before if n not in after]
        elif keyword == "items":
            problems += additive_problems(before, after, f"{path}[]")
        elif (
            keyword == "anyOf"
            and isinstance(before, list)
            and isinstance(after, list)
            and _same(_choices(before), _choices(after))
        ):
            for one, other in zip(before, after, strict=True):
                problems += additive_problems(one, other, path)
        elif not _same(before, after):
            problems.append(f"{path}: {keyword} changed")
    return problems


def _same(one: Any, other: Any) -> bool:
    """Equal as JSON: Python also says `1 == True`."""
    return json.dumps(one, sort_keys=True) == json.dumps(other, sort_keys=True)


def _choices(any_of: list[Any]) -> list[Any]:
    """An `anyOf` list's choices, in order, with an object only as an object: it may gain fields
    (`provenance.review` is an object or null) and is compared field by field."""
    return ["object" if isinstance(c, dict) and "properties" in c else c for c in any_of]
