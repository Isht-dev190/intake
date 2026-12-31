"""`receipt-rules-v10` against v9 over generated receipts: v10 never accepts what v9 refused, gives
v9's exact verdict when no add-on is priced, and otherwise only adds the `add_on_priced` check.

v9's side is frozen in `data/rules-v9-verdicts.txt`: per generated case, v9's decision (`A`
accepted, `R` needs_review) and the first 12 hex digits of a sha256 over its whole verdict but the
version. It was written by v9's own code (f3da42e), by running this module
(`python -m tests.test_rules_v10_differential` from apps/api). That is refused under any other
rules version, so a change to the generator needs that commit's `rules.py`. A later rules
version that changes another verdict retires this file with v10.

Receipts, texts and layouts are drawn from fixed seeds: synthetic, no result. Pure: no database."""

import hashlib
import json
import random
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from intake_api import rules
from intake_api.rules import Layout, amount_minor, check
from intake_schemas.receipt import Receipt

GOLDEN = Path(__file__).parent / "data" / "rules-v9-verdicts.txt"
CASES = 6000
ITEMS = ("KOPI SUSU", "ROTI BAKAR", "NASI GORENG", "ES TEH", "MIE AYAM")
ADD_ONS = ("KEJU", "ES", "GIFT WRAP", "LESS ICE", "SERVICE", "DISKON")
PRICES = (100, 150, 250, 500, 750, 1000)
UNPRICED = (None, None, "0", "0.00")
UNREADABLE = ("1.5O", "40%", "1\u09ea.00")


@dataclass(frozen=True)
class Case:
    receipt: Receipt
    text: str
    layout: Layout | None
    ocr_image: bool


def _money(cents: int) -> str:
    return f"{'-' if cents < 0 else ''}{abs(cents) // 100}.{abs(cents) % 100:02d}"


def _case(n: int) -> Case:
    """Case `n`: a receipt whose sums hold with its add-ons on top, already included or neither,
    and a text that prints it, sometimes with a line missing, hidden or reordered."""
    rng = random.Random(f"rules-v10:{n}")
    kind = ("none", "unpriced", "any", "any")[n % 4]
    items, lines, base, extra = [], ["KEDAI CONTOH"], 0, 0
    for name in rng.sample(ITEMS, rng.randint(1, 3)):
        count, unit = rng.randint(1, 2), rng.choice(PRICES)
        price = count * unit + (100 if rng.random() < 0.04 else 0)
        base += price
        item: dict[str, Any] = {"name": name, "price": _money(price), "add_ons": []}
        if rng.random() < 0.5:
            item |= {"quantity": str(count), "unit_price": _money(unit)}
            lines.append(f"{name} {count} X {_money(unit)} {_money(price)}")
        else:
            lines.append(f"{name} {_money(price)}")
        for _ in range(0 if kind == "none" else rng.choice((0, 1, 1, 2))):
            printed: str | None = rng.choice(UNPRICED)
            if kind == "any" and rng.random() < 0.7:
                cents = rng.choice(PRICES) * (-1 if rng.random() < 0.15 else 1)
                printed = rng.choice(UNREADABLE) if rng.random() < 0.05 else _money(cents)
            extra += amount_minor(printed) or 0
            label = rng.choice(ADD_ONS)
            quantity = rng.choice((None, None, "1", "2"))
            lines.append(" ".join(p for p in ("+", quantity, label, printed) if p is not None))
            named = label if rng.random() > 0.1 else None
            item["add_ons"].append({"name": named, "quantity": quantity, "price": printed})
        items.append(item)

    receipt: dict[str, Any] = {"line_items": items}
    subtotal = base + rng.choice((0, extra, extra))
    if rng.random() < 0.08:
        subtotal += rng.choice(PRICES)
    if rng.random() < 0.5:
        receipt["subtotal"] = _money(subtotal)
        lines.append(f"SUBTOTAL {_money(subtotal)}")
    total = subtotal
    for field, label, sign in (
        ("tax", "TAX", rng.choice((0, 1))),
        ("service_charge", "SERVICE", 1),
        ("discount", "DISKON", -1),
    ):
        if rng.random() < 0.2:
            cents = rng.choice((50, 60, 125))
            total += sign * cents
            lines.append(f"{label} {_money(cents)}")
            if rng.random() > 0.1:  # else the model missed the line
                receipt[field] = _money(cents)
    lines.append(f"TOTAL {_money(total)}")
    if rng.random() < 0.12:  # a changed total, printed too
        total += rng.choice((extra, -extra, *PRICES))
        lines.append(f"TOTAL {_money(total)}")
    if rng.random() > 0.03:
        receipt["total"] = _money(total)
    if rng.random() < 0.3:
        paid = total + rng.choice((0, 500, 1000))
        receipt |= {"cash": _money(paid), "change": _money(paid - total)}
        lines += [f"CASH {_money(paid)}", f"CHANGE {_money(paid - total)}"]
    if rng.random() < 0.08:
        lines.pop(rng.randrange(1, len(lines)))
    if rng.random() < 0.02:
        lines[-1] = f"\u202e{lines[-1]}\u202c"

    layout = None
    if rng.random() < 0.25:
        hidden = [lines[rng.randrange(1, len(lines))]] if rng.random() < 0.3 else []
        visible = [line for line in lines if line not in hidden]
        layout = Layout("\n".join(visible), "\n".join(hidden), checked=rng.random() < 0.7)
    ocr_image = layout is None and rng.random() < 0.3
    return Case(Receipt.model_validate(receipt), "\n".join(lines), layout, ocr_image)


