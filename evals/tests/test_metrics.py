from fractions import Fraction

from intake_evals.metrics import (
    ITEM_FIELDS,
    METRIC_VERSION,
    SCALAR_FIELDS,
    FieldStatus,
    mean_and_spread,
    score_document,
    score_repeat,
)
from intake_schemas.receipt import AddOn, LineItem, Receipt


def item(name: str, price: str, qty: str | None = "1", unit: str | None = None) -> LineItem:
    return LineItem(name=name, quantity=qty, unit_price=unit, price=price)


TRUTH = Receipt(
    line_items=[item("Ice Tea", "15.000"), item("Nasi Goreng", "25.000", qty="2")],
    subtotal="40.000",
    tax="4.000",
    total="44.000",
)


def test_field_list_comes_from_cord_mapping() -> None:
    assert SCALAR_FIELDS == (
        "subtotal",
        "tax",
        "service_charge",
        "discount",
        "total",
        "cash",
        "change",
    )
    assert set(ITEM_FIELDS) == {"name", "quantity", "unit_price", "price"}


def test_perfect_prediction_after_normalisation() -> None:
    pred = Receipt(
        line_items=[item("ice tea", "15000"), item("NASI GORENG", "Rp 25.000", qty="2x")],
        subtotal="40,000",
        tax="4.000",
        total="Rp 44.000,-",
    )
    doc = score_document("d1", TRUTH, pred)
    assert doc.scored == 3 and doc.correct == 3
    assert doc.fields["service_charge"] is FieldStatus.ABSENT
    assert (doc.items_matched, doc.items_exact) == (2, 2)
    assert doc.fully_correct


def test_wrong_missed_and_spurious_all_count_against_accuracy() -> None:
    pred = Receipt(
        line_items=list(TRUTH.line_items),
        subtotal="40.000",  # correct
        tax="4.500",  # wrong
        total=None,  # missed
        cash="50.000",  # spurious: truth has no cash
    )
    doc = score_document("d1", TRUTH, pred)
    assert doc.fields["subtotal"] is FieldStatus.CORRECT
    assert doc.fields["tax"] is FieldStatus.WRONG
    assert doc.fields["total"] is FieldStatus.MISSED
    assert doc.fields["cash"] is FieldStatus.SPURIOUS
    assert doc.fields["change"] is FieldStatus.ABSENT
    assert (doc.correct, doc.scored) == (1, 4)
    assert not doc.fully_correct


def test_empty_prediction_scores_zero_not_inflated_by_absent_fields() -> None:
    doc = score_document("d1", TRUTH, Receipt())
    assert (doc.correct, doc.scored) == (0, 3)
    assert doc.items_matched == 0


def test_failed_call_is_never_fully_correct() -> None:
    empty_truth = Receipt()
    doc = score_document("d1", empty_truth, None)
    assert doc.scored == 0 and doc.failed
    assert not doc.fully_correct
    assert score_document("d1", empty_truth, Receipt()).fully_correct


def test_line_items_match_one_to_one_on_name_and_price() -> None:
    truth = Receipt(line_items=[item("Tea", "5.000"), item("Tea", "5.000"), item("Rice", "8.000")])
    pred = Receipt(
        line_items=[
            item("tea", "5000"),
            item("tea", "5000"),
            item("tea", "5000"),  # third copy: no labelled item left to match
            item("Rice", "9.000"),  # wrong price: no match
        ]
    )
    doc = score_document("d1", truth, pred)
    assert (doc.items_truth, doc.items_predicted, doc.items_matched) == (3, 4, 2)
    rep = score_repeat([("d1", truth, pred)])
    assert rep.item_precision == Fraction(2, 4)
    assert rep.item_recall == Fraction(2, 3)


def test_item_order_does_not_matter_but_quantity_counts_for_exact() -> None:
    truth = Receipt(line_items=[item("A", "1.000"), item("B", "2.000", qty="2")])
    pred = Receipt(line_items=[item("B", "2.000", qty="3"), item("A", "1.000")])
    doc = score_document("d1", truth, pred)
    assert doc.items_matched == 2
    assert doc.items_exact == 1
    assert not doc.fully_correct


def test_repeat_is_micro_averaged_over_pooled_fields() -> None:
    small = Receipt(total="10.000")
    pairs = [
        ("big", TRUTH, Receipt(subtotal="40.000", tax="4.000", total="44.000")),  # 3/3
        ("small", small, Receipt(total="11.000")),  # 0/1
    ]
    rep = score_repeat(pairs)
    # Micro: 3 of 4 pooled fields; a macro average of documents would give 1/2.
    assert rep.accuracy == Fraction(3, 4)
    assert rep.per_field["total"]["correct"] == 1
    assert rep.per_field["total"]["wrong"] == 1
    assert rep.fully_correct_rate == Fraction(0, 2)  # big misses its items


