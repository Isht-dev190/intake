"""The counts in docs/evals/prompt-candidates.md, recomputed from the four recorded dev runs they
name. The class of each error is a judgement made by eye on the receipt; that every error has
exactly one class, and the totals, are checked here. No model call."""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from intake_evals.harness import RUNS_DIR, load_record, rescore
from intake_evals.metrics import SCALAR_FIELDS
from intake_evals.normalise import amount_form

RUNS = {
    "9H": "eval-20261231-135027-894-b5b3",
    "27H": "eval-20261231-141407-634-ae58",
    "9I": "eval-20261231-135908-958-0ef3",
    "27I": "eval-20261231-145405-144-5108",
}
RECORDS = {k: load_record(RUNS_DIR / f"{v}.json") for k, v in RUNS.items()}

# Class -> run -> the wrong, missed and spurious scalar fields.
FIELD_CLASSES: dict[str, dict[str, set[str]]] = {
    "tax and service charge swapped": {
        "9H": {"0057 tax", "0057 service_charge"},
        "9I": {"0035 tax", "0035 service_charge", "0057 tax", "0057 service_charge"},
    },
    "the total repeated as subtotal": {
        "9H": {"0016 subtotal"},
        "9I": {"0016 subtotal", "0033 subtotal"},
    },
    "a payment line read as a discount": {
        "27H": {"0033 discount"},
        "9I": {"0033 discount", "0055 discount"},
        "27I": {"0033 discount", "0055 discount"},
    },
    "an item's discount read as the bill's": {"9H": {"0008 discount"}, "9I": {"0008 discount"}},
    "a subtotal under another label missed": {
        "27H": {"0065 subtotal", "0082 subtotal"},
        "27I": {"0065 subtotal", "0082 subtotal"},
    },
    "a line the OCR text lacks missed": {"9H": {"0033 cash", "0033 change"}},
    "format: a printed leading dot copied": {
        "27H": {"0066 total", "0066 cash"},
        "27I": {"0066 total", "0066 cash"},
    },
    "label noise": {k: {"0029 discount"} for k in RUNS},
}

# Labelled items with no match on (name, price): run -> document -> count.
ITEMS_UNMATCHED = {
    "9H": {"0002": 1, "0016": 1, "0029": 1, "0030": 1, "0082": 2, "0084": 2, "0086": 1},
    "27H": {"0002": 1, "0030": 2, "0066": 1, "0084": 2, "0086": 1},
    "9I": {"0016": 1, "0029": 1, "0030": 2, "0084": 2, "0086": 1},
    "27I": {"0002": 1, "0030": 2, "0066": 1, "0084": 2, "0086": 1},
}
# Items matched on (name, price) but not exactly: every one differs in unit_price only.
UNIT_PRICE_ONLY = {
    "9H": {"0081": 5},
    "27H": {"0016": 1},
    "9I": {"0081": 5, "0099": 1},
    "27I": {"0016": 1, "0029": 1},
}
# Predicted add-ons matching no labelled one, and labelled ones with no match.
ADD_ONS_EXTRA = {
    "9H": {"0002": 1, "0082": 2, "0084": 1, "0099": 1},
    "27H": {"0002": 1, "0008": 2, "0084": 1, "0099": 1},
    "9I": {"0084": 1, "0099": 3},
    "27I": {"0002": 1, "0008": 2, "0084": 1, "0099": 1},
}
ADD_ONS_UNMATCHED = {
    "9H": {"0084": 1, "0086": 1, "0099": 1},
    "27H": {"0022": 2, "0084": 1, "0086": 1, "0099": 1},
    "9I": {"0084": 1, "0086": 1, "0099": 3},
    "27I": {"0084": 1, "0086": 1, "0099": 1},
}


def _docs(run: str) -> dict[str, Any]:
    results, same = rescore(RECORDS[run])
    assert same
    return {d["sample_id"][-4:]: d for d in results["per_repeat"][0]["docs"]}


def test_the_three_repeats_of_each_run_gave_the_same_answers() -> None:
    for record in RECORDS.values():
        first, *rest = [[p["receipt"] for p in r["predictions"]] for r in record["repeats"]]
        assert len(rest) == 2 and all(r == first for r in rest)


