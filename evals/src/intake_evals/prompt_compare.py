"""`compare-prompts CONTROL CANDIDATE`: what a prompt change did, per document and field.

A pooled accuracy on 30 documents hides a fix and a break that cancel, and at temperature 0 the
three repeats are usually the same answer three times, so their spread of 0 says nothing about
noise. This reads two dev records of one model, input mode and parse, and lists every change:

- `+` fixed and `-` broken: a scalar field that became right or stopped being right (null in truth
  and answer is right), a labelled item or add-on matched only after or only before (by identity,
  so one gained and one lost both show), more or fewer predicted ones that match no label;
- `~` changed: any other difference between the stored answers, character for character;
- `?` unstable: an answer that differs between one record's own repeats, counted as neither;
- `!` failed: a document whose call failed in either record, counted as neither. A failed call is
  not the prompt's answer: make that run again;
- how many documents have identical answers, and an exact two-sided sign test with documents as
  the units (not fields, never repeats). A document with both a fix and a break counts as worse.

`--expect-identical` is the control check: the same prompt again must give the same answers, by
calls made in its own run; exit 1 on any difference. The records are re-scored first
(`harness.rescore`), so an edited record is refused. No model call.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from math import comb
from pathlib import Path
from typing import Any, Final

from intake_evals.harness import (
    call_provenance,
    check_same_parse,
    check_same_sample,
    load_record,
    provenance_line,
    rescore,
)
from intake_evals.metrics import (
    SCALAR_FIELDS,
    FieldStatus,
    add_on_exact,
    add_on_key,
    item_exact,
    score_document,
)
from intake_evals.normalise import amount_form, text_form
from intake_schemas.receipt import LineItem, Receipt

# What must agree for a difference to be the prompt's. The GPU is not here: it moves latency, and
# whether it moves an answer is not known, so both are printed instead.
_SAME: Final = (
    "provider",
    "input_mode",
    "thinking",
    "model_requested",
    "model_digest_requested",
)
_TEXTS: Final = re.compile(r"parsed_text sha256 by sample: (\{[^{}]*\})")
_CONTEXT: Final = re.compile(r"num_ctx (\d+) tokens")
_OUTPUT: Final = re.compile(r"output limit (\d+) tokens")
_RIGHT: Final = frozenset({FieldStatus.CORRECT, FieldStatus.ABSENT})
_HEADLINES: Final = (
    "field_accuracy",
    "item_precision",
    "item_recall",
    "fully_correct",
    "add_on_precision",
    "add_on_recall",
)


class CompareRefused(ValueError):
    """The two records can't show what the prompt did."""


def sign_test(better: int, worse: int) -> Fraction:
    """Exact two-sided sign test: how likely a split at least this uneven is if a change is as
    likely to help a document as to hurt it. 1 when nothing changed."""
    n = better + worse
    if n == 0:
        return Fraction(1)
    tail = sum(comb(n, k) for k in range(max(better, worse), n + 1))
    return min(Fraction(1), Fraction(2 * tail, 2**n))


@dataclass
class DocChange:
    sample_id: str
    fixed: list[str] = field(default_factory=list)
    broken: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    unstable: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    identical: bool = True

    @property
    def verdict(self) -> str:
        if self.failed:
            return "failed"
        if self.fixed and self.broken:
            return "mixed"
        return "better" if self.fixed else "worse" if self.broken else "same"


@dataclass(frozen=True)
class PromptComparison:
    docs: tuple[DocChange, ...]

    def count(self, verdict: str) -> int:
        return sum(d.verdict == verdict for d in self.docs)

    @property
    def identical(self) -> int:
        """Documents whose stored answers are the same in every repeat of both records."""
        return sum(d.identical for d in self.docs)

    @property
    def p_value(self) -> Fraction:
        return sign_test(self.count("better"), self.count("worse") + self.count("mixed"))


def _stated(record: Mapping[str, Any], pattern: re.Pattern[str]) -> str | None:
    match = pattern.search(str(record["configuration"].get("notes") or ""))
    return match.group(1) if match else None


