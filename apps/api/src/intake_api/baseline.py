"""The rules baseline (ADR 0014, option 1): regular expressions and a few heuristics over the
parsed (Docling) text, no model call. It is the floor an LLM mode has to clearly beat in Eval 0,
not a product: deterministic and free, and knowingly brittle.

`extract_receipt(parsed_text)` is a pure function: the same text always gives the same
receipt. Amounts and quantities are tokens copied from the text as printed (the schema stores
strings), so the grounding check (D36) finds them; nothing is computed or reformatted. An item
name is the line's remaining words joined by single spaces after normalising (below), so a name
the receipt prints with `|`, `#` or `*` inside it ("NASI*GORENG") comes out with a space instead
("NASI GORENG") and is not grounded: the check then routes it to review.

It reads at most `MAX_INPUT_CHARS` of the text, cut back to the last whole line (the same bound
the model modes put on a prompt; receipts are short), and runs in time linear in what it reads.
`input_truncated(parsed_text)` says whether the cap cut anything, for the run record.

How it reads a receipt:
- Each line is normalised (NFKC; Markdown table pipes, `#` and `*` become spaces; a leading
  "- " bullet before a word is dropped; spaces collapsed). Matching is case-insensitive.
- An amount is a whitespace-separated token of digits and `.`/`,` separators, with an optional
  sign, parentheses or currency prefix (Rp, $, IDR, RM), that `rules.amount_minor` reads. A
  percentage ("10%") is never an amount.
- A summary line is classified by its label, first match wins, in this order:
  1. an item or quantity count ("TOTAL QTY", "Total Item"): a summary line with no value;
  2. subtotal ("SUBTOTAL", "Sub Total", "Sub-Total", "SUBTTL");
  3. discount ("DISC", "Discount", "Diskon", "Potongan");
  4. service charge ("SERVICE", "Service Charge", "SVC", "SRV"): kept apart from tax, as the
     schema (and CORD's `service_price`) does;
  5. tax ("TAX", "PPN", "PB1", "Pajak", "VAT", "GST"), unless the line is a total "incl." tax;
  6. change ("CHANGE", "Kembali", "Kembalian");
  7. cash ("CASH", "Tunai", "Bayar"), unless the line also says total ("Total Bayar");
  8. total ("TOTAL", "GRAND TOTAL", "Jumlah", "Amount Due").
  Its value is the last amount on the line, or, when the line has none, the last amount on the
  next line if that line holds nothing but amounts (Docling sometimes splits label and value).
  The first line of each kind wins, except that a "GRAND TOTAL" line beats a plain total.
- Line items are lines before the first summary line with a value (or a count) that have a
  name (two letters at least) and end in a price (an amount with a separator, or four digits
  or more). A count before the name ("2 NASI GORENG") or just before the price ("NASI GORENG
  2 50.000") is the quantity; a count and an amount before the price ("2 x 25.000 50.000",
  "2 @ 25.000 50.000") are the quantity and unit price. Lines naming a phone, tax ID, table,
  cashier, date or similar are skipped.

Known limits (it is a baseline): an item whose name and price are on different lines is
missed, as are sub-item modifiers; payment by card or e-money is not read; a receipt whose
summary labels are in another language or misspelt by OCR yields nulls; the first summary line
with a value ends the item region, so anything priced after it is ignored.

`BASELINE_VERSION` names the rules; `config_hash()` hashes it with the schema version and the
source of every module the output depends on (this file, `intake_api.rules` for
`amount_minor`, and the receipt schema for its blank-to-null rule), so an edit that forgets to
bump the version still shows up as a new configuration in the run records.
"""

import hashlib
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Final, Literal

import intake_schemas.receipt as receipt_schema
from intake_api import rules
from intake_api.rules import amount_minor
from intake_schemas.receipt import MAX_NAME_CHARS, SCHEMA_VERSION, LineItem, Receipt

