"""Rule candidates (follow-ups 1011, 1012, 1013, 1016): what a stricter rules version would newly
send to review, counted on recorded dev predictions. Evidence for a decision; no rule changes.

`python -m intake_evals rule-candidates RECORD.json...` takes the predictions of Eval 0 dev records
(image-first or hybrid), their CORD labels and the photos' cached parsed text, as
`grounding-report` does, runs the validate stage's own verdict on each and asks every candidate
below whether it would send that receipt to review. A candidate only adds reviews: none accepts a
receipt the rules refuse. No model call, no stack, no LLM judge.

The candidates, each in one sentence (a receipt goes to review when it says so):

- `unpriced_item_no_subtotal`: an item has no price and no subtotal is stated.
- `priced_items_miss_total`: an item has no price, and the other items' prices do not give the
  total, through the subtotal if one is stated, with tax, service charge and discount.
- `no_items`: a total is stated and no item is.
- `total_unconfirmed`: no sum confirmed the total, from the items through the subtotal if one is
  stated; this covers the three rules above and also reviews a free item with no price.
- `price_reused`: more items have a price of the same amount than times the text prints it.
- `item_line_unmatched`: an item with a price has no name, or its name and price are not printed
  together (the price's line, the line before and the line after).
- `other_total_printed`: the text prints another amount at a total label, one the receipt does not
  state as its subtotal, tax, service charge or discount, nor as cash or change when the cash
  covers the total. A bare number of up to three digits ("TOTAL 125") is taken for a count.
- `charges_too_large`: tax and service charge together are over `MAX_CHARGES` of the subtotal (or
  of the items' sum), a first value, not measured.
- `item_named_as_summary`: an item's name holds a summary label (tax, service, discount, total...).

`COMBINATIONS` are candidates taken together (review when any says so): `as_requested` holds the
fixes first proposed in follow-ups 1016 and 1013, `totals` the ones aimed at a changed total.
A price of 0 is left out of `price_reused` and `item_line_unmatched`: it can't move a total.

Views of each prediction (`VIEWS`), since nearly every dev photo already goes to review for values
the OCR text does not hold (follow-up 353):

- `as_deployed`, and `ocr_tolerant` (`INTAKE_VALIDATE_OCR_TOLERANCE` on);
- `ignoring_grounding`: as deployed, but a receipt counts as accepted when a total is stated and no
  rule except `grounded` failed. A candidate that reads the text (`TEXT_CANDIDATES`) can judge only
  the values it finds there, so `not_judged` counts the accepted receipts it could not judge in
  full: a 0 beside a high `not_judged` is missing evidence, not a cost of 0;
- `printed_lines`: as deployed, but on the lines CORD's annotators typed from the same photo
  (`printed_lines`), in place of our OCR: what the rules would do with near-perfect OCR. CORD
  transcribes the item and summary lines, not every line, so a printed line it left out is unseen;
- `as_deployed_all`, `ocr_tolerant_all`, `printed_lines_all`: every prediction, whatever the rules
  decide. Not new reviews: they show a candidate firing on a right receipt that some other rule
  already sends to review, a false review waiting for that rule or the OCR to get better.

In each view a candidate's `newly_reviewed` are the accepted receipts (in the `_all` views, all) it
fires on: `false_reviews` when the prediction is fully correct (`metrics`: every scalar field and
line item; add-ons are not in it), else `catches`, of which `catches_wrong_total` have a total
other than the label's. `labels` runs the rules and every candidate on the CORD labels themselves
as if a model had read each receipt perfectly, on the printed lines: each one that fires is a
false review.

Dev, in-sample, labels unaudited. Refused (exit 2), beyond `grounding-report`'s refusals: a sample
outside the seeded 30-document dev selection sample (`cord.dev_sample_ids`), so neither the test
split nor the other dev documents, kept as a holdout, can be read by accident.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
from functools import cached_property
from pathlib import Path
from typing import Any, Final

from intake_api import rules
from intake_api.validate import grounding_text
from intake_evals import adapters, grounding
from intake_evals.cord import LABELS_FILE, CordFormatError, dev_sample_ids, map_gt_parse
from intake_evals.grounding import GroundingRefused, Texts
from intake_evals.harness import (
    FIXTURE_PURPOSE,
    IMAGE_SOURCE_FILE,
    REPO_ROOT,
    RUNS_DIR,
    GitState,
    git_snapshot,
    image_source_of,
    is_fixture,
    unpack_git,
)
from intake_evals.metrics import score_document
from intake_evals.normalise import amount_form
from intake_schemas.receipt import LineItem, Receipt

RECORD_FORMAT: Final = "rule-candidates-v1"
RUN_PREFIX: Final = "rule-candidates-"
# CORD v2's 100 dev ids, as `cord.load_split` names them; the seeded sample is drawn from these.
DEV_IDS: Final = tuple(f"cord-v2-dev-{i:04d}" for i in range(100))
PURPOSE: Final = (
    "rule candidates (follow-ups 1011, 1012, 1013, 1016): what stricter rules would newly send to"
    " review, on recorded dev predictions; dev, in-sample, labels unaudited; no model call, no LLM"
    " judge; not an accuracy result"
)
# Tax and service charge over this part of what they are charged on are not taken for real ones. A
# first value, not measured: Indonesian receipts print 10 or 11 % tax and 5 to 10 % service.
MAX_CHARGES: Final = Fraction(30, 100)
_MARK_BEFORE: Final = re.compile(r"\b(rp|idr|rm)\.?(?=\d)", re.IGNORECASE)
_MARK_AFTER: Final = re.compile(r"(?<=\d)(rp|idr|rm)\b", re.IGNORECASE)
SOURCES: Final = (*grounding.RULES_SOURCES, "intake_evals.rule_candidates")


# --- the printed lines ---------------------------------------------------------------------------


def printed_lines(ground_truth: Mapping[str, Any]) -> str:
    """The lines CORD's annotators typed (`valid_line`): the words of one `row_id` are a printed
    line, in reading order (row ids rise down the page, words from left to right)."""
    rows: dict[int, list[tuple[int, str]]] = {}
    for part in ground_truth["valid_line"]:
        for word in part["words"]:
            rows.setdefault(int(word["row_id"]), []).append(
                (int(word["quad"]["x1"]), str(word["text"]))
            )
    return "\n".join(" ".join(t for _, t in sorted(words)) for _, words in sorted(rows.items()))


def load_printed_lines(
    truth: Mapping[str, Receipt], snapshot: Path | None = None
) -> dict[str, str]:
    """`printed_lines` of each sample from the local CORD snapshot (`adapters.snapshot_dir`),
    refused unless its label is the record's. No other document's label is parsed."""
    path = (snapshot or adapters.snapshot_dir()) / "dev" / LABELS_FILE
    out: dict[str, str] = {}
    with path.open(encoding="utf-8") as rows:
        for line in rows:
            found = re.match(r'\{"id": "([a-z0-9-]+)"', line)
            if found is None or found.group(1) not in truth:
                continue
            sid = found.group(1)
            try:
                ground_truth = json.loads(json.loads(line)["ground_truth"])
                same = map_gt_parse(ground_truth["gt_parse"]).receipt == truth[sid]
                out[sid] = printed_lines(ground_truth)
            except (ValueError, KeyError, TypeError, CordFormatError) as exc:
                raise GroundingRefused(f"{sid}: its CORD label does not read") from exc
            if not same:
                raise GroundingRefused(f"{sid}: its CORD label is not the record's")
    if missing := sorted(set(truth) - set(out)):
        raise GroundingRefused(f"no CORD label for {', '.join(missing)}")
    return out


# --- the text a candidate reads ------------------------------------------------------------------


@dataclass(frozen=True)
class Page:
    """An image's parsed text as `rules.check` reads it: exact, or with OCR tolerance."""

    text: str
    tolerant: bool

    @cached_property
    def lines(self) -> list[str]:
        return rules._plain_lines(rules.markdown_plain(self.text) if self.tolerant else self.text)

    @cached_property
    def folded(self) -> list[str]:
        return [line.casefold() for line in self.lines]

    @cached_property
    def total_lines(self) -> list[str]:
        """The lines with a currency mark parted from its amount ("Rp.12.500", "12.500IDR")."""
        apart = [_MARK_BEFORE.sub(r"\1 ", line) for line in self.lines]
        return [_MARK_AFTER.sub(r" \1", line) for line in apart]

    @cached_property
    def numbers(self) -> list[rules._OcrNumbers]:
        return [rules._ocr_numbers([line]) for line in self.lines] if self.tolerant else []

    def times_on(self, i: int, value: str) -> int:
        """How often line `i` prints the amount `value`; OCR tolerance finds it once a line."""
        found = len(rules._occurrences(value, self.folded[i]))
        return found or int(self.tolerant and self.numbers[i].amount(value))

    def names_near(self, i: int, name: str) -> bool:
        """`name` is printed in line `i` and its two neighbours, read as one run of words."""
        window = self.lines[max(0, i - 1) : i + 2]
        if rules.grounded(name, " ".join(window).casefold()):
            return True
        words = [w for line in window for w in rules._fold_words(line)]
        return self.tolerant and rules.ocr_name_grounded(name, words)

    def prints_name(self, name: str) -> bool:
        return any(self.names_near(i, name) for i in range(len(self.lines)))

    def total_amounts(self) -> set[int]:
        """The amounts printed at a total label, in minor units. A bare number of up to three
        digits is taken for a count ("TOTAL 3"), and a zero for none."""
        lines, found = self.total_lines, set()
        for i, line in enumerate(lines):
            for match in rules._AMOUNT_IN_TEXT.finditer(line.casefold()):
                printed = match.group()
                minor = rules.amount_minor(printed)
                digits = sum(c.isdigit() for c in printed)
                money = minor and (digits > 3 or "." in printed or "," in printed)
                if money and rules.near_label(printed, "total", lines, ocr=self.tolerant):
                    found.add(abs(minor or 0))
            # OCR tolerance reads every run of pieces ("1 250 000" is also 1 250 and 250 000):
            # only the largest is taken.
            read = max(self.numbers[i].amounts, default=0) if self.tolerant else 0
            printed = f"{read // 100}.{read % 100:02d}"
            if read >= 100_000 and rules.near_label(printed, "total", lines, ocr=True):
                found.add(read)
        return found