def test_precision_undefined_without_predicted_items() -> None:
    rep = score_repeat([("d1", TRUTH, Receipt())])
    assert rep.item_precision is None
    assert rep.item_recall == 0


def test_mean_and_spread() -> None:
    s = mean_and_spread([Fraction(1, 2), Fraction(3, 4), Fraction(1, 4)])
    assert s is not None
    assert s["mean"] == {"num": 1, "den": 2, "value": 0.5}
    assert s["spread"]["value"] == 0.5
    assert mean_and_spread([Fraction(1), None]) is None
    assert mean_and_spread([]) is None


# --- metric-v2: add-ons (receipt-v3) --------------------------------------------------------

COFFEE_TRUTH = Receipt(
    line_items=[
        LineItem(
            name="Dum Dum Thai Coffee",
            quantity="1",
            price="19.000",
            add_ons=[AddOn(name="Ice", quantity="1", price="1.000")],
        ),
        item("Roti", "5.000"),
    ],
    subtotal="24.000",
    total="24.000",
)


def test_metric_version_is_v2() -> None:
    assert METRIC_VERSION == "metric-v2"


def test_add_ons_do_not_change_parent_item_matching() -> None:
    """Items are matched and exact-matched on their four fields only, as under metric-v1: a
    prediction that leaves the add-on out matches every item and is fully correct by the
    metric-v1 rule, but not with add-ons."""
    pred = Receipt(
        line_items=[item("Dum Dum Thai Coffee", "19.000"), item("Roti", "5.000")],
        subtotal="24.000",
        total="24.000",
    )
    doc = score_document("d", COFFEE_TRUTH, pred)
    assert (doc.items_matched, doc.items_exact) == (2, 2)
    assert doc.fully_correct is True
    assert (doc.add_ons_truth, doc.add_ons_predicted, doc.add_ons_matched) == (1, 0, 0)
    assert doc.fully_correct_with_add_ons is False


def test_add_on_under_its_item_matches_and_is_fully_correct() -> None:
    doc = score_document("d", COFFEE_TRUTH, COFFEE_TRUTH)
    assert (doc.add_ons_matched, doc.add_ons_exact) == (1, 1)
    assert doc.fully_correct_with_add_ons is True
    score = score_repeat([("d", COFFEE_TRUTH, COFFEE_TRUTH)])
    assert score.add_on_precision == score.add_on_recall == Fraction(1)


def test_add_on_listed_as_an_item_costs_item_precision_and_add_on_recall() -> None:
    """Negative: the error the receipt-v3 mapping makes visible."""
    pred = Receipt(
        line_items=[
            item("Dum Dum Thai Coffee", "19.000"),
            item("Ice", "1.000"),
            item("Roti", "5.000"),
        ],
        subtotal="24.000",
        total="24.000",
    )
    score = score_repeat([("d", COFFEE_TRUTH, pred)])
    assert score.item_precision == Fraction(2, 3)
    assert score.item_recall == Fraction(1)
    assert score.add_on_recall == Fraction(0)
    assert score.add_on_precision is None  # no add-on predicted: undefined, not 0 or 1


def test_add_ons_match_whatever_item_they_sit_under_and_quantity_counts_for_exact() -> None:
    pred = Receipt(
        line_items=[
            item("Dum Dum Thai Coffe", "19.000"),  # parent name wrong
            LineItem(
                name="Roti",
                quantity="1",
                price="5.000",
                add_ons=[AddOn(name="ICE", quantity="2", price="1,000")],
            ),
        ],
        subtotal="24.000",
        total="24.000",
    )
    doc = score_document("d", COFFEE_TRUTH, pred)
    assert (doc.add_ons_matched, doc.add_ons_exact) == (1, 0)
    assert doc.items_matched == 1


def test_add_on_rates_are_in_the_repeat_json() -> None:
    data = score_repeat([("d", COFFEE_TRUTH, COFFEE_TRUTH)]).to_json()
    for key in ("add_on_precision", "add_on_recall", "fully_correct_with_add_ons"):
        assert data[key]["value"] == 1.0
    assert (data["add_ons_truth"], data["add_ons_predicted"]) == (1, 1)