BASELINE_VERSION: Final = "rules-baseline-v1"
# What the extraction record names as provider and model for a rules run.
PROVIDER_NAME: Final = "rules"
# How much of the parsed text the rules read: the model modes' prompt bound
# (`extract.MAX_TEXT_CHARS`), so a pathological parse can't hold the worker (review M1).
MAX_INPUT_CHARS: Final = 30_000

Kind = Literal["count", "subtotal", "discount", "service_charge", "tax", "change", "cash", "total"]

_AMOUNT_TOKEN = re.compile(r"^\(?-?(?:rp\.?|\$|idr|rm)?-?\d[\d.,]*\)?$", re.IGNORECASE)
# "x" or the multiplication sign (U+00D7) before or after a count: "2x", "x2", "2 \u00d7".
_QUANTITY_TOKEN = re.compile(r"^(?:[x\u00d7]\s?)?\d{1,3}(?:\s?[x\u00d7])?$", re.IGNORECASE)
_CONNECTORS: Final = frozenset({"x", "\u00d7", "@"})
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")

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
_GRAND = re.compile(r"\bgrand\s*total\b")
_SKIP = re.compile(
    r"\b(?:tel|telp|phone|fax|hp|wa|npwp|table|meja|kasir|cashier|date|tanggal|tgl|jam|time"
    r"|order|bill|no\.?\s*struk|receipt\s*no)\b"
)


def _normalise(line: str) -> str:
    # Drop what the receipt schema refuses (U+0000, lone surrogates; follow-up 137, closed), so a
    # character in the parse costs one value its grounding instead of failing every rules run.
    line = _UNSTORABLE.sub("", line)
    line = unicodedata.normalize("NFKC", line)
    line = re.sub(r"[|#*]", " ", line)
    line = re.sub(r"^\s*[-•]\s+(?=[^\W\d_])", "", line)
    return " ".join(line.split())


def _is_amount(token: str) -> bool:
    return (
        "%" not in token
        and _AMOUNT_TOKEN.match(token) is not None
        and amount_minor(token) is not None
    )


def _is_price(token: str) -> bool:
    """An amount that looks like a price, not a small count or a stray number."""
    digits = sum(c.isdigit() for c in token)
    return _is_amount(token) and (re.search(r"\d[.,]\d", token) is not None or digits >= 4)


def _is_quantity(token: str) -> bool:
    return _QUANTITY_TOKEN.match(token) is not None


def _kind(line: str) -> Kind | None:
    low = line.casefold()
    if _COUNT.search(low):
        return "count"
    if _SUBTOTAL.search(low):
        return "subtotal"
    if _DISCOUNT.search(low):
        return "discount"
    if _SERVICE.search(low):
        return "service_charge"
    if _TAX.search(low) and not (_TOTAL.search(low) and _INCLUDED.search(low)):
        return "tax"
    if _CHANGE.search(low):
        return "change"
    if _CASH.search(low) and not _TOTAL.search(low):
        return "cash"
    if _TOTAL.search(low):
        return "total"
    return None


def _last_amount(line: str) -> str | None:
    amounts = [t for t in line.split() if _is_amount(t)]
    return amounts[-1] if amounts else None


def _only_amounts(line: str) -> bool:
    tokens = line.split()
    return bool(tokens) and all(_is_amount(t) for t in tokens)