@dataclass(frozen=True)
class Answer:
    """Whether a candidate sends the receipt to review, and whether it judged all of it."""

    fires: bool
    judged: bool = True


def _priced(receipt: Receipt) -> list[tuple[LineItem, str, int]]:
    """The items with a price other than zero that reads: the item, its price and minor units."""
    out = []
    for item in receipt.line_items:
        minor = rules.amount_minor(item.price)
        if item.price is not None and minor:
            out.append((item, item.price, minor))
    return out


def _unpriced(receipt: Receipt) -> bool:
    """An item with no price. One that does not read already fails `amount_readable`."""
    return any(item.price is None for item in receipt.line_items)


def _sums_hold(receipt: Receipt) -> bool:
    """The items give the subtotal, if stated, and it (or they) the total, by the rules' sums."""
    passed = {r.rule for r in rules.check(receipt, "").rules if r.status == "pass"}
    return "sums_to_total" in passed and (
        receipt.subtotal is None or "items_sum_to_subtotal" in passed
    )


def unpriced_item_no_subtotal(receipt: Receipt, page: Page) -> Answer:
    return Answer(receipt.subtotal is None and _unpriced(receipt))


def priced_items_miss_total(receipt: Receipt, page: Page) -> Answer:
    if not _unpriced(receipt):
        return Answer(False)
    priced = [i for i in receipt.line_items if i.price is not None]
    return Answer(not _sums_hold(receipt.model_copy(update={"line_items": priced})))


