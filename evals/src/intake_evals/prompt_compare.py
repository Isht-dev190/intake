"""`compare-prompts CONTROL CANDIDATE`: what a prompt change did, per document and field.

A pooled accuracy on 30 documents hides a fix and a break that cancel, and at temperature 0 the
three repeats are usually the same answer three times, so their spread of 0 says nothing about
noise. This reads two records of one model, input mode and parse, and lists every change:

- per (document, scalar field): `fixed` (not correct in the control, correct in the candidate) or
  `broken` (the reverse), over the pairs scored in either record;
- per document: labelled items and add-ons matched, and predicted ones matching no label;
- documents better, worse, mixed and the same, and the exact two-sided sign test over better and
  worse. The documents are the independent units, not the fields and never the repeats.

A pair whose status differs between repeats is listed as `unstable` and counted as neither. The
records are re-scored first (`harness.rescore`), so an edited record is refused. No model call.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from math import comb
from pathlib import Path
from typing import Any, Final

from intake_evals.harness import (
    check_same_parse,
    check_same_sample,
    load_record,
    rescore,
)

# What must agree for a difference to be the prompt's. The GPU is not here: it moves latency, and
# whether it moves an answer is not known, so a difference is printed instead.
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
    unstable: list[str] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        if self.fixed and self.broken:
            return "mixed"
        return "better" if self.fixed else "worse" if self.broken else "same"


@dataclass(frozen=True)
class PromptComparison:
    docs: tuple[DocChange, ...]

    def count(self, verdict: str) -> int:
        return sum(d.verdict == verdict for d in self.docs)

    @property
    def p_value(self) -> Fraction:
        return sign_test(self.count("better"), self.count("worse"))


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


def _by_doc(results: Mapping[str, Any]) -> dict[str, list[Mapping[str, Any]]]:
    out: dict[str, list[Mapping[str, Any]]] = {}
    for repeat in results["per_repeat"]:
        for doc in repeat["docs"]:
            out.setdefault(doc["sample_id"], []).append(doc)
    return out


def _counts(doc: Mapping[str, Any]) -> dict[str, tuple[int, int]]:
    """Per kind: (labelled ones matched, predicted ones matching no label)."""
    out = {}
    for key, name in (("items", "items"), ("add_ons", "add-ons")):
        c = doc[key]
        out[name] = (c["matched"], c["predicted"] - c["matched"])
    exact = doc["items"]
    out["items exact"] = (exact["exact"], exact["predicted"] - exact["exact"])
    return out


def compare_results(control: Mapping[str, Any], candidate: Mapping[str, Any]) -> PromptComparison:
    """Both arguments are results of `harness.compute_results`."""
    before, after = _by_doc(control), _by_doc(candidate)
    docs = []
    for sample_id, olds in before.items():
        news = after[sample_id]
        change = DocChange(sample_id)
        for name in olds[0]["fields"]:
            old = {d["fields"][name] for d in olds}
            new = {d["fields"][name] for d in news}
            if len(old) > 1 or len(new) > 1:
                change.unstable.append(name)
                continue
            # `absent` (null in truth and prediction) is right too: a spurious value removed is a
            # fix, one added is a break.
            [was], [now] = old, new
            good = ("correct", "absent")
            if (was in good) != (now in good):
                (change.fixed if now in good else change.broken).append(f"{name} ({was} -> {now})")
        for name in _counts(olds[0]):
            old_c = {_counts(d)[name] for d in olds}
            new_c = {_counts(d)[name] for d in news}
            if len(old_c) > 1 or len(new_c) > 1:
                change.unstable.append(name)
                continue
            [(hit0, extra0)], [(hit1, extra1)] = old_c, new_c
            text = f"{name} (matched {hit0} -> {hit1}, extra {extra0} -> {extra1})"
            if hit1 > hit0 or extra1 < extra0:
                change.fixed.append(text)
            if hit1 < hit0 or extra1 > extra0:
                change.broken.append(text)
        docs.append(change)
    return PromptComparison(tuple(docs))


def _headline(results: Mapping[str, Any], key: str) -> str:
    value = results["summary"][key]
    return "undefined" if value is None else format(value["mean"]["value"], ".4f")


def lines(
    control: Mapping[str, Any],
    candidate: Mapping[str, Any],
    results: Sequence[Mapping[str, Any]],
) -> list[str]:
    found = compare_results(*results)
    out = []
    for role, record in (("control", control), ("candidate", candidate)):
        config = record["configuration"]
        out.append(
            f"{role}: {record['run_id']} ({config['name']}; prompt {config['prompt_sha256'][:8]};"
            f" gpu {config.get('gpu') or 'not recorded'})"
        )
    for key in (
        "field_accuracy",
        "item_precision",
        "item_recall",
        "fully_correct",
        "add_on_precision",
        "add_on_recall",
    ):
        out.append(f"{key}: {_headline(results[0], key)} -> {_headline(results[1], key)}")
    for d in found.docs:
        out += [f"  + {d.sample_id} {x}" for x in d.fixed]
        out += [f"  - {d.sample_id} {x}" for x in d.broken]
        out += [f"  ? {d.sample_id} {x} (differs between repeats)" for x in d.unstable]
    better, worse = found.count("better"), found.count("worse")
    out.append(
        f"documents: {better} better, {worse} worse, {found.count('mixed')} mixed,"
        f" {found.count('same')} the same; sign test p = {float(found.p_value):.4f}"
        " (documents as units; mixed ones left out)"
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
        results = []
        for record in (control, candidate):
            found, same = rescore(record)
            if not same:
                raise CompareRefused(f"{record['run_id']}: its stored results do not re-score")
            results.append(found)
    except (OSError, ValueError, KeyError) as exc:
        print(f"compare-prompts: refused: {exc}", file=sys.stderr)
        return 2
    print("\n".join(lines(control, candidate, results)))
    return 0


def add_command(sub: Any) -> None:
    parser = sub.add_parser(
        "compare-prompts", help="what a prompt change did per document, from two dev records"
    )
    parser.add_argument("control", help="the record under the default prompt")
    parser.add_argument("candidate", help="the record under the other prompt")
    parser.set_defaults(func=_cli)
