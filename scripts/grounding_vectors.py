"""Regenerate the Unicode-dependent parts of the shared grounding vectors (follow-ups 441, 462).

Validate's grounding (`intake_api.rules.grounded`, `rules._norm`) and the review page's matcher
(`apps/web/src/lib/field-boxes.ts`) must fold case the same way. The browser lower-cases with
`toLowerCase` and folds the rest itself: `FOLD` in field-boxes.ts, plus Cherokee by range. Both
come from this Python's Unicode tables, so a Python with another Unicode version makes
`tests/test_grounding_vectors.py` fail until they are regenerated. This script makes them:

- in `apps/api/tests/data/grounding-vectors.json`: `unicode_version`, `casefold_exceptions`
  (every NFKC-stable character whose `casefold` is not its `lower`), `casefold_exceptions_norm`
  (their `rules._norm`) and the `about` line that names the version;
- in `apps/web/src/lib/field-boxes.ts`: the body of the `FOLD` map (the exceptions outside the
  Cherokee ranges `foldChar` handles).

It never rewrites the hand-written `grounded` and `norm` cases: their answers are validate's
behaviour, and a changed answer is a change to validate, reviewed as one. `--check` reports a
case whose answer this Python no longer gives, and fails.

    cd apps/api
    uv run --no-sync python ../../scripts/grounding_vectors.py --check   # exit 1 if stale
    uv run --no-sync python ../../scripts/grounding_vectors.py --write

Known gap (follow-up 462), not fixed by regenerating: the browser's `toLowerCase` and NFKC come
from its own ICU (Node 26 ships Unicode 17), which knows letters Python 3.12's Unicode 15.0 does
not (Garay, some Latin and Beria Erfe letters). The browser lower-cases those and Python leaves
them, so a value written in them can be outlined on a line validate did not ground it on. Both
tests pin today's behaviour for one such letter (U+10D50 GARAY CAPITAL LETTER A).

Exit codes: 0 up to date (or written), 1 stale under `--check` or a hand-written answer changed,
2 a file is not in the shape this script expects.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any

from intake_api import rules

REPO_ROOT = Path(__file__).resolve().parents[1]
VECTORS = REPO_ROOT / "apps" / "api" / "tests" / "data" / "grounding-vectors.json"
FIELD_BOXES = REPO_ROOT / "apps" / "web" / "src" / "lib" / "field-boxes.ts"

# field-boxes.ts `foldChar`: Cherokee folds to its capitals, by these ranges, not by `FOLD`.
# (first, last, offset): a code point in [first, last] folds to code point + offset.
CHEROKEE = ((0x13A0, 0x13F5, 0), (0x13F8, 0x13FD, -8), (0xAB70, 0xABBF, 0x13A0 - 0xAB70))

FOLD_START = "const FOLD: ReadonlyMap<number, string> = new Map([\n"
FOLD_END = "\n]);\n"
ABOUT_VERSION = re.compile(r"\(Unicode \d+\.\d+\.\d+, NFKC-stable\)")


class ShapeError(Exception):
    """A file is not what this script was written against (exit 2)."""


def casefold_exceptions() -> list[str]:
    """Every assigned, NFKC-stable character whose `casefold` differs from its `lower`."""
    return [
        chr(cp)
        for cp in range(0x110000)
        if not 0xD800 <= cp <= 0xDFFF
        and unicodedata.category(chr(cp)) != "Cn"
        and unicodedata.normalize("NFKC", chr(cp)) == chr(cp)
        and chr(cp).casefold() != chr(cp).lower()
    ]


def _cherokee(cp: int) -> int | None:
    for first, last, offset in CHEROKEE:
        if first <= cp <= last:
            return cp + offset
    return None


def _js_string(text: str) -> str:
    return "".join(f"\\u{ord(c):04x}" if ord(c) <= 0xFFFF else f"\\u{{{ord(c):x}}}" for c in text)


def fold_body(exceptions: list[str]) -> str:
    """The `FOLD` entries: each exception outside the Cherokee ranges, to its casefold. The
    Cherokee ones must fold as `foldChar`'s ranges say, or the ranges need a change by hand."""
    lines = []
    for char in exceptions:
        cp = ord(char)
        cherokee = _cherokee(cp)
        if cherokee is not None:
            if char.casefold() != chr(cherokee):
                raise ShapeError(
                    f"U+{cp:04X} folds to {char.casefold()!r}, not as foldChar's Cherokee range"
                    " says: change the ranges in field-boxes.ts and CHEROKEE here by hand"
                )
            continue
        lines.append(f'  [0x{cp:04x}, "{_js_string(char.casefold())}"],')
    return "\n".join(lines)