def no_items(receipt: Receipt, page: Page) -> Answer:
    return Answer(receipt.total is not None and not receipt.line_items)


def total_unconfirmed(receipt: Receipt, page: Page) -> Answer:
    return Answer(not _sums_hold(receipt))


def price_reused(receipt: Receipt, page: Page) -> Answer:
    items = _priced(receipt)
    fires, judged = False, True
    for minor, count in Counter(m for _, _, m in items).items():
        spellings = sorted({price for _, price, m in items if m == minor})
        printed = sum(max(page.times_on(i, s) for s in spellings) for i in range(len(page.lines)))
        judged = judged and printed > 0
        fires = fires or 0 < printed < count
    return Answer(fires, judged)


def item_line_unmatched(receipt: Receipt, page: Page) -> Answer:
    fires, judged = False, True
    for item, price, _ in _priced(receipt):
        if item.name is None:
            fires = True
            continue
        on = [i for i in range(len(page.lines)) if page.times_on(i, price)]
        if not on or not page.prints_name(item.name):
            judged = False
        elif not any(page.names_near(i, item.name) for i in on):
            fires = True
    return Answer(fires, judged)


def other_total_printed(receipt: Receipt, page: Page) -> Answer:
    amounts = {name: rules.amount_minor(getattr(receipt, name)) for name in rules.AMOUNT_FIELDS}
    total, cash = amounts["total"], amounts["cash"]
    if total is None:
        return Answer(False, judged=False)
    if cash is None or abs(cash) < abs(total):  # cash that does not pay the total explains nothing
        amounts["cash"] = amounts["change"] = None
    printed = page.total_amounts()
    stated = {abs(minor) for minor in amounts.values() if minor is not None}
    return Answer(bool(printed - stated), abs(total) in printed)


