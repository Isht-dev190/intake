"""Grounding report (follow-ups 353, 500, 480 and 481): how much of the review rate on CORD photos
comes from values the model got right that exact grounding can't find in the OCR text.

`python -m intake_evals grounding-report RECORD.json` reads an Eval 0 record of an image-first or
hybrid run, takes each prediction, its CORD truth (both from the record) and the sample's parsed
text from the local parse cache (`adapters.PARSE_CACHE_DIR`, gitignored), and runs the validate
stage's own verdict function on it twice (`validate.verdict_of`, as `validate.ValidateStage` calls
it for an image upload: no layout, the text cut by `validate.grounding_text`):

- `exact`: `ocr_image=False`, as deployed (`INTAKE_VALIDATE_OCR_TOLERANCE` off, D36);
- `tolerant`: `ocr_image=validate.ocr_tolerant("image/png", mode)`, as that setting would run it.
  `rules.check` then also reads the text through `rules.markdown_plain` (Docling's `\\_` and
  `&amp;`-style escapes undone), so a change between the two is OCR tolerance or that unescape, not
  OCR tolerance alone (a label written `TOTAL\\_12.500` is a label only in the exact reading).

Follow-up 481: no eval record measures `ocr_image`; this report is that measurement for the
tolerance's first values (follow-up 480), on predictions already recorded.

No model call, no stack, no LLM judge: every count is a pure function of the record, the texts
and this code, so `--verify REPORT` re-runs it and compares.

Each metric-v1 scalar field (`metrics.SCALAR_FIELDS`) of each prediction gets one class (`CLASSES`):
correct or wrong, and trusted, `ungrounded` (it failed `grounded`: not found in the text) or
`other_rule` (found, but in another failed rule: an arithmetic rule, `near_label`,
`amount_readable`...), or `absent` (no prediction value, by metric-v1's normal form); the failed
rules that hit each field are listed with it. Correct is metric-v1's: the normal forms of the value
and the label are equal (`metrics.field_status`); a value the label lacks is wrong. Per document:
the decision and the failed rules under each grounding, whether it was accepted holding a wrong
scalar value or while not fully correct (metric-v1, so line items count), and whether it went to
review although fully correct (`review_fully_correct`, the false-review count). Line items are not
classified one by one.
Follow-up 400: the `other_rule` fields are split by the rule that failed them
(`other_rule_by_rule`: per grounding, for correct and for wrong values, per rule the fields it
failed and the fields it alone failed; a field failing two rules counts under each, and one
untrusted without a failed rule counts under `NO_FAILED_RULE`), and the line items failing
`line_amount` are counted as exact (the item equals a CORD item on name, quantity, unit price and
price, metric-v1's `items_exact` matching, one to one in item order) or not
(`line_amount_items`). Format `grounding-report-v2` adds both. A `grounding-report-v1` report's
summary still reads (`summary_lines` prints what it holds), but `--verify` refuses it, as it refuses
any report made from other source than this tree's (`RULES_SOURCES`, this module included).
A prediction with no receipt (a failed call) is counted and not validated. Counts are per repeat,
with min, max, mean and spread (max minus min) across the repeats.

The text: when the record names the parsed_text sha256 it sent per sample (text and hybrid modes,
in its notes), the report uses the cache entry with exactly those bytes, and a sample without one
is listed as missing and left out (a partial report, refused unless `--allow-missing`: the record's
`complete` and `samples_left_out` say so). An image-first record read no text: the report uses the
cache's entries of one parser version (`--parser-version`, else the one this tree's parser makes,
else the only one cached), and says the model never saw it. Each text says whether its parser runs
this tree's `child.py` and text export (`adapters.child_source_digest`, `text_export_sha256`);
whether the running parser image is this tree's is not checked (no stack is read).

Refused (exit 2, `GroundingRefused`): a failure record or another record format, a malformed
record or prediction, an unreadable parse-cache entry (named, never quoted), a test fixture
written into docs/runs, another dataset than CORD v2 (the adversarial set included), an input mode
other than image-first or hybrid (tolerance never applies to text mode), a run on the dev holdout
(`sample_set`, docs/evals/dev-holdout.md; `rule-candidates` refuses one too), a record of another
metric, normalisation or schema version than the code's (`harness.version_differences`), a record
that states a rules version other than the code's, and, for `--verify`, a report of another rules
version, rules source (`RULES_SOURCES`, this module included) or classification version, or
one asked for with `--parser-version` (the report names its own).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from fractions import Fraction
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError

from intake_api import rules
from intake_api.validate import grounding_text, ocr_tolerant, verdict_of
from intake_evals import adapters
from intake_evals.harness import (
    FIXTURE_PURPOSE,
    REPO_ROOT,
    RUNS_DIR,
    GitState,
    UnknownVersion,
    git_snapshot,
    is_adversarial,
    is_fixture,
    load_record,
    schema_sha256,
    unpack_git,
    version_differences,
)
from intake_evals.metrics import (
    METRIC_VERSION,
    SCALAR_FIELDS,
    FieldStatus,
    field_status,
    item_exact,
)
from intake_evals.metrics import score_document as metric_score
from intake_evals.normalise import NORMALISATION_VERSION, amount_form
from intake_schemas.receipt import SCHEMA_VERSION, Receipt

# v2 (follow-up 400): `other_rule_by_rule` and `line_amount_items` per document, repeat and
# summary. A v1 report's summary still prints; `--verify` refuses it (made from other source).
RECORD_FORMAT: Final = "grounding-report-v2"
OLDER_FORMATS: Final = ("grounding-report-v1",)
# An `other_rule` field untrusted by the verdict with no failed rule naming it.
NO_FAILED_RULE: Final = "(no failed rule)"
SIDES: Final = ("correct", "wrong")
ITEM_SIDES: Final = ("exact", "not_exact")
_ITEM_INDEX: Final = re.compile(r"line_items\[(\d+)\]\.")
RUN_PREFIX: Final = "grounding-report-"
# The classification below; a change to what a class means bumps it.
CLASSES_VERSION: Final = "grounding-classes-v2"
CLASSES: Final = (
    "correct_trusted",
    "correct_ungrounded",
    "correct_other_rule",
    "wrong_trusted",
    "wrong_ungrounded",
    "wrong_other_rule",
    "absent",
)
# Failing one of these: the value is not in the text (as grounding reads it). `grounded_visibly`
# never runs without a layout, so never on an image; listed so a PDF rule is never "other".
GROUNDING_RULES: Final = frozenset({"grounded", "grounded_visibly"})
GROUNDINGS: Final = ("exact", "tolerant")
# The record's input mode -> the extraction's input mode the validate stage reads.
MODES: Final[Mapping[str, str]] = {"image-first": "image", "hybrid": "hybrid"}
CONTENT_TYPE: Final = "image/png"  # every CORD v2 image, as the importer files it
DATASET: Final = "cord-v2"
# The code a verdict depends on beyond the versions the records name: hashed whole.
RULES_SOURCES: Final = (
    "intake_api.rules",
    "intake_api.validate",
    "intake_schemas.receipt",
    "intake_evals.grounding",
)
_TEXT_NOTE: Final = "parsed_text sha256 by sample: "
PREDATES_PROVENANCE: Final = (
    "none: the record predates the call-provenance marker (follow-up 87), so unknown, not live"
)
# Per-document counts summarised per repeat, per grounding.
DOC_COUNTS: Final = (
    "accepted",
    "needs_review",
    "accepted_with_wrong_scalar",
    "accepted_not_fully_correct",
    "review_fully_correct",
    "review_no_wrong_scalar",
    "values_ocr_tolerant",
    "item_values_trusted",
    "item_values_untrusted",
)
FLIPS: Final = (
    "review_to_accepted",
    "review_to_accepted_with_wrong_scalar",
    "review_to_accepted_not_fully_correct",
    "accepted_to_review",
)


class GroundingRefused(ValueError):
    """The record can't be reported on by this code, or the report can't be reproduced."""


@dataclass(frozen=True)
class Text:
    """One sample's parsed text as the report grounds against it."""

    sample_id: str
    text: str
    sha256: str
    # Every cached parser version whose entry holds exactly these bytes, sorted.
    parser_versions: tuple[str, ...]
    # Whether one of those entries came from a parser running this tree's child.py and text export.
    matches_checkout: bool


