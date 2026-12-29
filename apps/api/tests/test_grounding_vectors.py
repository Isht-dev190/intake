"""Follow-up 441: validate's grounding (`rules.grounded`, `rules._norm`) and the review page's
matcher (`apps/web/src/lib/field-boxes.ts`, tested by `apps/web/scripts/field-boxes.test.mjs`)
run the same vectors, `tests/data/grounding-vectors.json`, so the outlines a reviewer sees can't
quietly drift from what validate trusts. Pure: no database."""

import json
import unicodedata
from pathlib import Path
from typing import Any

import pytest

from intake_api import rules
from intake_schemas.receipt import plain_text

VECTORS: dict[str, Any] = json.loads(
    (Path(__file__).parent / "data" / "grounding-vectors.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", VECTORS["grounded"], ids=lambda c: repr(c["value"])[:30])
def test_grounded_gives_every_expected_answer(case: dict[str, Any]) -> None:
    got = rules.grounded(case["value"], rules._norm(case["text"]))
    assert got is case["grounded"], case


@pytest.mark.parametrize("case", VECTORS["norm"], ids=lambda c: repr(c["text"])[:30])
def test_norm_gives_every_expected_text(case: dict[str, Any]) -> None:
    assert rules._norm(case["text"]) == case["norm"]


def test_the_vectors_hold_negative_cases() -> None:
    answers = [c["grounded"] for c in VECTORS["grounded"]]
    assert answers.count(False) >= 10 and answers.count(True) >= 10


def test_casefold_exceptions_are_every_character_folded_unlike_its_lower_case() -> None:
    """The browser lower-cases (`toLowerCase`) and folds these itself; the list must be all of
    them for this Python's Unicode, or the two matchers differ on a character missing from it.
    A Python with another Unicode version fails here until the vectors are regenerated
    (`scripts/grounding_vectors.py --write`, follow-up 462)."""
    assert unicodedata.unidata_version == VECTORS["unicode_version"]
    expected = [
        chr(cp)
        for cp in range(0x110000)
        if not 0xD800 <= cp <= 0xDFFF
        and unicodedata.category(chr(cp)) != "Cn"
        and unicodedata.normalize("NFKC", chr(cp)) == chr(cp)
        and chr(cp).casefold() != chr(cp).lower()
    ]
    assert VECTORS["casefold_exceptions"].split(" ") == expected
    assert rules._norm(VECTORS["casefold_exceptions"]) == VECTORS["casefold_exceptions_norm"]


def test_a_value_with_nothing_visible_is_never_grounded() -> None:
    """Negative: the empty pattern would otherwise match "." and the empty text."""
    for value in ("", " ", "\u200b", "\u202e"):
        for text in ("", ".", "total 4.50"):
            assert not rules.grounded(value, rules._norm(text))


def test_no_character_the_schema_keeps_normalises_to_nothing() -> None:
    """`rules.grounded`'s docstring: refusing a value that normalises to nothing changes no
    verdict, because no schema-valid value does (wave 14 review asked for this scan to be
    committed). The schema keeps a value only if `plain_text` leaves something that isn't
    whitespace (`intake_schemas.receipt._as_printed`); here every code point it keeps that way
    must keep something through `rules._norm` too. Per code point: NFKC composition only ever
    joins characters into a letter or a mark, never into whitespace, so a longer value keeps a
    character whenever one of its code points does."""
    emptied = []
    for code in range(1, 0x110000):
        if 0xD800 <= code <= 0xDFFF:
            continue  # the schema refuses lone surrogates (and NUL)
        char = chr(code)
        if plain_text(char).strip() and not rules._norm(char):
            emptied.append(f"U+{code:04X}")
    assert emptied == []


# Follow-up 462: the Unicode-dependent parts (the exception list, its norm, and field-boxes.ts's
# FOLD table) come from a committed generator, `scripts/grounding_vectors.py`, loaded by path.
GENERATOR_FILE = Path(__file__).resolve().parents[3] / "scripts" / "grounding_vectors.py"


def _generator() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("grounding_vectors_gen", GENERATOR_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_committed_vectors_and_fold_table_are_the_generators() -> None:
    vectors_now, vectors_made, boxes_now, boxes_made, wrong = _generator().plan()
    assert wrong == []
    assert vectors_now == vectors_made, "run scripts/grounding_vectors.py --write"
    assert boxes_now == boxes_made, "run scripts/grounding_vectors.py --write"


def test_the_generator_notices_a_stale_table_and_a_changed_answer() -> None:
    """Negative: an entry missing from FOLD is put back; a hand-written answer validate no longer
    gives is reported, never rewritten."""
    gen = _generator()
    boxes = gen.FIELD_BOXES.read_text(encoding="utf-8")
    entry = '  [0x00df, "\\u0073\\u0073"],\n'
    assert entry in boxes
    exceptions = VECTORS["casefold_exceptions"].split(" ")
    assert gen.build_field_boxes(boxes.replace(entry, ""), exceptions) == boxes
    flipped = dict(VECTORS, grounded=[dict(VECTORS["grounded"][0], grounded=False)])
    assert VECTORS["grounded"][0]["grounded"] is True
    assert (
        gen.changed_answers(flipped)
        and gen.build_vectors(flipped)["grounded"] == flipped["grounded"]
    )


def test_letters_newer_than_this_unicode_are_left_as_they_are() -> None:
    """The known gap of follow-up 462, pinned: U+10D50 GARAY CAPITAL LETTER A (Unicode 16) is
    unassigned for Python 3.12's Unicode 15.0, so validate leaves it; a browser on Unicode 16 or
    later lower-cases it (apps/web/scripts/field-boxes.test.mjs pins that side). A Python that
    knows Garay fails here: then regenerate and retire this pin."""
    garay = "\U00010d50"
    assert unicodedata.category(garay) == "Cn"
    assert rules._norm(garay) == garay
    assert not rules.grounded(garay, rules._norm("\U00010d70"))