def _item(line: str) -> LineItem | None:
    tokens = line.split()
    tail: list[str] = []
    while tokens and (
        _is_amount(tokens[-1]) or _is_quantity(tokens[-1]) or tokens[-1].casefold() in _CONNECTORS
    ):
        tail.append(tokens.pop())  # appended then reversed: linear in the line (review M1)
    tail.reverse()
    if not tail or not _is_price(tail[-1]):
        return None
    price = tail[-1]
    rest = [t for t in tail[:-1] if t.casefold() not in _CONNECTORS]
    quantity: str | None = None
    unit_price: str | None = None
    if len(rest) >= 2 and _is_quantity(rest[-2]) and _is_price(rest[-1]):
        quantity, unit_price, rest = rest[-2], rest[-1], rest[:-2]
    elif rest and _is_quantity(rest[-1]):
        quantity, rest = rest[-1], rest[:-1]
    elif rest and _is_price(rest[-1]):
        unit_price, rest = rest[-1], rest[:-1]
    head = tokens + rest  # numbers not read as quantity or price stay in the name
    if quantity is None and len(head) > 1 and _is_quantity(head[0]):
        quantity, head = head[0], head[1:]
    name = " ".join(head)
    if sum(c.isalpha() for c in name) < 2:
        return None
    # A whole line over the schema's name bound is not an item name (follow-up 161, closed): the
    # price is kept and the name left null, so the receipt still validates.
    named = name if len(name) <= MAX_NAME_CHARS else None
    return LineItem(name=named, quantity=quantity, unit_price=unit_price, price=price)


def input_truncated(parsed_text: str) -> bool:
    """Whether `extract_receipt` reads less than the whole text."""
    return len(parsed_text) > MAX_INPUT_CHARS


def bounded_text(parsed_text: str) -> str:
    """The text the rules read: all of it, or the whole lines within `MAX_INPUT_CHARS` (a line
    cut in two could yield a partial amount that is still found in the text). A text-mode model
    prompt is cut the same way (`extract.build_prompt`), and validate grounds both in it."""
    if not input_truncated(parsed_text):
        return parsed_text
    head = parsed_text[:MAX_INPUT_CHARS]
    if parsed_text[MAX_INPUT_CHARS] in "\r\n":
        return head
    cut = max(head.rfind("\n"), head.rfind("\r"))
    return head[:cut] if cut >= 0 else ""


def extract_receipt(parsed_text: str) -> Receipt:
    """The receipt the rules read from the parsed text (at most `MAX_INPUT_CHARS` of it). Pure
    and deterministic."""
    text = bounded_text(parsed_text)
    lines = [n for n in (_normalise(raw) for raw in text.splitlines()) if n]
    found: dict[Kind, str] = {}
    grand_total: str | None = None
    items: list[LineItem] = []
    in_items = True
    for i, line in enumerate(lines):
        kind = _kind(line)
        if kind is None:
            if in_items and not _SKIP.search(line.casefold()):
                item = _item(line)
                if item is not None:
                    items.append(item)
            continue
        if kind == "count":
            in_items = False
            continue
        value = _last_amount(line)
        if value is None and i + 1 < len(lines) and _only_amounts(lines[i + 1]):
            value = _last_amount(lines[i + 1])
        if value is None:
            continue  # a label with no amount (a column header, say) doesn't end the items
        in_items = False
        if kind == "total" and grand_total is None and _GRAND.search(line.casefold()):
            grand_total = value
        found.setdefault(kind, value)
    return Receipt(
        line_items=items,
        subtotal=found.get("subtotal"),
        tax=found.get("tax"),
        service_charge=found.get("service_charge"),
        discount=found.get("discount"),
        total=grand_total or found.get("total"),
        cash=found.get("cash"),
        change=found.get("change"),
    )


# The modules whose source decides the output: these rules, `amount_minor` (what counts as an
# amount) and the receipt schema (`_blank_to_none`, the field set). Review L2.
_SOURCES: Final = (__file__, rules.__file__, receipt_schema.__file__)


@lru_cache
def config_hash() -> str:
    """Identifies the rules configuration: version, schema version and the source of each module
    in `_SOURCES` (newlines normalised, so a checkout's line endings don't change it)."""
    parts = [BASELINE_VERSION.encode(), SCHEMA_VERSION.encode()]
    parts += [Path(f).read_bytes().replace(b"\r\n", b"\n") for f in _SOURCES]
    return hashlib.sha256(b"\x1f".join(parts)).hexdigest()