@dataclass(frozen=True)
class Texts:
    by_sample: Mapping[str, Text]
    missing: tuple[str, ...]
    # "record": the record names each text's sha256; "parser version": chosen by parser version.
    selected_by: str
    parser_version: str | None = None  # the version chosen, when selected by version
    other_format_entries: int = 0
    notes: tuple[str, ...] = field(default_factory=tuple)


def rules_source_sha256(sources: Sequence[str] = RULES_SOURCES) -> str:
    """sha256 over the rules' source modules, in order (as `adapters.text_export_sha256`)."""
    digest = hashlib.sha256()
    for name in sources:
        spec = find_spec(name)
        if spec is None or spec.origin is None:
            raise GroundingRefused(f"rules source {name} not found")
        data = Path(spec.origin).read_bytes().replace(b"\r\n", b"\n")
        digest.update(f"{name}:{len(data)}:".encode())
        digest.update(data)
    return digest.hexdigest()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def record_text_hashes(record: Mapping[str, Any]) -> dict[str, str] | None:
    """The parsed_text sha256 per sample the record's run sent (its notes), or None."""
    notes = str(record["configuration"].get("notes") or "")
    at = notes.find(_TEXT_NOTE)
    if at < 0:
        return None
    try:
        found, _ = json.JSONDecoder().raw_decode(notes, at + len(_TEXT_NOTE))
    except json.JSONDecodeError as exc:
        raise GroundingRefused(f"{record['run_id']}: its parsed_text hashes don't read") from exc
    if not isinstance(found, dict):
        raise GroundingRefused(f"{record['run_id']}: its parsed_text hashes are not a mapping")
    return {str(k): str(v) for k, v in found.items()}


# --- the record ----------------------------------------------------------------------------------