def check_pair(control: Mapping[str, Any], candidate: Mapping[str, Any]) -> None:
    """Refuse two records that differ in more than the prompt (`CompareRefused`)."""
    pair = [control, candidate]
    if control["run_id"] == candidate["run_id"]:
        raise CompareRefused("the control and the candidate are the same run")
    try:
        check_same_sample(pair)
        check_same_parse(pair)
    except ValueError as exc:
        raise CompareRefused(str(exc)) from exc
    a, b = (r["configuration"] for r in pair)
    if a["split"] != "dev":
        raise CompareRefused(f"split {a['split']!r}: prompts are compared on dev only (ADR 0014)")
    if a.get("prompt_candidate") is not None:
        raise CompareRefused(
            f"the control {control['run_id']} sent prompt candidate {a['prompt_candidate']}: the"
            " record under the default prompt comes first"
        )
    differ = [k for k in _SAME if a.get(k) != b.get(k)]
    if differ:
        raise CompareRefused(f"the records differ in {', '.join(differ)}, not only in the prompt")
    for what, pattern in (("num_ctx", _CONTEXT), ("output limit", _OUTPUT)):
        if _stated(control, pattern) != _stated(candidate, pattern):
            raise CompareRefused(f"the records ran under different values of {what}")
    texts = [_stated(r, _TEXTS) for r in pair]
    if a.get("input_mode") in ("hybrid", "text-first") and (
        None in texts or json.loads(texts[0] or "{}") != json.loads(texts[1] or "{}")
    ):
        raise CompareRefused(
            "the records do not state the same parsed text for every sample: a difference would"
            " partly be the parse's (run the control again on this parse)"
        )
    if len(control["repeats"]) != len(candidate["repeats"]):
        raise CompareRefused("the records have different numbers of repeats")


def check_reproduction(control: Mapping[str, Any], again: Mapping[str, Any]) -> None:
    """The control check needs the same prompt, and answers made in the second record's own run:
    a replayed answer is identical by construction (`CompareRefused`)."""
    first, second = (r["configuration"].get("prompt_sha256") for r in (control, again))
    if first is None or first != second:
        raise CompareRefused("the two records did not send the same prompt: not a control check")
    found = call_provenance(again)
    if found["predictions_unknown"] or found["calls_replayed"] or not found["calls_live"]:
        raise CompareRefused(
            f"{again['run_id']}: not every call was made in its run (use --no-cache), so equal"
            " answers would show nothing"
        )


def _answers(record: Mapping[str, Any]) -> dict[str, list[dict[str, Any] | None]]:
    """Per document, the stored answer of each repeat; None for a failed call."""
    out: dict[str, list[dict[str, Any] | None]] = {}
    for repeat in record["repeats"]:
        for p in repeat["predictions"]:
            out.setdefault(p["sample_id"], []).append(None if p.get("error") else p["receipt"])
    return out


def _item_key(item: LineItem) -> tuple[Any, ...]:
    """The metric's key for a matched item (`metrics`): name and price."""
    return text_form(item.name), amount_form(item.price)


def _add_ons(receipt: Receipt) -> list[Any]:
    return [a for item in receipt.line_items for a in item.add_ons]


# What is matched as a multiset: its name, where it is read, and the metric's own key for it.
_LISTS: Final[tuple[tuple[str, Callable[[Receipt], list[Any]], Callable[[Any], Any]], ...]] = (
    ("item", lambda r: r.line_items, _item_key),
    ("item, exact", lambda r: r.line_items, item_exact),
    ("add-on", _add_ons, add_on_key),
    ("add-on, exact", _add_ons, add_on_exact),
)


def _shown(keys: Counter[Any]) -> str:
    return "; ".join(
        " / ".join("null" if part is None else str(part) for part in key)
        for key in sorted(keys.elements(), key=str)
    )


def _compare_doc(
    sample_id: str, truth: Receipt, old: dict[str, Any], new: dict[str, Any]
) -> DocChange:
    change = DocChange(sample_id, identical=old == new)
    before, after = Receipt.model_validate(old), Receipt.model_validate(new)
    was = score_document(sample_id, truth, before).fields
    now = score_document(sample_id, truth, after).fields
    for name in SCALAR_FIELDS:
        values = f"{old[name]!r} -> {new[name]!r}"
        if (was[name] in _RIGHT) != (now[name] in _RIGHT):
            to = change.fixed if now[name] in _RIGHT else change.broken
            to.append(f"{name}: {was[name]} -> {now[name]} ({values})")
        elif old[name] != new[name]:
            change.changed.append(f"{name}: still {now[name]} ({values})")
    listed = len(change.fixed) + len(change.broken)
    for kind, read, key in _LISTS:
        labels = Counter(map(key, read(truth)))
        first, second = (Counter(map(key, read(r))) for r in (before, after))
        gained, lost = (labels & second) - (labels & first), (labels & first) - (labels & second)
        extra = (second - labels).total() - (first - labels).total()
        if gained:
            change.fixed.append(f"{kind} matched: {_shown(gained)}")
        if lost:
            change.broken.append(f"{kind} no longer matched: {_shown(lost)}")
        if extra:
            text = f"{kind}: {abs(extra)} {'more' if extra > 0 else 'fewer'} matching no label"
            (change.broken if extra > 0 else change.fixed).append(text)
    if old["line_items"] != new["line_items"] and listed == len(change.fixed) + len(change.broken):
        change.changed.append("line_items: answered differently, matching the same labels")
    return change