def charges_too_large(receipt: Receipt, page: Page) -> Answer:
    charges = [m for v in (receipt.tax, receipt.service_charge) if (m := rules.amount_minor(v))]
    if not charges:
        return Answer(False)
    base = rules.amount_minor(receipt.subtotal)
    if base is None:
        base = sum(minor for _, _, minor in _priced(receipt))
    return Answer(sum(abs(m) for m in charges) > MAX_CHARGES * abs(base))


def item_named_as_summary(receipt: Receipt, page: Page) -> Answer:
    names = [item.name for item in receipt.line_items if item.name is not None]
    return Answer(any(rules.label_kinds(name.casefold()) for name in names))


CANDIDATES: Final[Mapping[str, Callable[[Receipt, Page], Answer]]] = {
    f.__name__: f
    for f in (
        unpriced_item_no_subtotal,
        priced_items_miss_total,
        no_items,
        total_unconfirmed,
        price_reused,
        item_line_unmatched,
        other_total_printed,
        charges_too_large,
        item_named_as_summary,
    )
}
TEXT_CANDIDATES: Final = ("price_reused", "item_line_unmatched", "other_total_printed")
COMBINATIONS: Final[Mapping[str, tuple[str, ...]]] = {
    "as_requested": ("unpriced_item_no_subtotal", "price_reused", "item_line_unmatched"),
    "totals": (
        "priced_items_miss_total",
        "no_items",
        "other_total_printed",
        "charges_too_large",
        "item_named_as_summary",
    ),
    "all": tuple(CANDIDATES),
}
NAMES: Final = (*CANDIDATES, *COMBINATIONS)


