"""Normalisation applied before exact-match scoring (ADR 0016; rules also in docs/evals/metric.md).

Both the ground truth and the prediction are values *as printed* (the receipt schema never
reformats), so the same rules apply to both sides. A value's normal form is one of:

- `None`: absent. A null, an empty string, or a string that is empty after text
  normalisation.
- a `Decimal`: the value parses as an amount (rules A1-A7 below). Amount fields try this first.
- a `str`: the text normal form (rules T1-T4). Used for item names always, and for amount
  fields whose value does not parse as an amount.

Two values match when their normal forms are equal. A `Decimal` never equals a `str`, so
"15.000" and "fifteen thousand" do not match.

Amount rules (applied in this order):

- A1. Unicode NFKC, then casefold; every whitespace character is removed ("15 000" -> "15000").
- A2. Affixes are stripped repeatedly from both ends until none is left:
  a currency marker (`rp.`, `rp`, `idr`) at either end; a unit-price marker `@` at the start;
  a multiplication marker (`x` or U+00D7) at either end (CORD quantities such as "2x"); the
  no-cents suffix `,-` or `.-` at the end ("Rp 15.000,-").
- A3. Sign: one `-` at the start or at the end, or the whole value in parentheses, makes the
  amount negative; one `+` at the start is dropped. A second sign means "not an amount".
  The sign is significant: "-5.000" does not match "5.000".
- A4. What is left must be digits with `.` or `,` between them (no separator first or last);
  anything else means "not an amount".
- A5. Both `.` and `,` present: the rightmost separator is the decimal separator and must
  occur once; the other is the grouping separator ("1,500.00" = 1500.00, "1.500,00" = 1500.00).
- A6. One kind of separator: if it occurs more than once it is grouping ("1.500.000" =
  1500000). If it occurs once with exactly three digits after it and one to three digits
  before it, it is grouping (Indonesian style: "15.000" = 15000, "1,500" = 1500); otherwise it
  is the decimal separator ("12.50" = 12.5, "1234.567" = 1234.567). CORD is in rupiah, which
  is printed without cents, so "1.500" reads as fifteen hundred, never one and a half.
- A7. Grouping must be well formed: the first group has one to three digits and every later
  group exactly three; otherwise "not an amount" ("1.50.0").

Amounts compare by numeric value, so "15.000" = "15000" = "15,000.00".

Text rules:

- T1. Unicode NFKC, then casefold ("Ice TEA" = "ice tea").
- T2. Every run of whitespace becomes one space; leading and trailing whitespace is removed.
- T3. Punctuation (Unicode category P*) is stripped from both ends, repeatedly, together with
  any whitespace this exposes ("*Ice Tea." = "ice tea"). Punctuation inside is kept.
- T4. An empty result is absent (`None`).
"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal
from typing import Final

NORMALISATION_VERSION: Final = "norm-v1"

_PREFIXES: Final = ("rp.", "rp", "idr", "@", "x", "\u00d7")  # U+00D7 multiplication sign
# "rp." before "rp", as in _PREFIXES: A2 strips `rp.` at either end ("15.000 Rp.").
_SUFFIXES: Final = (",-", ".-", "rp.", "rp", "idr", "x", "\u00d7")
_DIGITS_AND_SEPARATORS: Final = re.compile(r"[0-9](?:[0-9.,]*[0-9])?")
_DIGITS: Final = re.compile(r"[0-9]+")

NormalForm = Decimal | str | None


def _strip_affixes(s: str) -> tuple[str, bool] | None:
    """Rules A2 and A3: drop currency, markers and the sign. None if the sign is ambiguous."""
    negative = False
    signs = 0
    changed = True
    while changed and s:
        changed = False
        if s.startswith("(") and s.endswith(")"):
            s, negative, signs, changed = s[1:-1], True, signs + 1, True
            continue
        for prefix in _PREFIXES:
            if s.startswith(prefix):
                s, changed = s[len(prefix) :], True
                break
        for suffix in _SUFFIXES:
            if s.endswith(suffix):
                s, changed = s[: -len(suffix)], True
                break
        if changed:
            continue
        if s.startswith("-"):
            s, negative, signs, changed = s[1:], True, signs + 1, True
        elif s.endswith("-"):
            s, negative, signs, changed = s[:-1], True, signs + 1, True
        elif s.startswith("+"):
            s, signs, changed = s[1:], signs + 1, True
    if signs > 1:
        return None
    return s, negative


def _grouped(int_part: str, sep: str) -> str | None:
    """Rule A7: '1.500.000' -> '1500000'; None if the groups are malformed."""
    groups = int_part.split(sep)
    first, rest = groups[0], groups[1:]
    if not 1 <= len(first) <= 3 or any(len(g) != 3 for g in rest):
        return None
    return "".join(groups)


def parse_amount(text: str | None) -> Decimal | None:
    """An amount as printed -> its value, or None if it is absent or does not parse (A1-A7)."""
    if text is None:
        return None
    s = "".join(unicodedata.normalize("NFKC", text).casefold().split())
    stripped = _strip_affixes(s)
    if stripped is None:
        return None
    s, negative = stripped
    if not _DIGITS_AND_SEPARATORS.fullmatch(s):
        return None
    dots, commas = s.count("."), s.count(",")
    digits: str | None
    if dots and commas:
        dec = s[max(s.rfind("."), s.rfind(","))]
        group = "," if dec == "." else "."
        if s.count(dec) != 1:
            return None
        int_part, frac = s.split(dec)
        grouped = _grouped(int_part, group)
        digits = None if grouped is None else f"{grouped}.{frac}"
    elif dots or commas:
        sep = "." if dots else ","
        parts = s.split(sep)
        if len(parts) > 2 or (len(parts[1]) == 3 and 1 <= len(parts[0]) <= 3):
            digits = _grouped(s, sep)
        else:
            digits = f"{parts[0]}.{parts[1]}"
    else:
        digits = s
    if digits is None or not all(_DIGITS.fullmatch(p) for p in digits.split(".")):
        return None
    value = Decimal(digits)
    return -value if negative else value


def normalise_text(text: str | None) -> str | None:
    """Rules T1-T4: casefold, collapse whitespace, strip punctuation at both ends."""
    if text is None:
        return None
    s = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
    start, end = 0, len(s)
    while start < end and (unicodedata.category(s[start]).startswith("P") or s[start] == " "):
        start += 1
    while end > start and (unicodedata.category(s[end - 1]).startswith("P") or s[end - 1] == " "):
        end -= 1
    return s[start:end] or None


def amount_form(text: str | None) -> NormalForm:
    """Normal form of an amount field: the value if it parses, else the text normal form."""
    value = parse_amount(text)
    return value if value is not None else normalise_text(text)


def text_form(text: str | None) -> NormalForm:
    """Normal form of a text field (item names)."""
    return normalise_text(text)


def display(form: NormalForm) -> str | None:
    """A normal form as a stable string for run records: '15000', not '1.5E+4'."""
    if isinstance(form, Decimal):
        return format(form.normalize(), "f")
    return form