def test_every_field_error_has_one_class() -> None:
    for run in RUNS:
        found = {
            f"{doc} {name}"
            for doc, d in _docs(run).items()
            for name, status in d["fields"].items()
            if status in ("wrong", "missed", "spurious")
        }
        classed = Counter(x for runs in FIELD_CLASSES.values() for x in runs.get(run, set()))
        assert set(classed) == found and set(classed.values()) == {1}, run
    totals = {c: sum(map(len, runs.values())) for c, runs in FIELD_CLASSES.items()}
    assert list(totals.values()) == [6, 3, 5, 2, 4, 2, 4, 4]


def test_item_and_add_on_errors_by_document() -> None:
    for run in RUNS:
        docs = _docs(run)

        def count(kind: str, a: str, b: str, docs: dict[str, Any] = docs) -> dict[str, int]:
            return {k: n for k, d in docs.items() if (n := d[kind][a] - d[kind][b])}

        assert count("items", "truth", "matched") == ITEMS_UNMATCHED[run]
        assert count("items", "matched", "exact") == UNIT_PRICE_ONLY[run]
        assert count("add_ons", "predicted", "matched") == ADD_ONS_EXTRA[run]
        assert count("add_ons", "truth", "matched") == ADD_ONS_UNMATCHED[run]


def _scalars(receipt: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(amount_form(receipt[f]) for f in SCALAR_FIELDS)


def _agreement(a: str, b: str) -> tuple[int, int, int, int]:
    """Documents where both runs give the same seven scalars (all, and of them wrong in `a`),
    then the documents where they differ (all, wrong in `a`)."""
    truth = {s["id"]: _scalars(s["truth"]) for s in RECORDS[a]["samples"]}
    first, second = (
        {p["sample_id"]: _scalars(p["receipt"]) for p in RECORDS[r]["repeats"][0]["predictions"]}
        for r in (a, b)
    )
    same = [i for i in truth if first[i] == second[i]]
    other = [i for i in truth if first[i] != second[i]]
    return (
        len(same),
        sum(first[i] != truth[i] for i in same),
        len(other),
        sum(first[i] != truth[i] for i in other),
    )


def test_agreement_between_runs_as_a_review_signal() -> None:
    assert _agreement("9H", "9I") == (27, 4, 3, 1)
    assert _agreement("9H", "27H") == (23, 1, 7, 4)
    assert _agreement("9H", "27I") == (21, 0, 9, 5)


def test_context_use_and_the_image_token_cap() -> None:
    used = [
        p["input_tokens"] + p["output_tokens"]
        for r in RECORDS.values()
        for p in r["repeats"][0]["predictions"]
    ]
    assert max(used) == 5282  # of num_ctx 8192
    image = [p["input_tokens"] for p in RECORDS["9I"]["repeats"][0]["predictions"]]
    assert max(image) == 4019
    assert image.count(max(image)) == 5  # the five photos of 1836 x 3264 and larger


def test_no_labelled_discount_is_a_real_amount() -> None:
    """Why a wording about discounts can't be shown harmless on this sample."""
    found = [s["truth"]["discount"] for s in RECORDS["9H"]["samples"] if s["truth"]["discount"]]
    assert found == ["Discount(0%)"]


def test_what_the_arithmetic_rules_catch() -> None:
    """Section 3: documents failing a sum or change rule, and those of them with a wrong field."""
    reports = {
        "9H": ("20261231-190323-639-eb7b", {"0002", "0008", "0013", "0055"}, {"0008"}),
        "27H": ("20261231-190329-473-92cc", {"0002", "0008", "0013", "0033", "0055"}, {"0033"}),
    }
    rules = {"items_sum_to_subtotal", "sums_to_total", "change_from_cash", "line_amount"}
    for run, (report, failing, wrong) in reports.items():
        path = RUNS_DIR / f"grounding-report-{report}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["source"]["run_id"] == RUNS[run]
        [docs] = [
            v
            for v in data["repeats"][0].values()
            if isinstance(v, list) and v and "sample_id" in v[0]
        ]
        found = {d["sample_id"][-4:] for d in docs if rules & set(d["exact"]["failed_rules"])}
        assert found == failing
        bad = {
            k for k, d in _docs(run).items() if set(d["fields"].values()) - {"correct", "absent"}
        }
        assert found & bad == wrong
        assert sum(d["exact"]["needs_review"] for d in docs) == 29
        assert sum(d["exact"]["review_fully_correct"] for d in docs) == 18