def answers(receipt: Receipt, page: Page) -> dict[str, Answer]:
    """Every candidate's and combination's answer on one receipt."""
    out = {name: ask(receipt, page) for name, ask in CANDIDATES.items()}
    for name, parts in COMBINATIONS.items():
        out[name] = Answer(any(out[p].fires for p in parts), all(out[p].judged for p in parts))
    return out


# --- counting ------------------------------------------------------------------------------------

# Each view: the text and grounding the verdict and the candidates read, and which predictions are
# its base (accepted, accepted but for `grounded`, or all).
TEXTS: Final = ("exact", "tolerant", "printed")
VIEWS: Final[Mapping[str, tuple[str, str]]] = {
    "as_deployed": ("exact", "accepted"),
    "ocr_tolerant": ("tolerant", "accepted"),
    "ignoring_grounding": ("exact", "ignoring_grounding"),
    "as_deployed_all": ("exact", "all"),
    "ocr_tolerant_all": ("tolerant", "all"),
    "printed_lines": ("printed", "accepted"),
    "printed_lines_all": ("printed", "all"),
}
BASE_COUNTS: Final = ("base", "base_fully_correct", "base_error", "base_wrong_total")
COUNTS: Final = (
    "newly_reviewed",
    "false_reviews",
    "catches",
    "catches_wrong_total",
    "not_judged",
)


def _in_base(verdict: rules.Verdict, receipt: Receipt, base: str) -> bool:
    if base != "ignoring_grounding":
        return base == "all" or verdict.decision == "accepted"
    failed = {r.rule for r in verdict.rules if r.status == "fail"}
    return receipt.total is not None and not failed - grounding.GROUNDING_RULES


def document(
    sample_id: str, truth: Receipt, predicted: Receipt, text: str, printed: str, mode: str
) -> dict[str, Any]:
    """One prediction: whether it is right, which views' bases it is in, and which candidates
    fire. Names of rules and candidates only, never a value from the document."""
    found = grounding.verdicts(predicted, text, mode)
    found["printed"] = grounding.verdicts(predicted, printed, mode)["exact"]
    pages = {
        "exact": Page(grounding_text(text, mode), False),
        "tolerant": Page(grounding_text(text, mode), True),
        "printed": Page(grounding_text(printed, mode), False),
    }
    out: dict[str, Any] = {
        "sample_id": sample_id,
        "fully_correct": score_document(sample_id, truth, predicted).fully_correct,
        "wrong_total": amount_form(predicted.total) != amount_form(truth.total),
        "in_base": {view: _in_base(found[t], predicted, base) for view, (t, base) in VIEWS.items()},
    }
    for t in TEXTS:
        asked = answers(predicted, pages[t])
        out[t] = {
            "failed_rules": sorted({r.rule for r in found[t].rules if r.status == "fail"}),
            "fires": [name for name in CANDIDATES if asked[name].fires],
            "not_judged": [name for name in CANDIDATES if not asked[name].judged],
        }
    return out


def _count(docs: Sequence[Mapping[str, Any]], view: str) -> dict[str, Any]:
    g = VIEWS[view][0]
    base = [d for d in docs if d["in_base"][view]]
    out: dict[str, Any] = {
        "base": len(base),
        "base_fully_correct": sum(d["fully_correct"] for d in base),
        "base_error": sum(not d["fully_correct"] for d in base),
        "base_wrong_total": sum(d["wrong_total"] for d in base),
        "candidates": {},
    }
    for name in NAMES:
        parts = set(COMBINATIONS.get(name, (name,)))
        newly = [d for d in base if parts & set(d[g]["fires"])]
        out["candidates"][name] = {
            "newly_reviewed": len(newly),
            "false_reviews": sum(d["fully_correct"] for d in newly),
            "catches": sum(not d["fully_correct"] for d in newly),
            "catches_wrong_total": sum(d["wrong_total"] for d in newly),
            "not_judged": sum(bool(parts & set(d[g]["not_judged"])) for d in base),
        }
    return out