def check_record(record: Mapping[str, Any]) -> str:
    """Refuse a record this code can't report on; the validate stage's input mode otherwise."""
    run_id = record.get("run_id")
    config = record["configuration"]
    if is_adversarial(record) or config.get("dataset") != DATASET:
        raise GroundingRefused(f"{run_id}: dataset {config.get('dataset')!r}, not {DATASET}")
    mode = MODES.get(str(config.get("input_mode")))
    if mode is None:
        raise GroundingRefused(
            f"{run_id}: input mode {config.get('input_mode')!r}: OCR tolerance applies to image"
            " and hybrid modes only (validate.ocr_tolerant)"
        )
    if config.get("sample_set") is not None:
        raise GroundingRefused(
            f"{run_id}: a run on sample set {config['sample_set']!r}, which a report would not"
            " say: none is made on it"
        )
    try:
        differences = version_differences(record)
    except UnknownVersion as exc:
        raise GroundingRefused(str(exc)) from exc
    if differences:
        raise GroundingRefused(f"{run_id}: recorded under {'; '.join(differences)}")
    stated = config.get("rules_version")
    if stated is not None and stated != rules.RULES_VERSION:
        raise GroundingRefused(
            f"{run_id}: rules version {stated!r}, the code's is {rules.RULES_VERSION}"
        )
    if not ocr_tolerant(CONTENT_TYPE, mode):  # the validate stage's own rule, checked
        raise GroundingRefused(f"{run_id}: validate would not ground {mode} mode with tolerance")
    return mode


# --- texts ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    parser_version: str
    text_export: str
    text: str
    sha256: str


