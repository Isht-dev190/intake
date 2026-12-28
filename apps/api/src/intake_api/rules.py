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
  the amount negative;
- but a letter between two digits ("1O0.00"), a lone letter against the first or last digit
  ("S0.00", "12.5O"; "Rp12.000" and "4.50USD" still read) or a digit from another script
  ("1\u09ea.00", which looks like 18.00 and is 14.00) makes it unreadable: these are how a
  lookalike total would be read as another number than the one a person sees.
A stated amount that doesn't read as one fails `amount_readable`, so the receipt goes to
review; the arithmetic it would feed is then not applicable. Three-decimal currencies would be
misread; receipts in our datasets don't use them.

Grounding ignores what a person can't see (`intake_schemas.receipt.plain_text`: controls and
invisible format characters), as the schema already strips it from values. Two rules guard the
text itself:
- `bidi_controls`: parsed text holding bidi embedding, override or isolate controls can show a
  person another order of characters than the one grounding reads, so every stated value is
  untrusted and the receipt goes to review;
- `grounded_visibly` (follow-up 86): given the layout (`Layout`, a PDF's lines split into those a
  person can see and those off the page, too small to read, or marked by the parser as holding
  text no one sees: white or background-coloured, under a shape or an image, clipped,
  transparent, invisible render mode, overprinted, too small, /ActualText), a value found in
  hidden text and in no visible text is untrusted; and when the layout is `checked` (a parser
  from `+child.5` on checked every line), a value found in no visible text at all is untrusted,
  wherever else it is, so parsed text that no checked line holds (a table's or a picture's,
  say) fails closed.

On a checked layout the parsed text is Docling's Markdown export, which escapes `_` as `\\_` and
`&`, `<`, `>` as HTML entities, while the layout's lines are the plain text: grounding then reads
the export through `markdown_plain`, the exact inverse of those escapes and nothing more (no
numeric entities, no other Markdown), so an honest value with such a character is found in both
(follow-up 368). The layout and the value are never unescaped: a value is still trusted only if
it is in a visible line's own text, so the unescape can't make text a person doesn't see, or an
entity a person sees printed, ground anything.

`line_amount` checks quantity x unit price = price exactly for a whole quantity. A fractional
quantity (an item sold by weight) is rounded by the till, so the line may be off by less than
one step of the price as printed (0.01 for "8.75", 0.1 for "8,7", 1 for "8.750" or "875"):
`LINE_ROUNDING_STEPS`, a first value, not measured on CORD (follow-up 46).