def _spread(repeats: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Every count's spread over the repeats (max minus min); the counts are in the repeats."""

    def spread(values: Sequence[int]) -> int:
        return max(values) - min(values)

    return {
        view: {
            **{k: spread([r["views"][view][k] for r in repeats]) for k in BASE_COUNTS},
            "candidates": {
                name: {
                    k: spread([r["views"][view]["candidates"][name][k] for r in repeats])
                    for k in COUNTS
                }
                for name in NAMES
            },
        }
        for view in VIEWS
    }


def labels_block(truth: Mapping[str, Receipt], printed: Mapping[str, str]) -> dict[str, Any]:
    """The rules and the candidates on the labels as if they were perfect predictions."""
    docs = [document(sid, truth[sid], truth[sid], "", printed[sid], "hybrid") for sid in truth]
    views = ("printed_lines", "printed_lines_all")
    return {
        "views": {view: _count(docs, view) for view in views},
        "documents": [
            {"sample_id": d["sample_id"], "accepted": d["in_base"][views[0]], **d["printed"]}
            for d in docs
        ],
    }


def truths(record: Mapping[str, Any]) -> dict[str, Receipt]:
    where = f"{record.get('run_id')}, "
    return {
        s["id"]: grounding._receipt_of(s["truth"], f"{where}{s['id']}: the truth")
        for s in record["samples"]
    }


def check_record(record: Mapping[str, Any]) -> str:
    """`grounding.check_record`'s refusals, and any record beyond the dev selection sample."""
    run_id = record.get("run_id")
    mode = grounding.check_record(record)
    config = record["configuration"]
    outside = {s["id"] for s in record["samples"]} - set(dev_sample_ids(DEV_IDS))
    if config.get("split") != "dev" or outside:
        raise GroundingRefused(
            f"{run_id}: split {config.get('split')!r} with {len(outside)} sample(s) outside the"
            " 30-document dev selection sample: this reads that sample only"
        )
    if image_source_of(record) not in (None, IMAGE_SOURCE_FILE):
        raise GroundingRefused(f"{run_id}: its images were not the dataset's files")
    return mode


def body(record: Mapping[str, Any], texts: Texts, printed: Mapping[str, str]) -> dict[str, Any]:
    """The counts of one record, which `--verify` recomputes."""
    run_id = record.get("run_id")
    try:
        mode = check_record(record)
        if texts.missing:
            raise GroundingRefused(f"{run_id}: {len(texts.missing)} sample(s) have no cached text")
        truth = truths(record)
        repeats = []
        for rep in record["repeats"]:
            docs, failed = [], []
            for p in sorted(rep["predictions"], key=lambda p: str(p["sample_id"])):
                sid = p["sample_id"]
                if p["receipt"] is None:
                    failed.append(sid)
                    continue
                receipt = grounding._receipt_of(p["receipt"], f"{run_id}, {sid}: the prediction")
                text = texts.by_sample[sid].text
                docs.append(document(sid, truth[sid], receipt, text, printed[sid], mode))
            repeats.append(
                {
                    "repeat": rep["repeat"],
                    "docs_validated": len(docs),
                    "failed_predictions": failed,
                    "views": {view: _count(docs, view) for view in VIEWS},
                    "documents": docs,
                }
            )
    except (KeyError, TypeError, AttributeError) as exc:
        # Only the error's class: a malformed record's own text is never quoted.
        raise GroundingRefused(f"{run_id}: malformed record ({type(exc).__name__})") from exc
    if not repeats:
        raise GroundingRefused(f"{run_id}: no repeats")
    return {"spread": _spread(repeats), "repeats": repeats}


# --- the report ----------------------------------------------------------------------------------


def versions() -> dict[str, Any]:
    out = grounding.versions()
    out.pop("classes_version")
    out["rules_source_sha256"] = grounding.rules_source_sha256(SOURCES)
    return out


def _source(
    record: Mapping[str, Any], path: Path, texts: Texts, printed: Mapping[str, str]
) -> dict[str, Any]:
    """One record's part of the report."""
    config = record["configuration"]
    keys = ("name", "model_requested", "model_digest_requested", "input_mode", "split")
    return {
        "run_id": record["run_id"],
        "path": grounding.relative(path),
        "sha256": grounding._sha256(path.read_bytes()),
        "configuration": {k: config.get(k) for k in (*keys, "dataset_revision")},
        "text": {
            "selected_by": texts.selected_by,
            "parser_versions": sorted(
                {v for t in texts.by_sample.values() for v in t.parser_versions}
            ),
            "sha256": {sid: t.sha256 for sid, t in sorted(texts.by_sample.items())},
        },
        **body(record, texts, printed),
    }


def measured(paths: Sequence[Path], directory: Path, parser_version: str | None) -> dict[str, Any]:
    """Everything the report measures, which `--verify` recomputes. Every record is checked before
    any text or label is read."""
    records = [grounding._load(path) for path in paths]
    for record in records:
        check_record(record)
    if not records or len({r["run_id"] for r in records}) != len(records):
        raise GroundingRefused("no record, or one given twice")
    truth = truths(records[0])
    for record in records:
        if truths(record) != truth:
            raise GroundingRefused(f"{record['run_id']}: other samples or labels than the first's")
    printed = load_printed_lines(truth)
    return {
        "purpose": FIXTURE_PURPOSE if any(map(is_fixture, records)) else PURPOSE,
        "versions": versions(),
        "parser_version_chosen": parser_version,
        "labels_audited": False,
        "max_charges": str(MAX_CHARGES),
        "combinations": {name: list(parts) for name, parts in COMBINATIONS.items()},
        "printed_lines_sha256": {
            sid: grounding._sha256(text.encode("utf-8")) for sid, text in sorted(printed.items())
        },
        "labels": labels_block(truth, printed),
        "sources": [
            _source(record, path, grounding.texts_for(record, directory, parser_version), printed)
            for record, path in zip(records, paths, strict=True)
        ],
    }


def build_report(
    paths: Sequence[Path],
    directory: Path,
    parser_version: str | None,
    *,
    now: datetime | None = None,
    git: GitState = git_snapshot,
) -> dict[str, Any]:
    found = measured(paths, directory, parser_version)
    sha, dirty, tree = unpack_git(git())
    if sha == "unknown":
        raise GroundingRefused("git could not name the commit: a report must carry its SHA")
    started = now or datetime.now(UTC)
    stamp = f"{started:%Y%m%d-%H%M%S}-{started.microsecond // 1000:03d}-{secrets.token_hex(2)}"
    return {
        "record_format": RECORD_FORMAT,
        "run_id": f"{RUN_PREFIX}{stamp}",
        "date": started.isoformat(),
        "pipeline_sha": sha,
        "working_tree_dirty": dirty,
        "working_tree": tree,
        **found,
    }


def verify(report: Mapping[str, Any], directory: Path) -> list[str]:
    """Recompute what the report measures from its records, texts and labels; what differs."""
    if report.get("record_format") != RECORD_FORMAT:
        raise GroundingRefused(f"not a {RECORD_FORMAT} report")
    if report["versions"] != versions():
        raise GroundingRefused(f"{report['run_id']}: made by other source than this tree's")
    paths = []
    for source in report["sources"]:
        if source["path"] is None:
            raise GroundingRefused(f"{source['run_id']}: the report names no source path")
        paths.append(REPO_ROOT / source["path"])
        if grounding._sha256(paths[-1].read_bytes()) != source["sha256"]:
            raise GroundingRefused(f"{source['run_id']}: the record differs from the one used")
    # As JSON, so a tuple and a list compare equal.
    found = json.loads(json.dumps(measured(paths, directory, report["parser_version_chosen"])))
    return [key for key in found if found[key] != report.get(key)]


def _candidate_text(counts: Mapping[str, Any]) -> str:
    """How many a candidate newly reviews, split by whether the prediction is right."""
    unjudged = f", not judged {counts['not_judged']}" if counts["not_judged"] else ""
    if not counts["newly_reviewed"]:
        return f"0{unjudged}"
    return (
        f"{counts['newly_reviewed']} ({counts['false_reviews']} false, {counts['catches']} with an"
        f" error, {counts['catches_wrong_total']} a wrong total){unjudged}"
    )


def _view_lines(view: str, per_repeat: Sequence[Mapping[str, Any]]) -> list[str]:
    """One view's counts; the repeats are listed apart only where they differ."""
    base = [
        f"{r['base']} ({r['base_fully_correct']} fully correct, {r['base_error']} with an error,"
        f" {r['base_wrong_total']} a wrong total)"
        for r in per_repeat
    ]
    lines = [f"  {view}: {' / '.join(dict.fromkeys(base))}"]
    for name in NAMES:
        found = [_candidate_text(r["candidates"][name]) for r in per_repeat]
        lines.append(f"    {name}: {found[0] if len(set(found)) == 1 else ' / '.join(found)}")
    return lines


def summary_lines(report: Mapping[str, Any]) -> list[str]:
    v = report["versions"]
    dirty = ", working tree dirty" if report["working_tree"]["dirty"] is not False else ""
    lines = [
        f"{report['run_id']} ({v['rules_version']}, {v['metric_version']}; commit"
        f" {report['pipeline_sha']}{dirty}); dev, in-sample, labels unaudited; per repeat",
        "the labels as perfect predictions:",
    ]
    for view, counts in report["labels"]["views"].items():
        lines += _view_lines(view, [counts])
    for source in report["sources"]:
        c = source["configuration"]
        lines.append(f"{source['run_id']} ({c['model_requested']}, {c['input_mode']}):")
        for view in VIEWS:
            lines += _view_lines(view, [r["views"][view] for r in source["repeats"]])
    return lines


def _cli(args: argparse.Namespace) -> int:
    directory = Path(args.parse_cache) if args.parse_cache else adapters.PARSE_CACHE_DIR
    try:
        if args.verify:
            if args.records or args.parser_version:
                raise GroundingRefused("--verify takes the records and parser the report names")
            report = json.loads(Path(args.verify).read_text(encoding="utf-8"))
            differ = verify(report, directory)
            result = f"DIFFERS ({', '.join(differ)})" if differ else "equals the report"
            print(f"{report['run_id']}: re-run {result}")
            return 1 if differ else 0
        if not args.records:
            raise GroundingRefused("give RECORD... (or --verify REPORT)")
        report = build_report([Path(r) for r in args.records], directory, args.parser_version)
        written = grounding.write_report(report, Path(args.out_dir))
        print(f"wrote {grounding.relative(written) or written}")
        print("\n".join(summary_lines(report)))
    except (GroundingRefused, OSError) as exc:
        print(f"rule-candidates: refused: {exc}", file=sys.stderr)
        return 2
    return 0


def add_command(sub: Any) -> None:
    """Register `rule-candidates` on the CLI's subparsers."""
    cmd = sub.add_parser(
        "rule-candidates",
        help="what stricter rules would newly review, on dev records (docs/evals/running.md)",
    )
    cmd.add_argument("records", nargs="*", help="image-first or hybrid dev eval-*.json records")
    cmd.add_argument("--out-dir", default=str(RUNS_DIR))
    cmd.add_argument(
        "--parse-cache", help="the parse cache folder (default evals/data/cord-v2/parsed)"
    )
    cmd.add_argument("--parser-version", help="use only this parser version's cached texts")
    cmd.add_argument("--verify", metavar="REPORT", help="re-run a report and compare")
    cmd.set_defaults(func=_cli)
