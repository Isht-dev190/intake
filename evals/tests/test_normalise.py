from decimal import Decimal

import pytest

from intake_evals.normalise import amount_form, display, normalise_text, parse_amount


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
