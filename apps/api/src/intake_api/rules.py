"""Deterministic validation rules for an extracted receipt (1.6; D36).

A field is trusted only if its value appears in the parsed text and no rule that involves it
fails. A receipt is accepted only if it has a total and every value it states is trusted;
anything else goes to Needs review. The model's own view is never consulted here.

Everything is a pure function of the receipt and the parsed text, so the eval harness can
re-score recorded outputs offline (the CI eval gate, PROJECT.md decision log).

Printed amounts are compared in minor units, inferred per value:
- a final separator followed by exactly one or two digits is a decimal point ("4.50", "4,5");
- any other separator groups thousands ("12.000" and "12,000" are both 12000, as Indonesian
  receipts in CORD print them);
- currency marks, letters and spaces are ignored; a leading "-" or surrounding parentheses make
  the amount negative.
A stated amount that doesn't read as one fails `amount_readable`, so the receipt goes to
review; the arithmetic it would feed is then not applicable. Three-decimal currencies would be
misread; receipts in our datasets don't use them.

Open question for the maintainer (review 1.6): a field that no arithmetic rule could check (an
item name, or a tax the "included in prices" reading leaves unchecked) is trusted on grounding
alone.
"""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Final, Literal

from intake_schemas.receipt import Receipt

Status = Literal["pass", "fail", "not_applicable"]
FieldState = Literal["trusted", "untrusted", "absent"]
Decision = Literal["accepted", "needs_review"]

# v3 (2026-12-26): a text-mode extraction is grounded only in the whole lines within the
# extraction's text bound (`validate.grounding_text`), so a long document can get another
# verdict than under v2. Any change to what a verdict can be is a new version.
RULES_VERSION: Final = "receipt-rules-v3"
MAX_AMOUNT_CHARS: Final = 32  # longer is not a receipt amount, and keeps int() bounded
AMOUNT_FIELDS: Final = ("subtotal", "tax", "service_charge", "discount", "total", "cash", "change")

_AMOUNT = re.compile(
    r"^\(?-?\d{1,3}(?:[.,\s]?\d{3})*(?:[.,]\d{1,2})?\)?$|^\(?-?\d+(?:[.,]\d{1,2})?\)?$"
)
_QUANTITY = re.compile(r"(\d+(?:[.,]\d+)?)")


@dataclass(frozen=True)
class RuleResult:
    rule: str
    status: Status
    fields: tuple[str, ...]
    detail: str = ""


@dataclass(frozen=True)
class Verdict:
    decision: Decision
    fields: dict[str, FieldState]
    rules: list[RuleResult] = field(default_factory=list)
    version: str = RULES_VERSION

    def as_json(self) -> dict[str, object]:
        return {
            "version": self.version,
            "decision": self.decision,
            "fields": self.fields,
            "rules": [
                {"rule": r.rule, "status": r.status, "fields": list(r.fields), "detail": r.detail}
                for r in self.rules
            ],
        }


def amount_minor(printed: str | None) -> int | None:
    """A printed amount in minor units (hundredths), or None if it doesn't read as one."""
    if printed is None:
        return None
    text = unicodedata.normalize("NFKC", printed).strip()
    if len(text) > MAX_AMOUNT_CHARS or "%" in text:
        return None
    # Drop currency marks and letters (Rp, $, RM, IDR...); keep digits, separators, sign,
    # parentheses, and single spaces (a thousands separator in some receipts).
    core = re.sub(r"\s+", " ", re.sub(r"[^\d.,()\-\s]", "", text)).strip()
    if core.startswith("(") != core.endswith(")"):
        return None  # an unclosed parenthesis
    negative = core.startswith("(")
    core = core.strip("()").strip()
    if core.startswith("-"):
        negative = True
        core = core[1:].strip()
    if not core or not _AMOUNT.match(core):
        return None
    core = core.replace(" ", "")
    match = re.search(r"[.,](\d{1,2})$", core)
    if match:
        whole = re.sub(r"[.,]", "", core[: match.start()]) or "0"
        cents = int(whole) * 100 + int(match.group(1).ljust(2, "0"))
    else:
        cents = int(re.sub(r"[.,]", "", core)) * 100
    return -cents if negative else cents


def quantity_of(printed: str | None) -> Decimal | None:
    """The number in a printed quantity ("2", "2x", "x 2", "1.5 kg"), or None."""
    if printed is None:
        return None
    found = _QUANTITY.findall(printed)
    if len(found) != 1:
        return None
    return Decimal(found[0].replace(",", "."))


