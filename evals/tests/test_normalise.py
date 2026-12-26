from decimal import Decimal

import pytest

from intake_evals.normalise import (
    NORMALISATION_VERSION,
    NormalForm,
    amount_form,
    display,
    normalise_text,
    parse_amount,
    text_form,
)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("1.500", "1500"),
        ("15.000", "15000"),
        ("1.500.000", "1500000"),
        ("1,500", "1500"),
        ("1,500.00", "1500"),
        ("1.500,00", "1500"),
        ("Rp 15.000", "15000"),
        ("Rp. 15.000,-", "15000"),
        ("IDR 15,000", "15000"),
        ("15.000 Rp", "15000"),
        ("15.000 Rp.", "15000"),  # metric.md A2: `rp.` at either end
        ("15.000Rp.-", "15000"),
        ("15 000", "15000"),
        ("  42  ", "42"),
        ("12.50", "12.5"),
        ("1234.567", "1234.567"),
        ("15,5", "15.5"),
        ("-5.000", "-5000"),
        ("5.000-", "-5000"),
        ("(5.000)", "-5000"),
        ("Rp -5.000", "-5000"),
        ("+3", "3"),
        ("2x", "2"),
        ("x 2", "2"),
        ("@15.000", "15000"),
        ("\uff10\uff11\uff12", "12"),  # full-width digits, NFKC
        ("2\u00d7", "2"),
    ],
)
def test_amounts_parse(text: str, value: str) -> None:
    assert parse_amount(text) == Decimal(value)


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "   ",
        "abc",
        "1.50.0",  # malformed grouping
        "1.5000.000",
        "1,500.000.00",  # decimal separator twice
        ".500",
        "500.",
        "--5",  # two signs
        "(-5)",
        "1 5a",
        "Rp",
    ],
)
def test_non_amounts_do_not_parse(text: str | None) -> None:
    assert parse_amount(text) is None


def test_sign_is_significant() -> None:
    assert amount_form("-5.000") != amount_form("5.000")


def test_amount_form_falls_back_to_text() -> None:
    assert amount_form("  FREE ") == "free"
    assert amount_form("15.000") == Decimal(15000)
    assert amount_form("15.000") != amount_form("fifteen thousand")
    assert amount_form(None) is None


@pytest.mark.parametrize(
    ("text", "norm"),
    [
        ("Ice TEA", "ice tea"),
        ("  ice \t\n tea  ", "ice tea"),
        ("*Ice Tea.", "ice tea"),
        ("(Ice Tea)", "ice tea"),
        ("- ice tea -", "ice tea"),
        ("ice-tea", "ice-tea"),  # inner punctuation kept
        ("STRASSE", "strasse"),
        ("Straße", "strasse"),  # casefold, not lower
        ("...", None),
        ("", None),
        (None, None),
    ],
)
def test_text_normalisation(text: str | None, norm: str | None) -> None:
    assert normalise_text(text) == norm


def test_text_does_not_equate_different_words() -> None:
    assert normalise_text("ice tea") != normalise_text("ice teh")


def test_display_is_plain_decimal() -> None:
    assert display(Decimal("15000.00")) == "15000"
    assert display(Decimal("12.50")) == "12.5"
    assert display("ice tea") == "ice tea"
    assert display(None) is None


# The normaliser's output, pinned to its version (review of 2026-12-26, Low). The version-aware
# gate depends on a bump for every change in what the rules return; a change to this table
# without a new `NORMALISATION_VERSION` (and a new table under it) is the silent edit metric.md
# forbids. The inputs are metric.md's examples and the edge cases of A1-A6 and T1-T4.
_D = Decimal
PINNED: dict[str, list[tuple[str | None, NormalForm, NormalForm]]] = {
    "norm-v1": [
        # (input, amount_form, text_form)
        ("15 000", _D("15000"), "15 000"),
        ("Rp 15.000,-", _D("15000"), "rp 15.000"),
        ("15.000 Rp.", _D("15000"), "15.000 rp"),  # A2: `rp.` at the end too
        ("Rp. 15.000", _D("15000"), "rp. 15.000"),
        ("IDR 1.500", _D("1500"), "idr 1.500"),
        ("2x", _D("2"), "2x"),
        ("x2", _D("2"), "x2"),
        ("\u00d73", _D("3"), "\u00d73"),
        ("@15.000", _D("15000"), "15.000"),
        ("-5.000", _D("-5000"), "5.000"),
        ("5.000-", _D("-5000"), "5.000"),
        ("(5.000)", _D("-5000"), "5.000"),
        ("+5.000", _D("5000"), "+5.000"),
        ("--5", "5", "5"),
        ("1,500.00", _D("1500.00"), "1,500.00"),
        ("1.500,00", _D("1500.00"), "1.500,00"),
        ("1.500.000", _D("1500000"), "1.500.000"),
        ("15.000", _D("15000"), "15.000"),
        ("1,500", _D("1500"), "1,500"),
        ("12.50", _D("12.50"), "12.50"),
        ("1.500", _D("1500"), "1.500"),
        ("0.5", _D("0.5"), "0.5"),
        ("1.2.3,4,5", "1.2.3,4,5", "1.2.3,4,5"),
        ("abc", "abc", "abc"),
        ("Ice TEA", "ice tea", "ice tea"),
        ("  *Ice  Tea. ", "ice tea", "ice tea"),
        ("", None, None),
        (None, None, None),
    ],
}


def test_normaliser_output_is_pinned_to_its_version() -> None:
    """Negative: a rule change without a version bump fails here. A bump fails here too (no
    table for the new version) until the new version's table is added, as metric.md requires."""
    table = PINNED[NORMALISATION_VERSION]
    got = [(text, amount_form(text), text_form(text)) for text, _, _ in table]
    assert got == table
    # Decimal("15000") == Decimal("15000.0"): compare the exponent too, it is the stored display.
    assert [display(a) for _, a, _ in got] == [display(a) for _, a, _ in table]
