"""Prompt candidates: small, stated edits of the extraction prompt that an eval run can measure
without changing the default prompt or its hash (docs/evals/prompt-candidates.md).

A candidate is one edit of `intake_api.extract.PROMPT_TEMPLATE`: an anchor that must occur in it
exactly once, and what replaces it. Nothing in the extract worker reads this module: only an eval
run whose config names a candidate (`RunConfig.prompt_candidate`) sends one, and its record, its
call cache entries and its configuration name are its own. To adopt a candidate, make the same
edit in `PROMPT_TEMPLATE`: the default prompt's hash is then the hash the candidate was measured
under. The other candidates' hashes change with it, so their configs stop running until they are
written again for the new default.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from intake_api.extract import PROMPT_TEMPLATE


@dataclass(frozen=True)
class PromptCandidate:
    name: str
    change: str  # the change in one sentence, for the record's notes
    anchor: str  # text that occurs in the default template exactly once
    replacement: str

    def template(self, base: str = PROMPT_TEMPLATE) -> str:
        found = base.count(self.anchor)
        if found != 1:
            raise ValueError(
                f"prompt candidate {self.name}: its anchor occurs {found} times in the prompt"
                " template, not once: the default prompt changed, so write the candidate again"
            )
        return base.replace(self.anchor, self.replacement)


def _after(anchor: str, added: str) -> tuple[str, str]:
    return anchor, f"{anchor}\n{added}"


_CANDIDATES: Final = (
    PromptCandidate(
        "own-line",
        "each amount in the totals is taken from the line its own label is printed on, and one"
        " printed line fills one field only",
        *_after(
            "Where each field comes from:",
            "- Take each amount in the totals from the line its own label is printed on, whatever\n"
            "  order the lines are printed in, and use one printed line for one field only.",
        ),
    ),
    PromptCandidate(
        "two-amounts",
        "an item printed with two amounts has a unit price and a price; one printed with a single"
        " amount has a price only",
        *_after(
            "price is the price, not the quantity. If no count is printed, quantity is null.",
            "  If two amounts are printed for an item, the first is unit_price and the last is\n"
            "  price; if only one is printed, it is price and unit_price is null.",
        ),
    ),
    PromptCandidate(
        "level-line",
        "a line level with the items that has its own count and price is an item, also at price 0,"
        " and only an indented or unpriced line is an add-on",
        *_after(
            "item above it, with its name, quantity and price as printed"
            " (null where none is printed).",
            "  A line printed level with the items, with its own count and its own price (0\n"
            "  included), is an item; a line indented under an item, or with no price, is its\n"
            "  add-on.",
        ),
    ),
)

CANDIDATES: Final[Mapping[str, PromptCandidate]] = {c.name: c for c in _CANDIDATES}


def candidate(name: object) -> PromptCandidate:
    """The candidate of that name, or ValueError."""
    found = CANDIDATES.get(name) if isinstance(name, str) else None
    if found is None:
        raise ValueError(f"prompt_candidate {name!r} is not one of {', '.join(CANDIDATES)}")
    return found