def build_vectors(current: dict[str, Any]) -> dict[str, Any]:
    exceptions = casefold_exceptions()
    joined = " ".join(exceptions)
    version = unicodedata.unidata_version
    about = current.get("about")
    if not isinstance(about, str) or not ABOUT_VERSION.search(about):
        raise ShapeError("grounding-vectors.json `about` no longer names the Unicode version")
    out = dict(current)
    out["about"] = ABOUT_VERSION.sub(f"(Unicode {version}, NFKC-stable)", about)
    out["unicode_version"] = version
    out["casefold_exceptions"] = joined
    out["casefold_exceptions_norm"] = rules._norm(joined)
    return out


def changed_answers(vectors: dict[str, Any]) -> list[str]:
    """Hand-written cases whose expected answer this Python's validate no longer gives."""
    wrong = []
    for case in vectors.get("grounded", []):
        got = rules.grounded(case["value"], rules._norm(case["text"]))
        if got is not case["grounded"]:
            wrong.append(f"grounded {case['value']!r} in {case['text']!r}: now {got}")
    for case in vectors.get("norm", []):
        got = rules._norm(case["text"])
        if got != case["norm"]:
            wrong.append(f"norm of {case['text']!r}: now {got!r}")
    return wrong


def build_field_boxes(source: str, exceptions: list[str]) -> str:
    start = source.find(FOLD_START)
    end = source.find(FOLD_END, start)
    if start < 0 or end < 0 or source.count(FOLD_START) != 1:
        raise ShapeError("field-boxes.ts has no single `const FOLD ... new Map([` block")
    body_start = start + len(FOLD_START)
    return source[:body_start] + fold_body(exceptions) + source[end:]


def dump(vectors: dict[str, Any]) -> str:
    return json.dumps(vectors, indent=1, ensure_ascii=True) + "\n"


def plan() -> tuple[str, str, str, str, list[str]]:
    """(vectors now, vectors made, field-boxes now, field-boxes made, changed hand answers)."""
    vectors_now = VECTORS.read_text(encoding="utf-8")
    boxes_now = FIELD_BOXES.read_text(encoding="utf-8")
    current = json.loads(vectors_now)
    made = build_vectors(current)
    boxes_made = build_field_boxes(boxes_now, made["casefold_exceptions"].split(" "))
    return vectors_now, dump(made), boxes_now, boxes_made, changed_answers(current)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="exit 1 if a regenerated part differs")
    mode.add_argument("--write", action="store_true", help="write the regenerated parts")
    args = parser.parse_args(argv)
    try:
        vectors_now, vectors_made, boxes_now, boxes_made, wrong = plan()
    except (ShapeError, json.JSONDecodeError, KeyError) as err:
        print(f"refused: {err}", file=sys.stderr)
        return 2
    stale = [
        name
        for name, now, made in (
            (VECTORS.name, vectors_now, vectors_made),
            (FIELD_BOXES.name, boxes_now, boxes_made),
        )
        if now != made
    ]
    for line in wrong:
        print(f"hand-written answer changed (not rewritten): {line}", file=sys.stderr)
    if args.write:
        if vectors_now != vectors_made:
            VECTORS.write_text(vectors_made, encoding="utf-8", newline="\n")
        if boxes_now != boxes_made:
            FIELD_BOXES.write_text(boxes_made, encoding="utf-8", newline="\n")
        print(f"Unicode {unicodedata.unidata_version}: wrote {', '.join(stale) or 'nothing'}")
        return 1 if wrong else 0
    if stale:
        print(f"stale for Unicode {unicodedata.unidata_version}: {', '.join(stale)}")
    return 1 if stale or wrong else 0


if __name__ == "__main__":
    sys.exit(main())