def _norm(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def grounded(value: str, normalised_text: str) -> bool:
    """`value` appears in the text as a whole token run: "4.50" is not found inside "14.50",
    "1" not inside "12", and "13" not inside "13.42" (a separator between digits joins them).
    Case and spacing are ignored."""
    pattern = (
        r"(?<![0-9a-z])(?<![0-9][.,])" + re.escape(_norm(value)) + r"(?![0-9a-z])(?![.,][0-9])"
    )
    return re.search(pattern, normalised_text) is not None


def _values(receipt: Receipt) -> list[tuple[str, str | None]]:
    """(path, value) for every value field, line items included."""
    out: list[tuple[str, str | None]] = [
        (name, getattr(receipt, name))
        for name in ("subtotal", "tax", "service_charge", "discount", "total", "cash", "change")
    ]
    for i, item in enumerate(receipt.line_items):
        for name in ("name", "quantity", "unit_price", "price"):
            out.append((f"line_items[{i}].{name}", getattr(item, name)))
    return out


def _check(rule: str, fields: Iterable[str], ok: bool | None, detail: str = "") -> RuleResult:
    status: Status = "not_applicable" if ok is None else ("pass" if ok else "fail")
    return RuleResult(rule, status, tuple(fields), detail)


def _sum_or_none(values: Iterable[int | None]) -> int | None:
    total = 0
    for v in values:
        if v is None:
            return None
        total += v
    return total


def check(receipt: Receipt, parsed_text: str) -> Verdict:
    """Run every rule and decide. Pure: the same inputs always give the same verdict."""
    text = _norm(parsed_text)
    results: list[RuleResult] = []
    values = _values(receipt)

    results.append(_check("total_present", ["total"], receipt.total is not None))
    for path, value in values:
        if value is not None:
            results.append(_check("grounded", [path], grounded(value, text)))

    for path, value in values:
        name = path.rsplit(".", 1)[-1]
        if value is not None and (name in AMOUNT_FIELDS or name in ("unit_price", "price")):
            results.append(_check("amount_readable", [path], amount_minor(value) is not None))

    sub, tax, svc, disc, total = (
        amount_minor(receipt.subtotal),
        amount_minor(receipt.tax),
        amount_minor(receipt.service_charge),
        amount_minor(receipt.discount),
        amount_minor(receipt.total),
    )

    for i, item in enumerate(receipt.line_items):
        q, unit, price = (
            quantity_of(item.quantity),
            amount_minor(item.unit_price),
            amount_minor(item.price),
        )
        p = f"line_items[{i}]"
        ok = None if q is None or unit is None or price is None else q * unit == price
        results.append(
            _check("line_amount", [f"{p}.quantity", f"{p}.unit_price", f"{p}.price"], ok)
        )

    prices = [amount_minor(item.price) for item in receipt.line_items]
    items_total = _sum_or_none(prices) if prices else None
    item_paths = [f"line_items[{i}].price" for i in range(len(prices))]
    if sub is not None:
        ok = None if items_total is None else items_total == sub
        results.append(_check("items_sum_to_subtotal", [*item_paths, "subtotal"], ok))

    # Subtotal (or, without one, the items) plus tax, service and less discount must give the
    # total. A stated extra that doesn't read makes this not applicable (amount_readable has
    # already failed it). Tax may also be already included in the prices: then the total
    # checks without it, and the tax itself is left unchecked (not passed).
    base, base_paths = (sub, ["subtotal"]) if sub is not None else (items_total, item_paths)
    stated = [
        (f, receipt_value, minor)
        for f, receipt_value, minor in (
            ("tax", receipt.tax, tax),
            ("service_charge", receipt.service_charge, svc),
            ("discount", receipt.discount, disc),
        )
        if receipt_value is not None
    ]
    if total is not None and base_paths:
        if base is None or any(minor is None for _, _, minor in stated):
            results.append(_check("sums_to_total", [*base_paths, "total"], None))
        else:
            extras = (svc or 0) - abs(disc or 0)
            on_top = base + (tax or 0) + extras
            others = [f for f, _, _ in stated if f != "tax"]
            if total == on_top:
                fields = [*base_paths, *[f for f, _, _ in stated], "total"]
                results.append(_check("sums_to_total", fields, True))
            elif tax is not None and total == base + extras:
                results.append(_check("sums_to_total", [*base_paths, *others, "total"], True))
                results.append(_check("tax_included", ["tax"], None, "tax not checked"))
            else:
                fields = [*base_paths, *[f for f, _, _ in stated], "total"]
                results.append(_check("sums_to_total", fields, False))

    cash, change = amount_minor(receipt.cash), amount_minor(receipt.change)
    if cash is not None and change is not None:
        ok = None if total is None else cash - total == change
        results.append(_check("change_from_cash", ["cash", "total", "change"], ok))

    failed = {f for r in results if r.status == "fail" for f in r.fields}
    states: dict[str, FieldState] = {
        path: "absent" if value is None else ("untrusted" if path in failed else "trusted")
        for path, value in values
    }
    accepted = receipt.total is not None and all(s != "untrusted" for s in states.values())
    return Verdict("accepted" if accepted else "needs_review", states, results)