@cache
def _verdicts() -> tuple[tuple[Case, dict[str, Any]], ...]:
    found = []
    for n in range(CASES):
        c = _case(n)
        verdict = check(c.receipt, c.text, layout=c.layout, ocr_image=c.ocr_image)
        found.append((c, verdict.as_json()))
    return tuple(found)


def _line(verdict: dict[str, Any]) -> str:
    body = {k: verdict[k] for k in ("decision", "fields", "rules")}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:12]
    return ("A" if verdict["decision"] == "accepted" else "R") + digest


def _priced(receipt: Receipt) -> list[str]:
    """The paths of the add-on prices that read as an amount other than zero, told from what the
    generator printed (`PRICES`, `UNPRICED`, `UNREADABLE`), not by the rules under test."""
    return [
        f"line_items[{i}].add_ons[{j}].price"
        for i, item in enumerate(receipt.line_items)
        for j, add_on in enumerate(item.add_ons)
        if add_on.price not in UNREADABLE and re.search(r"[1-9]", add_on.price or "")
    ]


def _golden() -> Iterator[tuple[Case, dict[str, Any], str]]:
    lines = GOLDEN.read_text(encoding="ascii").split()
    assert len(lines) == CASES
    for (case, verdict), line in zip(_verdicts(), lines, strict=True):
        yield case, verdict, line


def test_v10_never_accepts_what_v9_refused() -> None:
    seen: Counter[tuple[str, bool, str]] = Counter()
    for n, (case, verdict, v9) in enumerate(_golden()):
        v10 = "A" if verdict["decision"] == "accepted" else "R"
        assert not (v9[0] == "R" and v10 == "A"), n
        seen[v9[0], bool(_priced(case.receipt)), v10] += 1
    # The cases reach every side of the comparison, so it can't pass by being empty.
    assert min(seen["A", False, "A"], seen["R", False, "R"], seen["R", True, "R"]) > 500
    assert seen["A", True, "R"] > 500  # what v10 changes
    assert seen["A", True, "A"] == 0


def test_with_no_priced_add_on_the_verdict_is_v9s() -> None:
    same = {"without add-ons": 0, "with add-ons": 0}
    for n, (case, verdict, v9) in enumerate(_golden()):
        if _priced(case.receipt):
            continue
        assert _line(verdict) == v9, n
        some = any(item.add_ons for item in case.receipt.line_items)
        same["with add-ons" if some else "without add-ons"] += 1
    assert min(same.values()) > 1000


def test_with_a_priced_add_on_v10_only_adds_its_check() -> None:
    """Taking the `add_on_priced` results out, and with them what they alone made untrusted, gives
    v9's verdict back: every other check still runs and still says what it said."""
    for n, (case, verdict, v9) in enumerate(_golden()):
        priced = _priced(case.receipt)
        if not priced:
            continue
        added = [r for r in verdict["rules"] if r["rule"] == "add_on_priced"]
        assert [r["fields"] for r in added] == [[path] for path in priced], n
        assert {r["status"] for r in added} == {"fail"} and verdict["decision"] == "needs_review"
        assert all(verdict["fields"][path] == "untrusted" for path in priced)
        kept = [r for r in verdict["rules"] if r["rule"] != "add_on_priced"]
        failed = {f for r in kept if r["status"] == "fail" for f in r["fields"]}
        fields = {
            path: "trusted" if path in priced and path not in failed else state
            for path, state in verdict["fields"].items()
        }
        accepted = case.receipt.total is not None and "untrusted" not in fields.values()
        decision = "accepted" if accepted else "needs_review"
        assert _line({"decision": decision, "fields": fields, "rules": kept}) == v9, n


if __name__ == "__main__":
    if rules.RULES_VERSION != "receipt-rules-v9":
        raise SystemExit(f"{GOLDEN.name} is v9's: this is {rules.RULES_VERSION}")
    text = "".join(_line(verdict) + "\n" for _, verdict in _verdicts())
    GOLDEN.write_text(text, encoding="ascii", newline="\n")