def _entries(directory: Path, sample_id: str, image_sha256: str | None) -> tuple[list[_Entry], int]:
    """The sample's valid cache entries (of the pinned image) and the count of other formats."""
    found: list[_Entry] = []
    other = 0
    if image_sha256 is None or not directory.is_dir():
        return found, other
    for path in sorted(directory.glob(f"{sample_id}.*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise TypeError("not an object")
            if data.pop("format", None) != adapters.CACHE_FORMAT:
                other += 1
                continue
            entry = adapters.ParsedText(**data)
            text_sha = _sha256(str(entry.text).encode("utf-8"))
        except (ValueError, TypeError) as exc:  # bad JSON or UTF-8, missing or unknown fields
            # The error is not quoted: it can hold the entry's text.
            raise GroundingRefused(f"{path.name}: not a readable parse-cache entry") from exc
        if entry.sample_id != sample_id or entry.image_sha256 != image_sha256:
            continue  # another image (a prefix collision, or bytes off the pinned list)
        if not isinstance(entry.text, str) or text_sha != entry.artefact_sha256:
            raise GroundingRefused(f"{path.name}: text does not match its artefact hash")
        found.append(
            _Entry(entry.parser_version, entry.text_export, entry.text, entry.artefact_sha256)
        )
    return found, other


def _image_hashes() -> dict[str, str]:
    try:
        return adapters.load_public_image_hashes()
    except (SystemExit, OSError, ValueError) as exc:  # it exits on a list for another revision
        raise GroundingRefused(f"the committed image list does not read: {exc}") from exc


def checkout() -> tuple[str, str]:
    """This tree's `child.py` digest and text-export sha256, as the parse cache keys them."""
    try:
        return adapters.child_source_digest(), adapters.text_export_sha256()
    except adapters.ParseCacheError as exc:
        raise GroundingRefused(str(exc)) from exc


def _current(entry: _Entry, child_source: str, text_export: str) -> bool:
    return (
        adapters.producer_source_digest(entry.parser_version) == child_source
        and entry.text_export == text_export
    )


def _text(sample_id: str, entries: Sequence[_Entry], child_source: str, export: str) -> Text:
    """Entries holding one text's bytes, as one `Text`."""
    return Text(
        sample_id,
        entries[0].text,
        entries[0].sha256,
        tuple(sorted({e.parser_version for e in entries})),
        any(_current(e, child_source, export) for e in entries),
    )


def load_texts(
    sample_ids: Sequence[str],
    *,
    wanted: Mapping[str, str] | None,
    directory: Path = adapters.PARSE_CACHE_DIR,
    parser_version: str | None = None,
    image_hashes: Mapping[str, str] | None = None,
    child_source: str | None = None,
    text_export: str | None = None,
) -> Texts:
    """Each sample's text from the parse cache. `wanted`: the sha256 per sample the record names
    (the exact bytes are required); None: pick one parser version for every sample."""
    hashes = image_hashes if image_hashes is not None else _image_hashes()
    source, export = checkout() if child_source is None or text_export is None else ("", "")
    source = child_source if child_source is not None else source
    export = text_export if text_export is not None else export
    per_sample: dict[str, list[_Entry]] = {}
    other = 0
    for sid in sample_ids:
        entries, skipped = _entries(directory, sid, hashes.get(sid))
        other += skipped
        if parser_version is not None:
            entries = [e for e in entries if e.parser_version == parser_version]
        per_sample[sid] = entries
    by_sample: dict[str, Text] = {}
    if wanted is not None:
        for sid, entries in per_sample.items():
            same = [e for e in entries if e.sha256 == wanted.get(sid)]
            if same:
                by_sample[sid] = _text(sid, same, source, export)
        missing = tuple(sid for sid in sample_ids if sid not in by_sample)
        return Texts(by_sample, missing, "record", parser_version, other)
    chosen = parser_version
    if chosen is None:
        versions = sorted({e.parser_version for es in per_sample.values() for e in es})
        current = sorted(
            {
                e.parser_version
                for es in per_sample.values()
                for e in es
                if _current(e, source, export)
            }
        )
        if len(current) == 1:
            chosen = current[0]
        elif len(versions) == 1:
            chosen = versions[0]
        elif versions:
            raise GroundingRefused(
                f"the parse cache holds {len(versions)} parser versions for these samples"
                f" ({', '.join(versions)}): pass --parser-version"
            )
    for sid, entries in per_sample.items():
        mine = [e for e in entries if e.parser_version == chosen]
        texts = sorted({e.sha256 for e in mine})
        if len(texts) > 1:
            raise GroundingRefused(f"{sid}: {len(texts)} different texts cached for {chosen}")
        if mine:
            by_sample[sid] = _text(sid, mine, source, export)
    missing = tuple(sid for sid in sample_ids if sid not in by_sample)
    return Texts(by_sample, missing, "parser version", chosen, other)


# --- classifying ---------------------------------------------------------------------------------


def field_failures(verdict: rules.Verdict) -> dict[str, list[str]]:
    """Each field path's failed rules, sorted: why `rules.check` made it untrusted."""
    hit: dict[str, set[str]] = {}
    for r in verdict.rules:
        if r.status == "fail":
            for path in r.fields:
                hit.setdefault(path, set()).add(r.rule)
    return {path: sorted(found) for path, found in sorted(hit.items())}


def classify(
    truth: Receipt, predicted: Receipt, verdict: rules.Verdict
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Each scalar field's class (`CLASSES`) under one verdict, and the failed rules of the
    scalar fields that have any."""
    failures = field_failures(verdict)
    out: dict[str, str] = {}
    for name in SCALAR_FIELDS:
        value = amount_form(getattr(predicted, name))
        if value is None:
            out[name] = "absent"
            continue
        status = field_status(amount_form(getattr(truth, name)), value)
        right = "correct" if status is FieldStatus.CORRECT else "wrong"
        failed = set(failures.get(name, ()))
        if verdict.fields.get(name) == "trusted" and not failed:
            trust = "trusted"
        elif failed & GROUNDING_RULES:
            trust = "ungrounded"
        else:
            trust = "other_rule"
        out[name] = f"{right}_{trust}"
    return out, {name: failures[name] for name in SCALAR_FIELDS if name in failures}


def _ocr_tolerant_values(verdict: rules.Verdict) -> int:
    return sum(1 for r in verdict.rules if r.rule == "grounded" and r.detail == rules.OCR_TOLERANT)


def _item_values(verdict: rules.Verdict, state: str) -> int:
    return sum(
        1
        for path, s in verdict.fields.items()
        # The item's own values only: add-ons (receipt-v3) are not in this report's classes.
        if path.startswith("line_items[") and ".add_ons[" not in path and s == state
    )


def other_rule_by_rule(
    classes: Mapping[str, str], field_rules: Mapping[str, Sequence[str]]
) -> dict[str, dict[str, dict[str, int]]]:
    """The `other_rule` fields by the rule that failed them, for correct and for wrong values:
    per rule, `fields` (fields it failed) and `sole` (fields no other rule failed). A field
    failing two rules counts under each; one with no failed rule under `NO_FAILED_RULE`."""
    out: dict[str, dict[str, dict[str, int]]] = {side: {} for side in SIDES}
    for name, cls in classes.items():
        side, _, trust = cls.partition("_")
        if trust != "other_rule":
            continue
        failed = list(field_rules.get(name, ())) or [NO_FAILED_RULE]
        for rule in failed:
            slot = out[side].setdefault(rule, {"fields": 0, "sole": 0})
            slot["fields"] += 1
            slot["sole"] += len(failed) == 1
    return {side: dict(sorted(by_rule.items())) for side, by_rule in out.items()}


def line_amount_items(truth: Receipt, predicted: Receipt, verdict: rules.Verdict) -> dict[str, int]:
    """The predicted line items failing `line_amount`, as exact (equal to a CORD item on every
    field by metric-v1's normal forms, `metrics.item_exact`) or not. Each CORD item matches one
    predicted item at most, taken in the prediction's item order: as many items match as
    metric-v1's `items_exact` counts, and of two predicted copies of one CORD item, the first is
    the exact one."""
    failing: set[int] = set()
    for r in verdict.rules:
        if r.rule == "line_amount" and r.status == "fail":
            for path in r.fields:
                found = _ITEM_INDEX.match(path)
                if found:
                    failing.add(int(found.group(1)))
    available = Counter(item_exact(t) for t in truth.line_items)
    out = dict.fromkeys(ITEM_SIDES, 0)
    for i, item in enumerate(predicted.line_items):
        key = item_exact(item)
        exact = available[key] > 0
        if exact:
            available[key] -= 1
        if i in failing:
            out["exact" if exact else "not_exact"] += 1
    return out


def verdicts(receipt: Receipt, text: str, mode: str) -> dict[str, rules.Verdict]:
    """The validate stage's verdict for a PNG upload extracted in `mode`, with
    `INTAKE_VALIDATE_OCR_TOLERANCE` off and on: `ValidateStage` calls `verdict_of` with the text
    cut by `grounding_text`, no layout (not a PDF) and `ocr_image` = the setting and
    `ocr_tolerant(content_type, mode)`."""
    grounded_in = grounding_text(text, mode)
    return {
        "exact": verdict_of(receipt, grounded_in, None, ocr_image=False),
        "tolerant": verdict_of(
            receipt, grounded_in, None, ocr_image=ocr_tolerant(CONTENT_TYPE, mode)
        ),
    }


def document(
    sample_id: str, truth: Receipt, predicted: Receipt, text: str, mode: str
) -> dict[str, Any]:
    """One prediction's classes and decisions under both groundings."""
    fully_correct = metric_score(sample_id, truth, predicted).fully_correct
    out: dict[str, Any] = {"sample_id": sample_id, "fully_correct": fully_correct}
    for name, verdict in verdicts(predicted, text, mode).items():
        classes, field_rules = classify(truth, predicted, verdict)
        wrong = any(c.startswith("wrong_") for c in classes.values())
        accepted = verdict.decision == "accepted"
        out[name] = {
            "decision": verdict.decision,
            "fields": classes,
            "field_rules": field_rules,
            "failed_rules": sorted({r.rule for r in verdict.rules if r.status == "fail"}),
            "accepted": accepted,
            "needs_review": not accepted,
            "accepted_with_wrong_scalar": accepted and wrong,
            "accepted_not_fully_correct": accepted and not fully_correct,
            "review_fully_correct": not accepted and fully_correct,
            "review_no_wrong_scalar": not accepted and not wrong,
            "values_ocr_tolerant": _ocr_tolerant_values(verdict),
            # Line-item values by trust only: they are not classified by correctness.
            "item_values_trusted": _item_values(verdict, "trusted"),
            "item_values_untrusted": _item_values(verdict, "untrusted"),
            "other_rule_by_rule": other_rule_by_rule(classes, field_rules),
            "line_amount_items": line_amount_items(truth, predicted, verdict),
        }
    return out


def _sum_by_rule(
    found: Sequence[Mapping[str, Mapping[str, Mapping[str, int]]]],
) -> dict[str, dict[str, dict[str, int]]]:
    """`other_rule_by_rule` summed over documents (or anything of its shape)."""
    out: dict[str, dict[str, dict[str, int]]] = {}
    for side in SIDES:
        names = sorted({rule for f in found for rule in f[side]})
        out[side] = {
            rule: {
                k: sum(f[side][rule][k] for f in found if rule in f[side])
                for k in ("fields", "sole")
            }
            for rule in names
        }
    return out


def _repeat(
    rep: Mapping[str, Any], truth: Mapping[str, Receipt], texts: Texts, mode: str
) -> dict[str, Any]:
    docs: list[dict[str, Any]] = []
    failed: list[str] = []
    for p in sorted(rep["predictions"], key=lambda p: str(p["sample_id"])):
        sid = p["sample_id"]
        if sid not in truth:
            raise GroundingRefused(f"repeat {rep['repeat']}: {sid} is not one of the run's samples")
        if sid not in texts.by_sample:
            continue
        if p["receipt"] is None:
            failed.append(sid)
            continue
        receipt = _receipt_of(p["receipt"], f"repeat {rep['repeat']}, {sid}: the prediction")
        docs.append(document(sid, truth[sid], receipt, texts.by_sample[sid].text, mode))
    counts: dict[str, Any] = {}
    per_field: dict[str, Any] = {}
    for g in GROUNDINGS:
        per_field[g] = {
            name: {c: sum(d[g]["fields"][name] == c for d in docs) for c in CLASSES}
            for name in SCALAR_FIELDS
        }
        counts[g] = {
            **{c: sum(per_field[g][n][c] for n in SCALAR_FIELDS) for c in CLASSES},
            **{k: sum(int(d[g][k]) for d in docs) for k in DOC_COUNTS},
        }
    by_rule = {g: _sum_by_rule([d[g]["other_rule_by_rule"] for d in docs]) for g in GROUNDINGS}
    items = {
        g: {k: sum(d[g]["line_amount_items"][k] for d in docs) for k in ITEM_SIDES}
        for g in GROUNDINGS
    }
    failing = {
        g: {
            rule: sum(rule in d[g]["failed_rules"] for d in docs)
            for rule in sorted({r for d in docs for r in d[g]["failed_rules"]})
        }
        for g in GROUNDINGS
    }
    flips = {
        "review_to_accepted": sum(
            d["exact"]["needs_review"] and d["tolerant"]["accepted"] for d in docs
        ),
        "review_to_accepted_with_wrong_scalar": sum(
            d["exact"]["needs_review"] and d["tolerant"]["accepted_with_wrong_scalar"] for d in docs
        ),
        "review_to_accepted_not_fully_correct": sum(
            d["exact"]["needs_review"] and d["tolerant"]["accepted_not_fully_correct"] for d in docs
        ),
        "accepted_to_review": sum(
            d["exact"]["accepted"] and d["tolerant"]["needs_review"] for d in docs
        ),
    }
    return {
        "repeat": rep["repeat"],
        "docs_validated": len(docs),
        "failed_predictions": failed,
        "counts": counts,
        "flips": flips,
        "documents_failing_rule": failing,
        "other_rule_by_rule": by_rule,
        "line_amount_items": items,
        "per_field": per_field,
        "documents": docs,
    }


def _receipt_of(data: Any, where: str) -> Receipt:
    try:
        return Receipt.model_validate(data)
    except ValidationError as exc:
        errors = exc.error_count()
    # Raised outside the `except`: Pydantic's errors quote the input (receipt values).
    raise GroundingRefused(f"{where} does not match the receipt schema ({errors} errors)")


def _fraction(value: Fraction) -> dict[str, Any]:
    return {"num": value.numerator, "den": value.denominator, "value": float(value)}


def _stats(values: Sequence[int]) -> dict[str, Any]:
    """Per-repeat counts with their spread (max minus min) and exact mean."""
    return {
        "per_repeat": list(values),
        "mean": _fraction(Fraction(sum(values), len(values))),
        "min": min(values),
        "max": max(values),
        "spread": max(values) - min(values),
    }


def summarise(repeats: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    keys = (*CLASSES, *DOC_COUNTS)
    return {
        "repeats": len(repeats),
        "docs_validated": _stats([r["docs_validated"] for r in repeats]),
        "failed_predictions": _stats([len(r["failed_predictions"]) for r in repeats]),
        **{g: {k: _stats([r["counts"][g][k] for r in repeats]) for k in keys} for g in GROUNDINGS},
        "flips": {k: _stats([r["flips"][k] for r in repeats]) for k in FLIPS},
        # A rule a repeat never failed counts 0 there.
        "documents_failing_rule": {
            g: {
                rule: _stats([r["documents_failing_rule"][g].get(rule, 0) for r in repeats])
                for rule in sorted({k for r in repeats for k in r["documents_failing_rule"][g]})
            }
            for g in GROUNDINGS
        },
        # A rule a repeat never failed a field by counts 0 there.
        "other_rule_by_rule": {
            g: {
                side: {
                    rule: {
                        k: _stats(
                            [
                                r["other_rule_by_rule"][g][side].get(rule, {}).get(k, 0)
                                for r in repeats
                            ]
                        )
                        for k in ("fields", "sole")
                    }
                    for rule in sorted(
                        {name for r in repeats for name in r["other_rule_by_rule"][g][side]}
                    )
                }
                for side in SIDES
            }
            for g in GROUNDINGS
        },
        "line_amount_items": {
            g: {k: _stats([r["line_amount_items"][g][k] for r in repeats]) for k in ITEM_SIDES}
            for g in GROUNDINGS
        },
    }


def report_body(record: Mapping[str, Any], texts: Texts) -> dict[str, Any]:
    """The part of the report that `--verify` recomputes: per repeat and the summary."""
    run_id = record.get("run_id")
    try:
        mode = check_record(record)
        if not texts.by_sample:
            raise GroundingRefused(f"{run_id}: no parsed text for any of its samples")
        truth = {
            s["id"]: _receipt_of(s["truth"], f"{run_id}, {s['id']}: the truth")
            for s in record["samples"]
        }
        repeats = [_repeat(rep, truth, texts, mode) for rep in record["repeats"]]
    except (KeyError, TypeError, AttributeError) as exc:
        # Only the error's class: a malformed record's own text is never quoted.
        raise GroundingRefused(f"{run_id}: malformed record ({type(exc).__name__})") from exc
    if not repeats:
        raise GroundingRefused(f"{record['run_id']}: no repeats")
    return {"summary": summarise(repeats), "repeats": repeats}


# --- what the report can't know ------------------------------------------------------------------


def limits(record: Mapping[str, Any], texts: Texts) -> list[str]:
    config = record["configuration"]
    out = [
        "The predictions are the eval's: it sent each CORD PNG as stored, while the extract"
        " worker's image and hybrid modes send the parse stage's page images (follow-up 220), so a"
        " pipeline extraction of the same photo can differ.",
        "Correct is metric-v1's normal-form equality with the CORD label, not a reading of the"
        " photo; line items count only in the fully-correct document counts.",
        "The tolerant pass also reads the text through rules.markdown_plain (Docling's escapes"
        " undone), as rules.check does with ocr_image: a change between the passes is OCR"
        " tolerance or that unescape, not tolerance alone.",
    ]
    if config.get("labels_audited") is not True:
        out.append("Labels unaudited (ADR 0016's blind audit has not been done).")
    if texts.selected_by == "record":
        out.append(
            "Each text is byte-for-byte the parsed_text the record's run sent (its sha256 in the"
            " record's notes)."
        )
        named = config.get("parser_version")
        found = {v for t in texts.by_sample.values() for v in t.parser_versions}
        if named is not None and named not in found:
            out.append(
                f"The record's run read text from parser {named}; the same bytes are cached from"
                f" {', '.join(sorted(found))}."
            )
    else:
        out.append(
            f"The record names no parsed text (its model read none): the texts are the parse"
            f" cache's entries for parser {texts.parser_version}, which the run never read."
        )
    if texts.missing:
        out.append(
            f"{len(texts.missing)} sample(s) had no matching text in the parse cache and are"
            " left out of every count."
        )
    if all(t.matches_checkout for t in texts.by_sample.values()):
        out.append(
            "Every text came from a parser running this tree's child.py and text export; that the"
            " running parser image is this tree's is not checked (no stack is read)."
        )
    else:
        out.append(
            "Some texts came from a parser that does not run this tree's child.py or text export:"
            " the pipeline's parser today may make other text for those photos."
        )
    return out


# --- the record ----------------------------------------------------------------------------------


def new_run_id(started: datetime) -> str:
    return (
        f"{RUN_PREFIX}{started:%Y%m%d-%H%M%S}-{started.microsecond // 1000:03d}-"
        f"{secrets.token_hex(2)}"
    )


def relative(path: Path) -> str | None:
    """The path from the repo root, or None outside it (a local path is never recorded)."""
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return None


def versions() -> dict[str, Any]:
    return {
        "rules_version": rules.RULES_VERSION,
        "rules_source_sha256": rules_source_sha256(),
        "classes_version": CLASSES_VERSION,
        "metric_version": METRIC_VERSION,
        "normalisation_version": NORMALISATION_VERSION,
        "schema_version": SCHEMA_VERSION,
        "schema_sha256": schema_sha256(),
    }


def _text_block(record: Mapping[str, Any], texts: Texts, default_cache: bool) -> dict[str, Any]:
    wanted = record_text_hashes(record)
    source, export = checkout()
    return {
        "selected_by": texts.selected_by,
        "parser_version_chosen": texts.parser_version,
        "parse_cache_default": default_cache,
        "parse_cache_format": adapters.CACHE_FORMAT,
        "other_format_entries": texts.other_format_entries,
        "checkout_child_source": source,
        "checkout_text_export_sha256": export,
        "parser_versions": sorted({v for t in texts.by_sample.values() for v in t.parser_versions}),
        "all_match_checkout": all(t.matches_checkout for t in texts.by_sample.values()),
        "record_parser_version": record["configuration"].get("parser_version"),
        "samples": {
            sid: {
                "sha256": t.sha256,
                "parser_versions": list(t.parser_versions),
                "matches_checkout": t.matches_checkout,
                "same_as_record": None if wanted is None else wanted.get(sid) == t.sha256,
            }
            for sid, t in sorted(texts.by_sample.items())
        },
        "missing": list(texts.missing),
    }


def build_report(
    record_path: Path,
    texts: Texts,
    *,
    default_cache: bool = True,
    allow_missing: bool = False,
    now: datetime | None = None,
    git: GitState = git_snapshot,
) -> dict[str, Any]:
    """The complete report on the record at `record_path`."""
    raw = record_path.read_bytes()
    record = _load(record_path)
    body = report_body(record, texts)
    if texts.missing and not allow_missing:
        raise GroundingRefused(
            f"{record['run_id']}: {len(texts.missing)} sample(s) have no matching text in the"
            " parse cache; pass --allow-missing for a partial report"
        )
    sha, dirty, tree = unpack_git(git())
    if sha == "unknown":
        raise GroundingRefused("git could not name the commit: a report must carry its SHA")
    started = now or datetime.now(UTC)
    config = record["configuration"]
    fixture = is_fixture(record)
    return {
        "record_format": RECORD_FORMAT,
        "run_id": new_run_id(started),
        "date": started.isoformat(),
        "purpose": FIXTURE_PURPOSE
        if fixture
        else (
            "grounding report (follow-ups 353, 500): the validate rules on an Eval 0 record's"
            " predictions with and without OCR-tolerant grounding; no model call, no LLM judge;"
            " not an accuracy result"
        ),
        "pipeline_sha": sha,
        "working_tree_dirty": dirty,
        "working_tree": tree,
        "complete": not texts.missing,
        "samples_left_out": list(texts.missing),
        "versions": versions(),
        "source": {
            "run_id": record["run_id"],
            "path": relative(record_path),
            "sha256": _sha256(raw),
            "pipeline_sha": record.get("pipeline_sha"),
            "working_tree_dirty": record.get("working_tree_dirty"),
            "purpose": record.get("purpose"),
            "call_provenance": record.get("call_provenance", PREDATES_PROVENANCE),
            "configuration": {
                k: config.get(k)
                for k in (
                    "name",
                    "provider",
                    "input_mode",
                    "model_requested",
                    "model_digest_requested",
                    "thinking",
                    "prompt_sha256",
                    "parser_version",
                    "text_export_sha256",
                    "split",
                    "dataset",
                    "dataset_revision",
                    "overlay_version",
                    "overlay_sha256",
                    "label_exclusions",
                    "label_exclusions_sha256",
                    "labels_audited",
                    "repeats",
                )
            },
        },
        "grounding": {
            "content_type": CONTENT_TYPE,
            "validate_input_mode": MODES[str(config["input_mode"])],
            "exact": "validate.verdict_of(receipt, text, None, ocr_image=False): as deployed"
            " (INTAKE_VALIDATE_OCR_TOLERANCE off)",
            "tolerant": "validate.verdict_of(receipt, text, None, ocr_image=True): with the"
            " setting on (the text also read through rules.markdown_plain)",
        },
        "labels_audited": config.get("labels_audited") is True,
        "text": _text_block(record, texts, default_cache),
        "limits": limits(record, texts),
        "attribution": record.get("attribution"),
        **body,
    }


def _load(path: Path) -> dict[str, Any]:
    try:
        return load_record(path)
    except ValueError as exc:  # a failure record (StoppedRunRecord) or another format
        raise GroundingRefused(str(exc)) from exc


def write_report(report: Mapping[str, Any], out_dir: Path = RUNS_DIR) -> Path:
    """`<run_id>.json` in `out_dir`; never overwrites, never puts a fixture's in docs/runs."""
    if report["purpose"] == FIXTURE_PURPOSE and out_dir.resolve() == RUNS_DIR.resolve():
        raise GroundingRefused(f"{report['run_id']} is a test fixture: never in {RUNS_DIR}")
    path = out_dir / f"{report['run_id']}.json"
    out_dir.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return path


def texts_for(
    record: Mapping[str, Any], directory: Path, parser_version: str | None, **kw: Any
) -> Texts:
    ids = [s["id"] for s in record["samples"]]
    return load_texts(
        ids,
        wanted=record_text_hashes(record),
        directory=directory,
        parser_version=parser_version,
        **kw,
    )


def verify(report: Mapping[str, Any], record_path: Path, texts: Texts) -> list[str]:
    """Recompute the report from its source record and texts; the parts that differ."""
    found = report.get("record_format")
    if found in OLDER_FORMATS:
        raise GroundingRefused(
            f"{report.get('run_id')}: a {found} report, made from other source than this tree's:"
            " not reproducible here (its summary still reads)"
        )
    if found != RECORD_FORMAT:
        raise GroundingRefused(f"not a {RECORD_FORMAT} report")
    recorded, current = report["versions"], versions()
    changed = sorted(
        k
        for k in ("rules_version", "rules_source_sha256", "classes_version")
        if recorded.get(k) != current[k]
    )
    if changed:
        raise GroundingRefused(
            f"{report['run_id']}: made under other {', '.join(changed)} than this code's:"
            " not reproducible here"
        )
    if _sha256(record_path.read_bytes()) != report["source"]["sha256"]:
        raise GroundingRefused(f"{report['run_id']}: the source record differs from the one used")
    shas = {sid: t.sha256 for sid, t in texts.by_sample.items()}
    if shas != {sid: s["sha256"] for sid, s in report["text"]["samples"].items()}:
        raise GroundingRefused(
            f"{report['run_id']}: the parse cache's texts differ from the report's"
        )
    body = report_body(_load(record_path), texts)
    return [k for k in ("summary", "repeats") if body[k] != report[k]]


# --- CLI (`python -m intake_evals grounding-report`, wired in __main__) --------------------------


def summary_lines(report: Mapping[str, Any]) -> list[str]:
    s = report["summary"]
    v = report["versions"]
    lines = [
        f"{report['run_id']} on {report['source']['run_id']} ({v['rules_version']},"
        f" {v['metric_version']}; commit {report['pipeline_sha']}"
        f"{', working tree dirty' if report['working_tree']['dirty'] is not False else ''})",
        f"documents validated per repeat {s['docs_validated']['per_repeat']}; failed predictions"
        f" {s['failed_predictions']['per_repeat']}; text missing {len(report['text']['missing'])}",
    ]
    for g in GROUNDINGS:
        parts = ", ".join(f"{k} {s[g][k]['per_repeat']}" for k in (*DOC_COUNTS, *CLASSES))
        lines.append(f"{g}: {parts}")
    for g in GROUNDINGS:
        failing = s["documents_failing_rule"][g]
        parts = ", ".join(f"{k} {v['per_repeat']}" for k, v in failing.items()) or "none"
        lines.append(f"{g}: documents failing each rule: {parts}")
    for g in GROUNDINGS:  # absent from a grounding-report-v1 report
        by_rule = s.get("other_rule_by_rule", {}).get(g)
        if by_rule is not None:
            parts = "; ".join(
                f"{side} {rule} {v['fields']['per_repeat']} (alone {v['sole']['per_repeat']})"
                for side in SIDES
                for rule, v in by_rule[side].items()
            )
            lines.append(f"{g}: other-rule fields by rule: {parts or 'none'}")
        items = s.get("line_amount_items", {}).get(g)
        if items is not None:
            parts = ", ".join(f"{k} {items[k]['per_repeat']}" for k in ITEM_SIDES)
            lines.append(f"{g}: line items failing line_amount: {parts}")
    flips = ", ".join(f"{k} {s['flips'][k]['per_repeat']}" for k in FLIPS)
    lines.append(f"exact -> tolerant: {flips}")
    if not report["labels_audited"]:
        lines.append("labels unaudited")
    return lines


def _cli(args: argparse.Namespace) -> int:
    directory = Path(args.parse_cache) if args.parse_cache else adapters.PARSE_CACHE_DIR
    try:
        if args.verify:
            if args.parser_version:
                raise GroundingRefused("--verify takes the parser version the report names")
            report = json.loads(Path(args.verify).read_text(encoding="utf-8"))
            source = args.record or report.get("source", {}).get("path")
            if source is None:
                raise GroundingRefused("the report names no source path: give RECORD")
            path = Path(source) if args.record else REPO_ROOT / source
            texts = texts_for(_load(path), directory, report["text"]["parser_version_chosen"])
            differ = verify(report, path, texts)
            if differ:
                print(f"{report['run_id']}: re-run DIFFERS ({', '.join(differ)})")
                return 1
            print(f"{report['run_id']}: re-run equals the report")
            return 0
        if args.record is None:
            raise GroundingRefused("give RECORD (or --verify REPORT)")
        path = Path(args.record)
        texts = texts_for(_load(path), directory, args.parser_version)
        report = build_report(
            path, texts, default_cache=args.parse_cache is None, allow_missing=args.allow_missing
        )
        written = write_report(report, Path(args.out_dir))
        print(f"wrote {relative(written) or written}")
        print("\n".join(summary_lines(report)))
    except (GroundingRefused, OSError) as exc:
        print(f"grounding-report: refused: {exc}", file=sys.stderr)
        return 2
    return 0


def add_command(sub: Any) -> None:
    """Register `grounding-report` on the CLI's subparsers."""
    cmd = sub.add_parser(
        "grounding-report",
        help="exact vs OCR-tolerant grounding on an Eval 0 record (docs/evals/running.md)",
    )
    cmd.add_argument("record", nargs="?", help="an image-first or hybrid eval-*.json record")
    cmd.add_argument("--out-dir", default=str(RUNS_DIR))
    cmd.add_argument(
        "--parse-cache", help="the parse cache folder (default evals/data/cord-v2/parsed)"
    )
    cmd.add_argument("--parser-version", help="use only this parser version's cached texts")
    cmd.add_argument(
        "--allow-missing",
        action="store_true",
        help="write a partial report when some samples have no matching text",
    )
    cmd.add_argument("--verify", metavar="REPORT", help="re-run a report and compare")
    cmd.set_defaults(func=_cli)