`near_label` (follow-up 47): a model can take a real amount from the wrong line, and grounding
alone still finds it. A summary amount (`AMOUNT_FIELDS`) is near its label when it is on a line
whose label names that field (the rules baseline's labels, `label_kinds`), or on the next line
when the label line holds no amount and that line holds no label (Docling splits "Total:" from
its amount). The total is always checked: it decides acceptance, and arithmetic alone can't catch
a total taken from the subtotal line when the tax is left out. Any other summary amount is
checked only when no arithmetic rule passed it, so a receipt whose sums check isn't sent to
review because OCR misspelt a label. With a layout that is checked or holds hidden text, the
lines read are the layout's visible ones only, never the parsed text, which holds hidden text
too (wave 13 review); an image's lines are its parsed text's. A failure makes the field
untrusted (the receipt goes to review); nothing is refused. Its false-review rate on CORD is
not measured yet (the rules eval after `receipt-rules-v6` is the first measure).

Open question for the maintainer (review 1.6): a field that no arithmetic rule could check (an
item name, or a tax the "included in prices" reading leaves unchecked) is trusted on grounding
alone (since v6, a summary amount on grounding and `near_label`).
"""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Final, Literal

from intake_schemas.receipt import Receipt, plain_text

Status = Literal["pass", "fail", "not_applicable"]
FieldState = Literal["trusted", "untrusted", "absent"]
Decision = Literal["accepted", "needs_review"]

# v6 (2026-12-28): grounding on a checked layout reads the Markdown export unescaped (368);
# `line_amount` allows rounding for a fractional quantity (46); `near_label` (47). A verdict can
# differ from v5 on any receipt: the total now needs its label.
# v5 (2026-12-27): `grounded_visibly` also counts the text the parser marks as unseen
# (`parse.Line.hidden`, parser `+child.4`, follow-up 86), and on a `checked` layout (`+child.5`)
# needs every value in visible text, so a PDF with white or covered text can get another verdict
# than under v4. Layouts without marks or the check give the same verdicts as v4.
# v4 (2026-12-26): lookalike amounts are unreadable, grounding ignores invisible characters, and
# the `bidi_controls` and `grounded_visibly` rules (follow-ups 86, 89).
# v3 (2026-12-26): a text-mode extraction is grounded only in the whole lines within the
# extraction's text bound (`validate.grounding_text`), so a long document can get another
# verdict than under v2. Any change to what a verdict can be is a new version.
RULES_VERSION: Final = "receipt-rules-v6"
MAX_AMOUNT_CHARS: Final = 32  # longer is not a receipt amount, and keeps int() bounded
AMOUNT_FIELDS: Final = ("subtotal", "tax", "service_charge", "discount", "total", "cash", "change")
# A fractional quantity's line may be off by less than this many steps of the price as printed
# (rounding or truncation by the till). A first value, not measured.
LINE_ROUNDING_STEPS: Final = 1
# Rules whose pass ties a value to others by arithmetic (`near_label` skips those values).
ARITHMETIC_RULES: Final = frozenset(
    {"line_amount", "items_sum_to_subtotal", "sums_to_total", "change_from_cash"}
)

_AMOUNT = re.compile(
    r"^\(?-?\d{1,3}(?:[.,\s]?\d{3})*(?:[.,]\d{1,2})?\)?$|^\(?-?\d+(?:[.,]\d{1,2})?\)?$"
)
_QUANTITY = re.compile(r"(\d+(?:[.,]\d+)?)")
# Bidi embeddings, overrides and isolates: they reorder what a person sees. The marks (U+200E,
# U+200F, U+061C) are left out: right-to-left text extraction commonly carries them.
_BIDI_CONTROLS = re.compile("[\u202a-\u202e\u2066-\u2069]")
_LETTER_AT_END = re.compile(r"([^\W\d_]+)$")
_LETTER_AT_START = re.compile(r"^([^\W\d_]+)")
# What Docling's Markdown export escapes (`_escape_underscores`, then `html.escape(quote=False)`).
_MARKDOWN_ESCAPES = re.compile(r"\\_|&(?:amp|lt|gt);")
_UNESCAPED: Final = {"\\_": "_", "&amp;": "&", "&lt;": "<", "&gt;": ">"}

# Summary labels, as the rules baseline reads them (`baseline._kind`, which takes the first
# match; here a line may label several fields).
_COUNT = re.compile(
    r"\btotal\s*(?:qty|quantity|item|items|menu|pcs)\b|\bqty\s*total\b|\bitem\s*count\b"
)
_SUBTOTAL = re.compile(r"\bsub\s*-?\s*total\b|\bsubttl\b")
_DISCOUNT = re.compile(r"\bdisc(?:ount)?\b|\bdiskon\b|\bpotongan\b")
_SERVICE = re.compile(r"\bservice\b|\bsvc\b|\bsrv\b")
_TAX = re.compile(r"\btax\b|\bppn\b|\bpb\s*1\b|\bpajak\b|\bvat\b|\bgst\b")
_INCLUDED = re.compile(r"\bincl")
_CHANGE = re.compile(r"\bchange\b|\bkembali(?:an)?\b")
_CASH = re.compile(r"\bcash\b|\btunai\b|\bbayar\b")
_TOTAL = re.compile(r"\btotal\b|\bjumlah\b|\bamount\s*due\b")
_AMOUNT_TOKEN = re.compile(r"^\(?-?(?:rp\.?|\$|idr|rm)?-?\d[\d.,]*\)?$")


@dataclass(frozen=True)
class Layout:
    """A document's parsed lines by visibility (`validate.layout_of`): `visible` holds the text a
    person can see, `hidden` the text of lines off the page, too small to read, or holding text
    the parser marked as unseen (the whole line). `checked`: the parser checked every line, so a
    value must be found in `visible`."""

    visible: str
    hidden: str
    checked: bool = False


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
    read = _read_amount(printed)
    return None if read is None else read[0]


def price_step(printed: str | None) -> int | None:
    """The step of a printed amount in minor units: 1 for two decimals ("8.75"), 10 for one
    ("8,7"), 100 for none ("8.750", "875"); None if it doesn't read as an amount."""
    read = _read_amount(printed)
    return None if read is None else read[1]


def _read_amount(printed: str | None) -> tuple[int, int] | None:
    """(minor units, step in minor units) of a printed amount."""
    if printed is None:
        return None
    text = unicodedata.normalize("NFKC", printed).strip()
    if len(text) > MAX_AMOUNT_CHARS or "%" in text:
        return None
    if _lookalike(text):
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
        step = 1 if len(match.group(1)) == 2 else 10
    else:
        cents = int(re.sub(r"[.,]", "", core)) * 100
        step = 100
    return (-cents if negative else cents), step


def _lookalike(text: str) -> bool:
    """A printed amount that could read as another number than the one a person sees."""
    digits = [i for i, c in enumerate(text) if c.isdigit()]
    if not digits:
        return False
    if any(not text[i].isascii() for i in digits):
        return True  # NFKC already made fullwidth and other compatibility digits ASCII
    first, last = digits[0], digits[-1]
    if any(c.isalpha() for c in text[first : last + 1]):
        return True
    before = _LETTER_AT_END.search(text[:first])
    after = _LETTER_AT_START.search(text[last + 1 :])
    return any(m is not None and len(m.group(1)) == 1 for m in (before, after))


def quantity_of(printed: str | None) -> Decimal | None:
    """The number in a printed quantity ("2", "2x", "x 2", "1.5 kg"), or None."""
    if printed is None:
        return None
    found = _QUANTITY.findall(printed)
    if len(found) != 1:
        return None
    return Decimal(found[0].replace(",", "."))


def line_amount_ok(
    quantity: Decimal | None, unit: int | None, price: int | None, step: int | None
) -> bool | None:
    """Whether quantity x unit price gives the price: exactly for a whole quantity; for a
    fractional one, within less than `LINE_ROUNDING_STEPS` steps of the printed price. None when
    a part doesn't read."""
    if quantity is None or unit is None or price is None or step is None:
        return None
    expected = quantity * unit
    if quantity == quantity.to_integral_value():
        return expected == price
    return abs(expected - price) < LINE_ROUNDING_STEPS * step


def markdown_plain(text: str) -> str:
    """Docling's Markdown export with its escapes undone: `\\_` to `_`, and `&amp;`, `&lt;`,
    `&gt;` to `&`, `<`, `>`, in one pass. Nothing else is decoded: a document that prints
    `&#52;` is exported as `&amp;#52;` and reads back as printed, never as "4"."""
    return _MARKDOWN_ESCAPES.sub(lambda m: _UNESCAPED[m.group(0)], text)


def label_kinds(line: str) -> frozenset[str]:
    """The summary fields a (casefolded) line's label names; `count` for an item count."""
    kinds: set[str] = set()
    if _COUNT.search(line):
        kinds.add("count")
    if _SUBTOTAL.search(line):
        kinds.add("subtotal")
    if _DISCOUNT.search(line):
        kinds.add("discount")
    if _SERVICE.search(line):
        kinds.add("service_charge")
    total = _TOTAL.search(line) is not None
    if _TAX.search(line) and not (total and _INCLUDED.search(line)):
        kinds.add("tax")  # "Total incl. PPN" labels the total, not the tax
    if _CHANGE.search(line):
        kinds.add("change")
    if _CASH.search(line) and not total:
        kinds.add("cash")  # "Total Bayar" is the total to pay
    if total and not kinds & {"count", "subtotal"}:
        kinds.add("total")
    return frozenset(kinds)


def _holds_amount(line: str) -> bool:
    return any(
        _AMOUNT_TOKEN.match(t) is not None and amount_minor(t) is not None
        for t in re.sub(r"[|#*]", " ", line).split()
    )


def near_label(value: str, kind: str, lines: list[str]) -> bool:
    """`value` is on a line labelled `kind`, or on the next line when the label line holds no
    amount and that line no label. `lines`: the normalised, non-blank lines of the text."""
    for i, line in enumerate(lines):
        if kind not in label_kinds(line):
            continue
        if grounded(value, line):
            return True
        after = lines[i + 1] if i + 1 < len(lines) else None
        if (
            after is not None
            and not _holds_amount(line)
            and not label_kinds(after)
            and grounded(value, after)
        ):
            return True
    return False


def _label_lines(parsed_text: str, layout: Layout | None) -> list[str]:
    """The lines `near_label` reads: with a layout that is checked or holds hidden text (the
    cases `grounded_visibly` reads it), only its visible lines, so a label or an amount a person
    can't see never places a value (a hidden "TOTAL 50.00" line must not vouch for a total read
    from the subtotal line); otherwise (images, older layouts) the parsed text's lines."""
    if layout is not None and (layout.checked or layout.hidden.strip()):
        source = layout.visible
    else:
        source = parsed_text
    return [n for n in (_norm(raw) for raw in source.splitlines()) if n]


def _norm(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", plain_text(text)).casefold().split())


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


def check(receipt: Receipt, parsed_text: str, *, layout: Layout | None = None) -> Verdict:
    """Run every rule and decide. Pure: the same inputs always give the same verdict. `layout`
    is given for a PDF (`validate.layout_of`); the two text rules add a result only when they
    find something. On a checked layout the text is read through `markdown_plain`."""
    if layout is not None and layout.checked:
        parsed_text = markdown_plain(parsed_text)
    text = _norm(parsed_text)
    results: list[RuleResult] = []
    values = _values(receipt)
    present = [path for path, value in values if value is not None]

    results.append(_check("total_present", ["total"], receipt.total is not None))
    found: list[tuple[str, str]] = []
    for path, value in values:
        if value is not None:
            in_text = grounded(value, text)
            results.append(_check("grounded", [path], in_text))
            if in_text:
                found.append((path, value))

    if present and _BIDI_CONTROLS.search(parsed_text):
        detail = "parsed text holds bidi embedding, override or isolate controls"
        results.append(_check("bidi_controls", present, False, detail))

    if layout is not None and (layout.checked or layout.hidden.strip()):
        visible, hidden = _norm(layout.visible), _norm(layout.hidden)
        for path, value in found:
            if grounded(value, visible):
                continue
            if grounded(value, hidden):
                detail = "found only in text a person can't see"
            elif layout.checked:
                detail = "not found in any checked visible line"
            else:
                continue
            results.append(_check("grounded_visibly", [path], False, detail))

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
        ok = line_amount_ok(
            quantity_of(item.quantity),
            amount_minor(item.unit_price),
            amount_minor(item.price),
            price_step(item.price),
        )
        p = f"line_items[{i}]"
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

    confirmed = {
        f for r in results if r.rule in ARITHMETIC_RULES and r.status == "pass" for f in r.fields
    }
    grounded_paths = {path for path, _ in found}
    lines: list[str] | None = None
    for name in AMOUNT_FIELDS:
        value = getattr(receipt, name)
        if value is None or name not in grounded_paths:
            continue
        if name != "total" and name in confirmed:
            continue
        if lines is None:
            lines = _label_lines(parsed_text, layout)
        ok = near_label(value, name, lines)
        detail = "" if ok else "not on or just after a line labelled as this field"
        results.append(_check("near_label", [name], ok, detail))

    failed = {f for r in results if r.status == "fail" for f in r.fields}
    states: dict[str, FieldState] = {
        path: "absent" if value is None else ("untrusted" if path in failed else "trusted")
        for path, value in values
    }
    accepted = receipt.total is not None and all(s != "untrusted" for s in states.values())
    return Verdict("accepted" if accepted else "needs_review", states, results)
