"""Scoring one repeat of a run against ground truth (ADR 0016; rules in docs/evals/metric.md).

Scalar fields: the receipt-level fields CORD v2 labels, from `CORD_V2_FIELDS`. Each
(document, field) pair gets one status after normalisation (`intake_evals.normalise`):

- `correct`: present in truth and prediction, normal forms equal;
- `wrong`: present in both, normal forms differ;
- `missed`: present in truth, absent from the prediction (or the call failed);
- `spurious`: absent from truth, present in the prediction;
- `absent`: absent from both. Not scored: it neither helps nor hurts.

Field accuracy = correct / (correct + wrong + missed + spurious), pooled over every field of
every document (micro-average, ADR 0014). Counting absent-absent pairs as correct would let
a model that returns nothing score well on the many receipts without, say, a service charge;
counting spurious values as errors penalises inventing a field the receipt does not show.

Line items are matched one-to-one as multisets on the key (normalised name, normalised
price): each predicted item matches at most one labelled item with an equal key. Because
matching is on key equality, the count of matches is the multiset intersection size, which
is the maximum one-to-one matching (no Hungarian assignment needed, and no order dependence).
Item precision = matched / predicted items; recall = matched / labelled items. "Exact" items
repeat the matching on all four item fields (name, quantity, unit price, price).

A document is fully correct when its call succeeded, every scored scalar field is correct,
and its line items match exactly (every predicted and every labelled item has an exact match).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from fractions import Fraction
from typing import Any, Final

from intake_evals.normalise import NormalForm, amount_form, text_form
from intake_schemas.receipt import CORD_V2_FIELDS, LineItem, Receipt

METRIC_VERSION: Final = "metric-v1"

_ITEM_PREFIX: Final = "line_items[]."
SCALAR_FIELDS: Final[tuple[str, ...]] = tuple(
    p for p in CORD_V2_FIELDS.values() if not p.startswith(_ITEM_PREFIX)
)
ITEM_FIELDS: Final[tuple[str, ...]] = tuple(
    p.removeprefix(_ITEM_PREFIX) for p in CORD_V2_FIELDS.values() if p.startswith(_ITEM_PREFIX)
)
if not set(SCALAR_FIELDS) <= set(Receipt.model_fields) or set(ITEM_FIELDS) != set(
    LineItem.model_fields
):
    raise RuntimeError("CORD_V2_FIELDS no longer matches the receipt schema")


class FieldStatus(StrEnum):
    CORRECT = "correct"
    WRONG = "wrong"
    MISSED = "missed"
    SPURIOUS = "spurious"
    ABSENT = "absent"


SCORED: Final = frozenset(
    {FieldStatus.CORRECT, FieldStatus.WRONG, FieldStatus.MISSED, FieldStatus.SPURIOUS}
)


def field_status(truth: NormalForm, predicted: NormalForm) -> FieldStatus:
    if truth is None:
        return FieldStatus.ABSENT if predicted is None else FieldStatus.SPURIOUS
    if predicted is None:
        return FieldStatus.MISSED
    return FieldStatus.CORRECT if truth == predicted else FieldStatus.WRONG


def _item_key(item: LineItem) -> tuple[NormalForm, NormalForm]:
    return text_form(item.name), amount_form(item.price)


def item_exact(item: LineItem) -> tuple[NormalForm, ...]:
    """A line item's key for exact matching: every field's normal form."""
    return (
        text_form(item.name),
        amount_form(item.quantity),
        amount_form(item.unit_price),
        amount_form(item.price),
    )


def _matches(truth: Iterable[Any], predicted: Iterable[Any]) -> int:
    """Size of the maximum one-to-one matching on key equality: the multiset intersection."""
    return sum((Counter(truth) & Counter(predicted)).values())


@dataclass(frozen=True)
class DocScore:
    sample_id: str
    fields: Mapping[str, FieldStatus]
    items_truth: int
    items_predicted: int
    items_matched: int
    items_exact: int
    failed: bool

    @property
    def scored(self) -> int:
        return sum(1 for s in self.fields.values() if s in SCORED)

    @property
    def correct(self) -> int:
        return sum(1 for s in self.fields.values() if s is FieldStatus.CORRECT)

    @property
    def fully_correct(self) -> bool:
        return (
            not self.failed
            and self.correct == self.scored
            and self.items_exact == self.items_truth == self.items_predicted
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "fields": {k: str(v) for k, v in self.fields.items()},
            "items": {
                "truth": self.items_truth,
                "predicted": self.items_predicted,
                "matched": self.items_matched,
                "exact": self.items_exact,
            },
            "failed": self.failed,
            "fully_correct": self.fully_correct,
        }


def score_document(sample_id: str, truth: Receipt, predicted: Receipt | None) -> DocScore:
    """Score one prediction; `predicted` None means the call failed."""
    fields = {
        name: field_status(
            amount_form(getattr(truth, name)),
            None if predicted is None else amount_form(getattr(predicted, name)),
        )
        for name in SCALAR_FIELDS
    }
    pred_items = [] if predicted is None else predicted.line_items
    return DocScore(
        sample_id=sample_id,
        fields=fields,
        items_truth=len(truth.line_items),
        items_predicted=len(pred_items),
        items_matched=_matches(map(_item_key, truth.line_items), map(_item_key, pred_items)),
        items_exact=_matches(map(item_exact, truth.line_items), map(item_exact, pred_items)),
        failed=predicted is None,
    )


def _ratio(num: int, den: int) -> Fraction | None:
    return Fraction(num, den) if den else None


@dataclass(frozen=True)
class RepeatScore:
    """Pooled counts for one repeat over all its documents."""

    docs: tuple[DocScore, ...]
    per_field: Mapping[str, Mapping[str, int]] = field(init=False)

    def __post_init__(self) -> None:
        per_field = {
            name: {str(s): sum(1 for d in self.docs if d.fields[name] is s) for s in FieldStatus}
            for name in SCALAR_FIELDS
        }
        object.__setattr__(self, "per_field", per_field)

    @property
    def field_correct(self) -> int:
        return sum(d.correct for d in self.docs)

    @property
    def field_scored(self) -> int:
        return sum(d.scored for d in self.docs)

    @property
    def accuracy(self) -> Fraction | None:
        """Micro-averaged scalar field accuracy; None if nothing was scored."""
        return _ratio(self.field_correct, self.field_scored)

    @property
    def fully_correct_rate(self) -> Fraction | None:
        return _ratio(sum(d.fully_correct for d in self.docs), len(self.docs))

    def _items(self, attr: str) -> int:
        return sum(int(getattr(d, attr)) for d in self.docs)

    @property
    def item_precision(self) -> Fraction | None:
        """None when no item was predicted (precision is undefined, not 0 or 1)."""
        return _ratio(self._items("items_matched"), self._items("items_predicted"))

    @property
    def item_recall(self) -> Fraction | None:
        return _ratio(self._items("items_matched"), self._items("items_truth"))

    def to_json(self) -> dict[str, Any]:
        return {
            "field_accuracy": _fraction_json(self.accuracy),
            "fully_correct": _fraction_json(self.fully_correct_rate),
            "item_precision": _fraction_json(self.item_precision),
            "item_recall": _fraction_json(self.item_recall),
            "item_exact_precision": _fraction_json(
                _ratio(self._items("items_exact"), self._items("items_predicted"))
            ),
            "item_exact_recall": _fraction_json(
                _ratio(self._items("items_exact"), self._items("items_truth"))
            ),
            "failed_calls": sum(d.failed for d in self.docs),
            "per_field": {k: dict(v) for k, v in self.per_field.items()},
        }


def score_repeat(pairs: Sequence[tuple[str, Receipt, Receipt | None]]) -> RepeatScore:
    """Score (sample id, truth, prediction) triples of one repeat."""
    return RepeatScore(docs=tuple(score_document(*p) for p in pairs))


def _fraction_json(value: Fraction | None) -> dict[str, Any] | None:
    """Exact numerator and denominator plus a float for reading; None when undefined."""
    if value is None:
        return None
    return {"num": value.numerator, "den": value.denominator, "value": float(value)}


def fraction_from_json(data: Mapping[str, Any] | None) -> Fraction | None:
    if data is None:
        return None
    return Fraction(int(data["num"]), int(data["den"]))


def mean_and_spread(values: Sequence[Fraction | None]) -> dict[str, Any] | None:
    """Mean and spread (best minus worst repeat) of a per-repeat rate.

    None if any repeat's rate is undefined: averaging only the defined repeats would hide that
    a repeat produced nothing to measure.
    """
    if not values or any(v is None for v in values):
        return None
    defined = [v for v in values if v is not None]
    mean = sum(defined, Fraction(0)) / len(defined)
    spread = max(defined) - min(defined)
    return {
        "mean": _fraction_json(mean),
        "spread": _fraction_json(spread),
        "best": float(max(defined)),
        "worst": float(min(defined)),
    }
