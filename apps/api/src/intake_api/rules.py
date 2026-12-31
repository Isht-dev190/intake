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

A line that names a subtotal or an item count and also a whole-word total of its own
(`receipt-rules-v8`, follow-up 610: a checked PDF layout can give "SUBTOTAL 7.75 TAX 0.62 TOTAL
8.37" as one visible line) labels the total too. "SUBTOTAL" never names it ("total" inside a
word is no label), nor does the "total" of "Sub Total" or "Total Qty", which the subtotal and
count labels cover. On any line that names several kinds, every kind is placed only by its own
label (follow-up 701): the value must be in the text after one of its labels and before the
first label after that with an amount between (`_segments`), never elsewhere on the line and
never on the next line, so a total taken from the subtotal amount beside it still fails, and so
does a subtotal or a tax taken from the total. An amount there is bounded as grounding bounds a
value, so one joined to its label or the next by ":", ",", ";" or "=" ("SUBTOTAL:7.75
TAX:0.62") ends a segment too (wave 19 review). Labels with no amount between read as one
("SERVICE TAX 1.000" places a service charge or a tax). Such a line with more than
`MAX_LINE_LABELS` label starts places nothing, and the search is O(n log n) in the line's labels
and amounts (wave 19 review: it was cubic on a line of labels, a cost any upload could set).
"5ub total" and "su8 total" are subtotal labels in the exact reading too. A line naming one kind
reads as under v7.

OCR tolerance (follow-up 353, `receipt-rules-v7`): in image and hybrid modes the model reads the
photo while grounding reads Tesseract's OCR of it, so an honest value can differ from the text by
OCR noise alone. It widens what D36 counts as a value appearing in the parsed text, so it is off
unless the validate worker is started with `INTAKE_VALIDATE_OCR_TOLERANCE` (off by default until
the maintainer records a D36 amendment, follow-up 500); with it off, every verdict is v6's. For an
image upload read in those modes only (`check(..., ocr_image=True)`; `validate.ocr_tolerant`;
never a PDF, never text mode), a value that exact grounding misses may still ground, and the
`grounded` result then says `ocr_tolerant` in its detail:
- an amount (`AMOUNT_FIELDS`, unit price, price) when a number on one OCR line reads as the same
  amount (`_ocr_numbers`): up to `MAX_OCR_WINDOW` whitespace-separated pieces, each character a
  digit, a separator, a sign or one of `OCR_DIGITS` (letters Tesseract gives for a digit: O, o,
  D for 0; I, l for 1; Z for 2; S for 5; B for 8), with at most `MAX_OCR_CONFUSIONS` such letters
  and no more than half as many as real digits, so letter-only noise ("SO", "OS") never reads; a
  space only as a thousands separator (each later group exactly three digits, "18 O00") or
  beside a separator before a group of three ("26 , S00"), never with other separators ("1
  26,000" is two numbers); no leading zero. Its digits must then be the value's: there is no
  edit distance over digits, so a value one real digit off never grounds. "20,000" and "20.000"
  read as the same amount already (`amount_minor`). The amount must be the same: a decimal point
  OCR dropped ("450" for "4.50") does not ground, since any plain integer anywhere in the text
  (a year, a receipt number, an IDR price in whole units) would then ground a value a hundred
  times smaller, and linear arithmetic still checks a receipt scaled down whole (wave 14 review);
- a quantity when such a number (one piece, beside an "x" or "@" allowed) reads as the same
  quantity;
- an item name of at least `OCR_NAME_MIN_CHARS` letters and digits that matches a run of words in
  the text, casefolded, with punctuation and spaces left out, character for character except for
  at most one OCR confusion per `OCR_NAME_EDIT_STEP` characters (at most `MAX_OCR_NAME_EDITS`):
  a letter read as the digit `OCR_DIGITS` gives for it, or "i" and "l" for each other
  (`_NAME_CONFUSIONS`). No other substitution, insertion or deletion counts, so "AYAM BAKAR MADA"
  never grounds in "AYAM BAKAR MADU" (wave 14 review); a name holding digits needs the same
  digits in the same order. The work is bounded: the text's word runs are indexed by length once
  per check, so each name is compared only with runs of its own length.
`near_label` reads those numbers too, and a label with OCR digits in a word ("T0TAL",
"SUBT0TA1") as the label. The image's text is Docling's Markdown export, read through
`markdown_plain` like a checked layout's. All of these are first values, not measured on CORD.
The cost: a value a person reads off the photo is trusted when OCR read the same digits, letters
for digits included, so the homoglyph attack the text rules refuse ("12.5O" for "12.50") is
accepted from a photo, where it is what the pixels show; a value that is itself a lookalike still
fails `amount_readable`, and the arithmetic and label rules run as before.

Add-ons (`receipt-rules-v9`, schema receipt-v3): the add-on lines under an item
(`line_items[i].add_ons[j]`: name, quantity, price) are values like any other: each is grounded
(with OCR tolerance as an item's name, quantity or price), and a stated add-on price must read
as an amount. Whether a receipt's sums count add-on prices depends on the till: on CORD v2 dev,
looked at by eye, a priced add-on is charged on top of its item ("Dum Dum Thai Coffee 19.000" +
"Ice 1.000" = subtotal 20.000 on dev-0071; dev-0084 and dev-0091 the same), while other tills
print an option's price already counted in the item's line. So the items' sum (for
`items_sum_to_subtotal`, and for `sums_to_total` without a subtotal) passes either with the
item prices alone or with the add-on prices added. Only the reading with the add-on prices
confirms them: when the items alone give the sum, the add-on prices sit in no arithmetic rule
and are trusted on grounding alone, as an item name is (a short CORD-style price such as
"1.000" grounds easily, follow-up 975). A failed sum marks them untrusted with the items'. A
receipt with no add-on gets v8's verdict; one whose add-ons are all unpriced or priced 0 gets
v8's arithmetic.

Because either sum passes, a wrong receipt can pass too (a planted add-on, a total changed by an
add-on's price, a charge or an item filed as an add-on; follow-ups 1010 to 1014). So a receipt
that states an add-on with a price other than zero always goes to review (`receipt-rules-v10`):
each such price fails `add_on_priced`, which names the line and the add-on by number, never by
the document's text. Every other check still runs, and the sums still pass either way, so the
reviewer sees what they found. The strict default until there is evidence to loosen it (975).
What it can't catch is an add-on whose `price` is null or 0: one planted, one with a changed
quantity, a zero-priced item filed as one (1010, 1014), or one whose printed price the model left
out (1015) or put in its name or quantity (1017).

Open question for the maintainer (review 1.6): a field that no arithmetic rule could check (an
item name, or a tax the "included in prices" reading leaves unchecked) is trusted on grounding
alone (since v6, a summary amount on grounding and `near_label`).
"""

import re
import unicodedata
from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from functools import partial
from itertools import accumulate, pairwise
from typing import Final, Literal

from intake_schemas.receipt import Receipt, plain_text

Status = Literal["pass", "fail", "not_applicable"]
FieldState = Literal["trusted", "untrusted", "absent"]
Decision = Literal["accepted", "needs_review"]

# v10 (2026-12-31): an add-on with a price other than zero sends the receipt to review
# (`add_on_priced`, follow-ups 1010 to 1014). Nothing else changes: a receipt with none gets v9's
# verdict, and none that v9 refused is accepted (`tests/test_rules_v10_differential.py`).
# v9 (2026-12-31): add-ons under items (receipt-v3): grounded and `amount_readable` like item
# values, and the items' sum may count their prices (see the module docstring). A receipt
# without add-ons gets v8's verdict.
# v8 (2026-12-29): a line naming a subtotal or an item count also labels a whole-word total of
# its own, and on such a line the total is placed only by the text after its label (follow-up
# 610). An honest receipt whose layout gives SUBTOTAL and TOTAL on one line can now be accepted.
# On any line naming several kinds, each is placed only by the text after its own labels, and
# "5ub total" is a subtotal label (701); an amount joined to a label by ":", ",", ";" or "="
# ends a kind's text, more than `MAX_LINE_LABELS` labels place nothing (wave 19 review); a line
# naming one kind reads as under v7.
# v7 (2026-12-28): OCR tolerance for image uploads read in image or hybrid mode (follow-up 353):
# their values may ground through OCR confusions and separators, and their text is read through
# `markdown_plain`. Text mode and PDFs get the same verdicts as under v6, and so does every
# extraction while the validate worker's `INTAKE_VALIDATE_OCR_TOLERANCE` is off (the default,
# pending a D36 amendment, follow-up 500); a verdict that used it says `ocr_tolerant`.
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
RULES_VERSION: Final = "receipt-rules-v10"
MAX_AMOUNT_CHARS: Final = 32  # longer is not a receipt amount, and keeps int() bounded
AMOUNT_FIELDS: Final = ("subtotal", "tax", "service_charge", "discount", "total", "cash", "change")
# A fractional quantity's line may be off by less than this many steps of the price as printed
# (rounding or truncation by the till). A first value, not measured.
LINE_ROUNDING_STEPS: Final = 1
# Rules whose pass ties a value to others by arithmetic (`near_label` skips those values).
ARITHMETIC_RULES: Final = frozenset(
    {"line_amount", "items_sum_to_subtotal", "sums_to_total", "change_from_cash"}
)

# OCR tolerance (follow-up 353; first values, not measured). Letters Tesseract gives for a digit,
# read as that digit only inside a number on an image's OCR line; case matters ("b" is not "B").
OCR_DIGITS: Final = {"O": "0", "o": "0", "D": "0", "I": "1", "l": "1", "Z": "2", "S": "5", "B": "8"}
MAX_OCR_CONFUSIONS: Final = 2  # such letters in one number, and at most half its real digits
MAX_OCR_WINDOW: Final = 4  # whitespace-separated pieces in one number ("26 , S00" is three)
OCR_NAME_MIN_CHARS: Final = 8  # a shorter name grounds exactly or not at all
OCR_NAME_EDIT_STEP: Final = 8  # one OCR confusion per this many characters of the name
MAX_OCR_NAME_EDITS: Final = 2
OCR_NAME_MAX_WORDS: Final = 5000  # a longer text grounds names exactly only (bounded time)
OCR_TOLERANT: Final = "ocr_tolerant"  # the `grounded` detail of a value grounded this way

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

# Summary labels, from the rules baseline's (`baseline._kind`, which takes the first match; here
# a line may label several fields). Since v8 they differ: `_SUBTOTAL` also reads "5ub total" and
# "su8 total", which the baseline still reads as a total (follow-up 701).
_COUNT = re.compile(
    r"\btotal\s*(?:qty|quantity|item|items|menu|pcs)\b|\bqty\s*total\b|\bitem\s*count\b"
)
# "5ub total" and "su8 total" too (v8, follow-up 701): the digits OCR gives for "s" and "b" in a
# word of their own would otherwise leave "total" a total label in the exact reading.
_SUBTOTAL = re.compile(r"\b[s5]u[b8]\s*-?\s*total\b|\bsubttl\b")
_DISCOUNT = re.compile(r"\bdisc(?:ount)?\b|\bdiskon\b|\bpotongan\b")
_SERVICE = re.compile(r"\bservice\b|\bsvc\b|\bsrv\b")
_TAX = re.compile(r"\btax\b|\bppn\b|\bpb\s*1\b|\bpajak\b|\bvat\b|\bgst\b")
_INCLUDED = re.compile(r"\bincl")
_CHANGE = re.compile(r"\bchange\b|\bkembali(?:an)?\b")
_CASH = re.compile(r"\bcash\b|\btunai\b|\bbayar\b")
_TOTAL = re.compile(r"\btotal\b|\bjumlah\b|\bamount\s*due\b")
# A price of nothing but zeros, with a sign or a currency mark: "0", "Rp 0", "0.00", "0,-".
_ZERO_PRICE = re.compile(
    r"[\s(\-]*(?:rp\.?|\$|idr|rm)?[\s\-]*0[\s0.,]*[\s)\-]*(?:rp|idr|rm)?", re.IGNORECASE
)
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


def _states_a_price(printed: str | None) -> bool:
    """Whether an add-on's price reads as an amount and is more than zeros. `amount_minor` drops
    words, so "0 RIBU LIMA" reads as 0 there: only plain zeros count as zero here."""
    if amount_minor(printed) is None:
        return False  # unpriced, or `amount_readable`'s to fail
    return not _ZERO_PRICE.fullmatch(unicodedata.normalize("NFKC", printed or "").strip())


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
    if _total_spans(line):
        # v8: beside a subtotal or a count label, only a total label of its own counts
        kinds.add("total")
    return frozenset(kinds)


_KIND_LABELS: Final = {
    "count": _COUNT,
    "subtotal": _SUBTOTAL,
    "discount": _DISCOUNT,
    "service_charge": _SERVICE,
    "tax": _TAX,
    "change": _CHANGE,
    "cash": _CASH,
}


# A line naming several kinds with more label starts than this places nothing on that line (it
# fails closed): no receipt line holds this many, and it bounds the work one line can cost (wave
# 19 review). A first value, not measured.
MAX_LINE_LABELS: Final = 64

# An amount in a line, bounded as `grounded` bounds a value: no letter or digit beside it and no
# separator and digit ("7.75" is not read inside "17.75" or "7.750"), so the amounts of
# "SUBTOTAL:7.75", "7.75," and "TOTAL=8.37" are found (wave 19 review), as grounding finds them.
_GROUND_BEFORE: Final = r"(?<![0-9a-z])(?<![0-9][.,])"
_GROUND_AFTER: Final = r"(?![0-9a-z])(?![.,][0-9])"
_AMOUNT_IN_TEXT = re.compile(
    _GROUND_BEFORE + r"\(?-?(?:rp\.?|\$|idr|rm)?-?\d(?:[\d.,]*\d)?\)?" + _GROUND_AFTER
)


class _Cover:
    """Spans, for asking whether a span overlaps any of them in O(log n)."""

    def __init__(self, spans: Iterable[tuple[int, int]]) -> None:
        ordered = sorted(spans)
        self._starts = [start for start, _ in ordered]
        self._reach = list(accumulate((end for _, end in ordered), max))

    def overlaps(self, start: int, end: int) -> bool:
        before = bisect_left(self._starts, end)  # the spans that start before `end`
        return before > 0 and self._reach[before - 1] > start


def _shared_spans(reads: list[str]) -> list[tuple[int, int]]:
    """The spans of the subtotal and count labels on any of `reads` (a line and its readings)."""
    return [m.span() for read in reads for p in (_COUNT, _SUBTOTAL) for m in p.finditer(read)]


def _total_spans(line: str, taken: _Cover | None = None) -> list[tuple[int, int]]:
    """The spans of the total labels on a (casefolded) line outside its subtotal and count
    labels: the "total" of "sub total" or "total qty" is theirs, and "subtotal" holds none
    (`_TOTAL` needs a word boundary). `taken`: those labels' spans, by default the line's own;
    for OCR, every reading's (`_line_labels`)."""
    if taken is None:
        taken = _Cover(_shared_spans([line]))
    return [m.span() for m in _TOTAL.finditer(line) if not taken.overlaps(*m.span())]


def _right_after(read: str, spans: list[tuple[int, int]]) -> set[int]:
    """The positions just after each span and the spaces, colons, dots and dashes after it."""
    out: set[int] = set()
    for _, end in spans:
        while end < len(read) and read[end] in " :.-":
            end += 1
        out.add(end)
    return out


@dataclass(frozen=True)
class _LineLabels:
    """The labels of a line naming several kinds (`_line_labels`), as sorted positions."""

    own_ends: list[int]  # the ends of the labels of the kind looked for
    starts: list[int]  # the starts of every label that can end a segment
    cuts: list[int]  # the starts and ends of every label


def _line_labels(reads: list[str], kind: str) -> _LineLabels | None:
    """The labels `_segments` reads on a line that names several kinds (v8, follow-ups 610 and
    701), or None past `MAX_LINE_LABELS` (the line then places nothing). The labels are the
    line's `label_kinds` of `reads` (so the tax of "Total incl. PPN" is none), and a cash label
    not right after a total label ("Total Bayar" is the total to pay; "TOTAL 8.37 CASH 10.00"
    ends at "cash"). `reads`: the casefolded line and its OCR readings, all of one length. A
    total label that any reading's subtotal or count label covers is not one of its own ("5ub
    total" read as "sub total"; review of wave 18)."""
    kinds: frozenset[str] = frozenset().union(*(label_kinds(r) for r in reads))
    taken = _Cover(_shared_spans(reads))
    own: set[int] = set()
    starts: set[int] = set()
    cuts: set[int] = set()
    for read in reads:
        totals = _total_spans(read, taken)
        named: list[tuple[str, tuple[int, int]]] = []
        if "total" in kinds:
            named += [("total", span) for span in totals]
        for name, pattern in _KIND_LABELS.items():
            if name in kinds:
                named += [(name, m.span()) for m in pattern.finditer(read)]
        after_total = _right_after(read, totals)
        named += [("cash", m.span()) for m in _CASH.finditer(read) if m.start() not in after_total]
        for name, (start, end) in named:
            starts.add(start)
            cuts.update((start, end))
            if name == kind:
                own.add(end)
        if len(starts) > MAX_LINE_LABELS:
            return None
    return _LineLabels(sorted(own), sorted(starts), sorted(cuts))


def _segments(
    labels: _LineLabels, amounts: Iterable[tuple[int, int]], length: int
) -> list[tuple[int, int]]:
    """Where an amount labelled by the kind looked for may sit on a line that names several
    kinds (v8, follow-ups 610 and 701): from the end of each of its labels to the start of the
    first label after it with an amount (one of `amounts`, spans on the line) between, or the
    line's end (`length`). So an amount is labelled by the labels just before it, read as one
    when nothing but words and marks sit between them ("SERVICE TAX 1.000" labels both;
    "SUBTOTAL 7.75 TAX 0.62" labels 0.62 a tax only). O(n log n) in the labels and amounts: the
    least end of an amount starting at or after each label end, then the first label start at
    or after it (wave 19 review; the search slice by slice was cubic on a line of labels)."""
    ordered = sorted(amounts)
    amount_starts = [start for start, _ in ordered]
    least = [length + 1] * (len(ordered) + 1)
    for k in range(len(ordered) - 1, -1, -1):
        least[k] = min(ordered[k][1], least[k + 1])
    out = []
    for end in labels.own_ends:
        first = least[bisect_left(amount_starts, end)]
        k = bisect_left(labels.starts, first)
        out.append((end, labels.starts[k] if k < len(labels.starts) else length))
    return out


def _amount_spans(line: str) -> list[tuple[int, int]]:
    """The spans of the amounts in a (casefolded) line (`_AMOUNT_IN_TEXT`, read by
    `amount_minor`)."""
    return [m.span() for m in _AMOUNT_IN_TEXT.finditer(line) if amount_minor(m.group()) is not None]


def _ocr_regions(line: str, cuts: list[int]) -> "list[tuple[int, int, _OcrNumbers]]":
    """The OCR numbers of a line (case kept) between each two of `cuts` (its label starts and
    ends), for the regions that hold an amount: a number never runs through a label, which
    always holds a letter OCR never gives for a digit."""
    bounds = sorted({0, len(line), *cuts})
    out = []
    for start, end in pairwise(bounds):
        numbers = _ocr_numbers([line[start:end]])
        if numbers.amounts:
            out.append((start, end, numbers))
    return out


def _within(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    """Whether one of `spans` (sorted, their ends in the same order) lies in [start, end)."""
    k = bisect_left(spans, (start, -1))
    return k < len(spans) and spans[k][1] <= end


def _placed_by_own_label(
    value: str, kind: str, folded: str, reads: list[str], ocr_line: str | None
) -> bool:
    """`value` is in one of `kind`'s segments of a line that names several kinds (`_segments`):
    found as `grounded` finds it in the whole line, or (`ocr_line`, the line with its case, for
    OCR tolerance) as an OCR number between two labels."""
    labels = _line_labels(reads, kind)
    if labels is None or not labels.own_ends:
        return False
    amounts = _amount_spans(folded)
    regions = [] if ocr_line is None else _ocr_regions(ocr_line, labels.cuts)
    segments = _segments(labels, [*amounts, *((a, b) for a, b, _ in regions)], len(folded))
    found = _occurrences(value, folded)
    by_ocr = [(a, b) for a, b, numbers in regions if numbers.amount(value)]
    return any(_within(found, a, b) or _within(by_ocr, a, b) for a, b in segments)


def _occurrences(value: str, normalised_text: str) -> list[tuple[int, int]]:
    """The spans where `grounded` finds `value` in the text, overlapping ones included."""
    norm = _norm(value)
    if not norm:
        return []
    pattern = _GROUND_BEFORE + "(?=" + re.escape(norm) + _GROUND_AFTER + ")"
    return [(m.start(), m.start() + len(norm)) for m in re.finditer(pattern, normalised_text)]


def _holds_amount(line: str) -> bool:
    return any(
        _AMOUNT_TOKEN.match(t) is not None and amount_minor(t) is not None
        for t in re.sub(r"[|#*]", " ", line).split()
    )


def near_label(value: str, kind: str, lines: list[str], *, ocr: bool = False) -> bool:
    """`value` is on a line labelled `kind`, or on the next line when the label line holds no
    amount and that line no label. `lines`: the normalised, non-blank lines of the text (case
    kept or not: each is casefolded here). `ocr`: the lines are an image's OCR, read with OCR
    tolerance (`_ocr_label_kinds`, `_OcrNumbers`; follow-up 353)."""
    folded = [line.casefold() for line in lines]
    numbers: dict[int, _OcrNumbers] = {}

    def kinds(i: int) -> frozenset[str]:
        return _ocr_label_kinds(folded[i]) if ocr else label_kinds(folded[i])

    def line_numbers(i: int) -> _OcrNumbers:
        if i not in numbers:
            numbers[i] = _ocr_numbers([lines[i]])
        return numbers[i]

    def on(i: int) -> bool:
        return grounded(value, folded[i]) or (ocr and line_numbers(i).amount(value))

    def holds_amount(i: int) -> bool:
        return _holds_amount(folded[i]) or (ocr and bool(line_numbers(i).amounts))

    for i in range(len(lines)):
        line_kinds = kinds(i)
        if kind not in line_kinds:
            continue
        if len(line_kinds) > 1:
            # v8 (610, 701): on a line naming several kinds, only the text after a label of
            # this kind places the value, never the rest of the line or the next line. OCR
            # numbers read the line with its case; a casefold that changed the line's length
            # ("\u00df" to "ss") leaves the line to exact reading.
            reads = _label_reads(folded[i]) if ocr else [folded[i]]
            ocr_line = lines[i] if ocr and len(lines[i]) == len(folded[i]) else None
            if _placed_by_own_label(value, kind, folded[i], reads, ocr_line):
                return True
            continue
        if on(i):
            return True
        if i + 1 < len(lines) and not holds_amount(i) and not kinds(i + 1) and on(i + 1):
            return True
    return False


def _label_lines(parsed_text: str, layout: Layout | None) -> list[str]:
    """The lines `near_label` reads: with a layout that is checked or holds hidden text (the
    cases `grounded_visibly` reads it), only its visible lines, so a label or an amount a person
    can't see never places a value (a hidden "TOTAL 50.00" line must not vouch for a total read
    from the subtotal line); otherwise (images, older layouts) the parsed text's lines. Case is
    kept, for the OCR reading of an image's lines (`near_label` casefolds)."""
    if layout is not None and (layout.checked or layout.hidden.strip()):
        source = layout.visible
    else:
        source = parsed_text
    return _plain_lines(source)


def _plain_lines(text: str) -> list[str]:
    """The non-blank lines of `text`, as grounding reads them but with case kept."""
    lines = (
        " ".join(unicodedata.normalize("NFKC", plain_text(raw)).split())
        for raw in text.splitlines()
    )
    return [line for line in lines if line]


# -- OCR tolerance (follow-up 353) ------------------------------------------------------------

_OCR_CONFUSED: Final = frozenset(OCR_DIGITS)
_OCR_ALLOWED: Final = frozenset("0123456789.,-() ") | _OCR_CONFUSED
_OCR_TO_DIGIT: Final = str.maketrans(OCR_DIGITS)
# Marks OCR leaves around a number ("~7", "\"0,000", "| 26,000 |", "@5.000"), taken off its ends
# only.
_OCR_EDGE: Final = "\"'`~*:;=#<>[]{}|!?@"
_OCR_CURRENCY = re.compile(r"^(?:rp\.?|idr|rm|usd|\$)\s*", re.IGNORECASE)
_OCR_QUANTITY_MARK = re.compile("^[x\u00d7@]+|[x\u00d7@]+$", re.IGNORECASE)
# A space before a group of three digits, beside a separator: "26 , 500" -> "26,500".
_OCR_SPACED_SEPARATOR = re.compile(r"\s*([.,])\s*(?=\d{3}(?!\d))")
# Digits OCR gives for a letter, read back inside a word that also holds a letter ("T0TAL").
_OCR_LETTERS_L: Final = str.maketrans({"0": "o", "1": "l", "5": "s", "8": "b"})
_OCR_LETTERS_I: Final = str.maketrans({"0": "o", "1": "i", "5": "s", "8": "b"})
_WORD_WITH_LETTER_AND_DIGIT = re.compile(r"\b(?=\w*[^\W\d_])(?=\w*\d)\w+\b")


@dataclass(frozen=True)
class _OcrNumbers:
    """The numbers read on OCR lines with tolerance: `amounts` maps an amount's absolute minor
    units to whether it was ever printed negative; `quantities` the quantities as printed, with a
    decimal comma as a point ("1,5" is "1.5"; "19.000" is not "19")."""

    amounts: dict[int, bool]
    quantities: frozenset[str]

    def amount(self, value: str) -> bool:
        """Whether an amount `value` reads as one of these numbers: the same amount, never only
        the same digits ("450" is 450.00, not 4.50)."""
        minor = amount_minor(value)
        if minor is None:
            return False  # a lookalike or unreadable value never grounds this way
        negative = self.amounts.get(abs(minor))
        return negative is not None and (minor >= 0 or negative)

    def quantity(self, value: str) -> bool:
        found = _QUANTITY.findall(value)
        return len(found) == 1 and found[0].replace(",", ".") in self.quantities


def _ocr_window(window: str, *, quantity: bool) -> str | None:
    """A run of OCR pieces as a number's characters, with the OCR confusions read as digits; None
    when it is not one number (`check`'s docstring, "OCR tolerance")."""
    text = window.strip(_OCR_EDGE + " ").rstrip(".,").strip(_OCR_EDGE + " ")
    text = _OCR_CURRENCY.sub("", text)
    if quantity:
        text = _OCR_QUANTITY_MARK.sub("", text.strip("() ")).strip(_OCR_EDGE + "() ")
    if not text or any(c not in _OCR_ALLOWED for c in text):
        return None
    real = sum(c.isdigit() for c in text)
    confused = sum(c in _OCR_CONFUSED for c in text)
    if real == 0 or (confused and (confused > MAX_OCR_CONFUSIONS or confused > real // 2)):
        return None
    mapped = text.translate(_OCR_TO_DIGIT)
    if not (mapped[0].isdigit() or mapped[0] in "(-") or not (
        mapped[-1].isdigit() or mapped[-1] == ")"
    ):
        return None
    return mapped


def _ocr_core(mapped: str) -> tuple[str, bool] | None:
    """(digits and separators, negative) of a mapped window: spaces only as thousands separators,
    a sign only in front or as surrounding parentheses, no leading zero."""
    core, negative = mapped, False
    if core.startswith("(") and core.endswith(")"):
        # "(5.000)" is a negative amount; "(2)", a quantity in brackets, is not.
        core = core[1:-1].strip()
        negative = any(c in core for c in ".,")
    if core.startswith("-"):
        core, negative = core[1:].strip(), True
    if not core or any(c not in "0123456789., " for c in core):
        return None
    core = _OCR_SPACED_SEPARATOR.sub(r"\1", core)
    if " " in core:
        groups = core.split(" ")
        if any(c in core for c in ".,") or not 1 <= len(groups[0]) <= 3:
            return None  # spaces mixed with separators: more than one number
        if any(len(g) != 3 for g in groups[1:]):
            return None
        core = "".join(groups)
    if not core[0].isdigit() or not core[-1].isdigit():
        return None
    if core[0] == "0" and len(core) > 1 and core[1].isdigit():
        return None  # a leading zero: "000" or "07.50" is not how a receipt prints an amount
    return core, negative


def _ocr_numbers(lines: Iterable[str]) -> _OcrNumbers:
    """Every number on each line (case kept), read with OCR tolerance; a number never spans
    lines."""
    amounts: dict[int, bool] = {}
    quantities: set[str] = set()
    for line in lines:
        pieces = line.split()
        for i in range(len(pieces)):
            for j in range(i + 1, min(len(pieces), i + MAX_OCR_WINDOW) + 1):
                window = " ".join(pieces[i:j])
                mapped = _ocr_window(window, quantity=False)
                read = None if mapped is None else _ocr_core(mapped)
                if read is not None:
                    core, negative = read
                    minor = amount_minor(core)
                    if minor is not None:
                        amounts[minor] = amounts.get(minor, False) or negative
                if j == i + 1:
                    number = _ocr_window(window, quantity=True)
                    if number is not None and re.fullmatch(
                        r"[1-9]\d*(?:[.,]\d+)?|0[.,]\d+", number
                    ):
                        quantities.add(number.replace(",", "."))
    return _OcrNumbers(amounts, frozenset(quantities))


def _ocr_label_kinds(line: str) -> frozenset[str]:
    """`label_kinds` of a casefolded OCR line, also reading digits in a word that holds a letter
    as the letters OCR mistakes them for ("t0tal", "subt0ta1"); a label read either way counts."""
    return frozenset().union(*(label_kinds(read) for read in _label_reads(line)))


def _label_reads(line: str) -> list[str]:
    """A casefolded OCR line, then (when a word holds a letter and a digit) its two readings with
    such digits as letters; every reading has the line's length (one character for one)."""
    reads = [line]
    if _WORD_WITH_LETTER_AND_DIGIT.search(line):
        # one pass per table (wave 19 review: a substitution per word was quadratic on a long
        # line); every such word is one of the pattern's matches, so the readings are the same
        for table in (_OCR_LETTERS_L, _OCR_LETTERS_I):
            reads.append(_WORD_WITH_LETTER_AND_DIGIT.sub(partial(_translated, table), line))
    return reads


def _translated(table: dict[int, str], match: re.Match[str]) -> str:
    return match.group(0).translate(table)


def _fold_words(text: str) -> list[str]:
    """Casefolded words of letters and digits, everything else a space."""
    folded = unicodedata.normalize("NFKC", plain_text(text)).casefold()
    return re.sub(r"[\W_]+", " ", folded).split()


# The substitutions an OCR'd name may differ by (casefolded): a letter and the digit OCR gives for
# it (`OCR_DIGITS`), and "i" and "l". Nothing else: "madu" and "mada" are two products.
_NAME_CONFUSIONS: Final = frozenset(
    {frozenset((letter.casefold(), digit)) for letter, digit in OCR_DIGITS.items()}
    | {frozenset(("i", "l"))}
)


def _confusions_within(a: str, b: str, limit: int) -> bool:
    """Whether same-length `a` and `b` differ only by at most `limit` `_NAME_CONFUSIONS`."""
    differ = 0
    for x, y in zip(a, b, strict=True):
        if x != y:
            differ += 1
            if differ > limit or frozenset((x, y)) not in _NAME_CONFUSIONS:
                return False
    return True


@dataclass
class _NameIndex:
    """An OCR text's words (`_fold_words`) for name grounding: runs of `span` words are indexed
    by their length without spaces, once per span, so a name is compared only with runs of its
    own length (bounded work, wave 14 review)."""

    words: list[str]
    _by_span: dict[int, dict[int, list[int]]] = field(default_factory=dict)

    def _runs(self, span: int, size: int) -> list[int]:
        index = self._by_span.get(span)
        if index is None:
            index = {}
            lengths = [len(w) for w in self.words]
            run = sum(lengths[:span])
            for i in range(len(self.words) - span + 1):
                if i:
                    run += lengths[i + span - 1] - lengths[i - 1]
                index.setdefault(run, []).append(i)
            self._by_span[span] = index
        return index.get(size, [])

    def grounds(self, value: str) -> bool:
        name_words = _fold_words(value)
        name = "".join(name_words)
        size = len(name)
        if size < OCR_NAME_MIN_CHARS or len(self.words) > OCR_NAME_MAX_WORDS:
            return False
        limit = min(MAX_OCR_NAME_EDITS, size // OCR_NAME_EDIT_STEP)
        digits = "".join(c for c in name if c.isdigit())
        count = len(name_words)
        for span in range(max(1, count - 1), count + 2):
            for i in self._runs(span, size):
                candidate = "".join(self.words[i : i + span])
                if digits and "".join(c for c in candidate if c.isdigit()) != digits:
                    continue
                if _confusions_within(candidate, name, limit):
                    return True
        return False


def ocr_name_grounded(value: str, words: list[str]) -> bool:
    """An item name that matches a run of `words` (the text's `_fold_words`) up to
    `_NAME_CONFUSIONS` (one per `OCR_NAME_EDIT_STEP` characters, at most `MAX_OCR_NAME_EDITS`);
    a name under `OCR_NAME_MIN_CHARS` never, and a name holding digits only next to the same
    digits in the same order."""
    return _NameIndex(words).grounds(value)


@dataclass(frozen=True)
class _OcrText:
    """An image's OCR text, indexed once for tolerant grounding."""

    numbers: _OcrNumbers
    names: _NameIndex

    @classmethod
    def of(cls, text: str) -> "_OcrText":
        return cls(_ocr_numbers(_plain_lines(text)), _NameIndex(_fold_words(text)))

    def grounds(self, path: str, value: str) -> bool:
        name = path.rsplit(".", 1)[-1]
        if name in AMOUNT_FIELDS or name in ("unit_price", "price"):
            return self.numbers.amount(value)
        if name == "quantity":
            return self.numbers.quantity(value)
        if name == "name":
            return self.names.grounds(value)
        return False


def _norm(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", plain_text(text)).casefold().split())


def grounded(value: str, normalised_text: str) -> bool:
    """`value` appears in the text as a whole token run: "4.50" is not found inside "14.50",
    "1" not inside "12", and "13" not inside "13.42" (a separator between digits joins them).
    Case and spacing are ignored. A value with nothing a person can see is never found (the
    empty pattern would match "." or ""). No schema-valid value normalises to nothing, so no
    verdict changes: `tests/test_grounding_vectors.py` scans every code point for one that
    `_norm` empties and the schema keeps. The review page's matcher
    (`apps/web/src/lib/field-boxes.ts`) runs the same shared vectors
    (`tests/data/grounding-vectors.json`, follow-up 441)."""
    norm = _norm(value)
    if not norm:
        return False
    pattern = _GROUND_BEFORE + re.escape(norm) + _GROUND_AFTER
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
        for j, add_on in enumerate(item.add_ons):
            for name in ("name", "quantity", "price"):
                out.append((f"line_items[{i}].add_ons[{j}].{name}", getattr(add_on, name)))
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


def check(
    receipt: Receipt, parsed_text: str, *, layout: Layout | None = None, ocr_image: bool = False
) -> Verdict:
    """Run every rule and decide. Pure: the same inputs always give the same verdict. `layout`
    is given for a PDF (`validate.layout_of`); the two text rules and `add_on_priced` add a
    result only when they find something. On a checked layout the text is read through
    `markdown_plain`.
    `ocr_image`: the text is the OCR of an image upload the model read itself (image or hybrid
    mode; `validate.ocr_tolerant`), so values also ground with OCR tolerance (follow-up 353) and
    the text, Docling's Markdown export, is read through `markdown_plain`. An image has no
    layout: both together are a ValueError."""
    if ocr_image and layout is not None:
        raise ValueError("OCR tolerance is for image uploads, which have no layout")
    if ocr_image or (layout is not None and layout.checked):
        parsed_text = markdown_plain(parsed_text)
    text = _norm(parsed_text)
    ocr = _OcrText.of(parsed_text) if ocr_image else None
    results: list[RuleResult] = []
    values = _values(receipt)
    present = [path for path, value in values if value is not None]

    results.append(_check("total_present", ["total"], receipt.total is not None))
    found: list[tuple[str, str]] = []
    for path, value in values:
        if value is not None:
            in_text, detail = grounded(value, text), ""
            if not in_text and ocr is not None and ocr.grounds(path, value):
                in_text, detail = True, OCR_TOLERANT
            results.append(_check("grounded", [path], in_text, detail))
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

    for i, item in enumerate(receipt.line_items):
        for j, add_on in enumerate(item.add_ons):
            if _states_a_price(add_on.price):
                detail = (
                    f"in the extraction, line {i + 1}, add-on {j + 1} has a price; it may be"
                    " charged on top of the line's price or already be in it, so a person checks"
                )
                path = f"line_items[{i}].add_ons[{j}].price"
                results.append(_check("add_on_priced", [path], False, detail))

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
    # The items' sum read two ways when an add-on is priced (v9): without and with the add-on
    # prices. Unreadable add-on prices leave only the first (amount_readable has failed them).
    add_on_prices = [
        (f"line_items[{i}].add_ons[{j}].price", amount_minor(add_on.price))
        for i, item in enumerate(receipt.line_items)
        for j, add_on in enumerate(item.add_ons)
        if add_on.price is not None
    ]
    add_on_paths = [path for path, _ in add_on_prices]
    add_ons_total = _sum_or_none(minor for _, minor in add_on_prices)
    item_bases: list[tuple[int | None, list[str]]] = [(items_total, item_paths)]
    if items_total is not None and add_on_prices and add_ons_total:
        item_bases.append((items_total + add_ons_total, [*item_paths, *add_on_paths]))
    if sub is not None:
        if items_total is None:
            results.append(_check("items_sum_to_subtotal", [*item_paths, "subtotal"], None))
        else:
            passed = next((paths for base, paths in item_bases if base == sub), None)
            if passed is not None:
                results.append(_check("items_sum_to_subtotal", [*passed, "subtotal"], True))
            else:
                read = dict.fromkeys(p for _, paths in item_bases for p in paths)
                results.append(_check("items_sum_to_subtotal", [*read, "subtotal"], False))

    # Subtotal (or, without one, the items) plus tax, service and less discount must give the
    # total. A stated extra that doesn't read makes this not applicable (amount_readable has
    # already failed it). Tax may also be already included in the prices: then the total
    # checks without it, and the tax itself is left unchecked (not passed).
    bases: list[tuple[int | None, list[str]]] = (
        [(sub, ["subtotal"])] if sub is not None else item_bases
    )
    base, base_paths = bases[0]
    all_base_paths = list(dict.fromkeys(p for _, paths in bases for p in paths))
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
            others = [f for f, _, _ in stated if f != "tax"]
            readable = [(b, paths) for b, paths in bases if b is not None]
            on_top = next((ps for b, ps in readable if total == b + (tax or 0) + extras), None)
            included = (
                next((ps for b, ps in readable if total == b + extras), None)
                if tax is not None and on_top is None
                else None
            )
            if on_top is not None:
                fields = [*on_top, *[f for f, _, _ in stated], "total"]
                results.append(_check("sums_to_total", fields, True))
            elif included is not None:
                results.append(_check("sums_to_total", [*included, *others, "total"], True))
                results.append(_check("tax_included", ["tax"], None, "tax not checked"))
            else:
                fields = [*all_base_paths, *[f for f, _, _ in stated], "total"]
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
        ok = near_label(value, name, lines, ocr=ocr_image)
        detail = "" if ok else "not on or just after a line labelled as this field"
        results.append(_check("near_label", [name], ok, detail))

    failed = {f for r in results if r.status == "fail" for f in r.fields}
    states: dict[str, FieldState] = {
        path: "absent" if value is None else ("untrusted" if path in failed else "trusted")
        for path, value in values
    }
    accepted = receipt.total is not None and all(s != "untrusted" for s in states.values())
    return Verdict("accepted" if accepted else "needs_review", states, results)