def compare_records(control: Mapping[str, Any], candidate: Mapping[str, Any]) -> PromptComparison:
    """The changes per document between two records `check_pair` accepts."""
    before, after = _answers(control), _answers(candidate)
    docs = []
    for sample in control["samples"]:
        sample_id = sample["id"]
        olds, news = before[sample_id], after[sample_id]
        failed = [
            f"{answers.count(None)} of {len(answers)} calls failed in the {role}"
            for role, answers in (("control", olds), ("candidate", news))
            if None in answers
        ]
        if failed:
            docs.append(DocChange(sample_id, failed=failed, identical=False))
            continue
        old, new = olds[0], news[0]
        if old is None or new is None:  # pragma: no cover - listed as failed above
            continue
        unstable = [
            name
            for name in old
            if any(a is None or a[name] != old[name] for a in olds)
            or any(a is None or a[name] != new[name] for a in news)
        ]
        truth = Receipt.model_validate(sample["truth"])
        # An unstable part has no one answer to compare: it is taken as unchanged and listed.
        change = _compare_doc(sample_id, truth, old, {**new, **{k: old[k] for k in unstable}})
        change.unstable = unstable
        change.identical = change.identical and not unstable
        docs.append(change)
    return PromptComparison(tuple(docs))


def _headline(record: Mapping[str, Any], key: str) -> str:
    value = record["results"]["summary"][key]
    return "undefined" if value is None else format(value["mean"]["value"], ".4f")


def lines(control: Mapping[str, Any], candidate: Mapping[str, Any]) -> list[str]:
    found = compare_records(control, candidate)
    out = []
    for role, record in (("control", control), ("candidate", candidate)):
        config, summary = record["configuration"], record["results"]["summary"]
        out.append(
            f"{role}: {record['run_id']} ({config['name']}; prompt"
            f" {str(config['prompt_sha256'])[:8]}; commit {record.get('pipeline_sha')}; gpu"
            f" {config.get('gpu') or 'not recorded'}); failed calls {summary['failed_calls']},"
            f" repair calls {summary['repair_calls']}"
        )
        out.append(f"  {provenance_line(record)}")
    out += [f"{k}: {_headline(control, k)} -> {_headline(candidate, k)}" for k in _HEADLINES]
    for d in found.docs:
        for mark, texts in (
            ("+", d.fixed),
            ("-", d.broken),
            ("~", d.changed),
            ("?", [f"{x}: differs between repeats" for x in d.unstable]),
            ("!", d.failed),
        ):
            out += [f"  {mark} {d.sample_id} {x}" for x in texts]
    out.append(f"answers identical: {found.identical} of {len(found.docs)} documents")
    counts = ", ".join(
        f"{found.count(v)} {v}" for v in ("better", "worse", "mixed", "same", "failed")
    )
    out.append(
        f"documents: {counts}; sign test p = {float(found.p_value):.4f} (documents as units;"
        " mixed counted as worse, failed left out)"
    )
    out.append(
        "read as: dev selection only, labels as each record states them; if the prompt was written"
        " from these documents' errors the gain is in-sample and p overstates it"
    )
    return out


def _cli(args: argparse.Namespace) -> int:
    try:
        control, candidate = (load_record(Path(p)) for p in (args.control, args.candidate))
        check_pair(control, candidate)
        if args.expect_identical:
            check_reproduction(control, candidate)
        for record in (control, candidate):
            if not rescore(record)[1]:
                raise CompareRefused(f"{record['run_id']}: its stored results do not re-score")
    except (OSError, ValueError, KeyError) as exc:
        print(f"compare-prompts: refused: {exc}", file=sys.stderr)
        return 2
    print("\n".join(lines(control, candidate)))
    if args.expect_identical:
        found = compare_records(control, candidate)
        if found.identical != len(found.docs):
            print("control check: FAIL: the same prompt gave other answers")
            return 1
        print("control check: ok: the same prompt gave the same answers")
    return 0


def add_command(sub: Any) -> None:
    parser = sub.add_parser(
        "compare-prompts", help="what a prompt change did per document, from two dev records"
    )
    parser.add_argument("control", help="the record under the default prompt")
    parser.add_argument("candidate", help="the record under the other prompt")
    parser.add_argument(
        "--expect-identical",
        action="store_true",
        help="the control check: both records sent the same prompt; exit 1 if any answer differs,"
        " 2 if the second record's calls were not all made in its run",
    )
    parser.set_defaults(func=_cli)
