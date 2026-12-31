"""The extraction prompt's field rules (no database, no model): every mode carries them, outside
the document block, and changing them changed the prompt hash the registry keys runs on."""

import string
from typing import get_args

import pytest

from intake_api.extract import PROMPT_TEMPLATE, InputMode, build_prompt, prompt_hash

MODES: tuple[InputMode, ...] = get_args(InputMode)

# `prompt_sha256` of the Ollama hybrid dev baseline `eval-20261229-194707-281-9dc0`, recorded
# under the prompt before the field rules. The new prompt must not reuse its hash.
HYBRID_HASH_BEFORE_FIELD_RULES = "36e4a3a607e0b6ddb0cda425156fbcd799fefaf5653cf33a38c8f2befbb6d757"

RULES = (
    "If no such line is printed, subtotal is null. Never copy the total into it.",
    "An amount printed as 0 is printed: copy the 0, do not return null.",
    "is not cash.",
    "A discount printed under\n  one item belongs to that item and is not this field.",
    "(such as TAX, VAT, GST, PPN, PB1, PAJAK)",
)


@pytest.mark.parametrize("mode", MODES)
def test_every_mode_carries_the_field_rules_outside_the_document(mode: InputMode) -> None:
    prompt = build_prompt(mode, "TOTAL 4.50")
    rules_end = prompt.index("JSON schema:")
    document = prompt.index("<document>\n")
    for rule in RULES:
        assert rule in prompt[:rules_end], (mode, rule)
        assert prompt.index(rule) < document, (mode, rule)


def test_the_template_formats_only_the_schema_and_inputs() -> None:
    # A stray brace in a rule would make `str.format` raise or eat text at run time.
    fields = {name for _, name, _, _ in string.Formatter().parse(PROMPT_TEMPLATE) if name}
    assert fields == {"schema", "inputs"}


def test_document_text_cannot_stand_in_for_the_rules() -> None:
    # Negative: the rules come from the template, never from the document; a document that
    # repeats one adds a copy inside its own block and leaves the template's copy in place.
    rule = RULES[0]
    prompt = build_prompt("text", rule)
    assert prompt.count(rule) == 2
    assert prompt.index(rule) < prompt.index("<document>\n") < prompt.rindex(rule)


def test_the_field_rules_changed_the_prompt_hash() -> None:
    assert prompt_hash("hybrid") == prompt_hash("hybrid")
    assert prompt_hash("hybrid") != HYBRID_HASH_BEFORE_FIELD_RULES
    assert len({prompt_hash(m) for m in MODES}) == len(MODES)
