"""A paired comparison of two run records on the same documents (docs/evals/dev-holdout.md):
`python -m intake_evals paired --plan PLAN.json --baseline B.json --candidate C.json`.

Offline: every number is recomputed from the two records' stored truth and predictions. The rule
is fixed before the runs, in the plan file and in docs/evals/dev-holdout.md:

- The primary metric is the micro field accuracy (`metrics.RepeatScore.accuracy`), averaged over
  the repeats, as the run summary gives it. `difference` = candidate - baseline.
- The interval is a paired percentile bootstrap over documents: each of `resamples` draws takes as
  many documents as there are, with replacement, from `random.Random(seed)`, scores **both**
  records on that one draw (every repeat of a drawn document goes with it) and takes the
  difference. With B draws sorted, the 95 % interval runs from index floor(0.025 B) to index
  ceil(0.975 B) - 1. Documents are resampled, not fields or repeats: a receipt's fields fail
  together, and temperature-0 repeats are copies, so either would make the interval too narrow.
- The candidate is recommended only if the interval's lower end is above 0 (strictly); otherwise
  the baseline is. Fully correct, items, add-ons and latency are reported and decide nothing.

The plan's exclusion sets repeat the whole comparison without documents that were looked at while
the prompt, schema or rules were written; the verdict is the one on all documents, and each set's
own verdict is printed beside it. Arithmetic is exact (`Fraction`), so a lower end of 0 is 0.

The records must be on the plan's sample set under the plan's configuration names, agree as
`harness.check_same_sample` and `check_same_parse` ask, and share the prompt hash, input mode and
GPU: the model is the only thing that differs. A call replayed from the cache is refused.
Writes `docs/runs/paired-comparison-<id>.json`; `--verify RECORD` re-runs one.

The record's `plan_source` says which plan file it used: its path, the sha256 of its bytes, and
whether that is the plan committed before the runs (`PRE_REGISTERED_PLAN_SHA256`). `--verify`
checks that last claim against the plan the record holds, not the path or another plan's sha256.
The two records of 2026-12-31 were made before it existed: `--verify` compares the plan they hold
with the committed one instead, and says so.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Final

from intake_evals import harness
from intake_evals.metrics import DocScore, RepeatScore, mean_and_spread, score_document
from intake_schemas.receipt import Receipt

FORMAT: Final = "paired-comparison-v1"
PLAN_FORMAT: Final = "paired-comparison-plan-v1"
RUN_PREFIX: Final = "paired-comparison-"
DEFAULT_PLAN: Final = harness.REPO_ROOT / "evals" / "configs" / "dev-holdout-comparison.json"
# sha256 of `DEFAULT_PLAN` as committed in 52b072e, before the runs. Never change it with the file:
# an edited plan is another plan, and a comparison by it is not the pre-registered one.
PRE_REGISTERED_PLAN_SHA256: Final = (
    "141f39285bc21b1f02ea9abd02e488883b1e24486f6588c2147104c3005d8d27"
)
ROLES: Final = ("baseline", "candidate")
# Reported beside the primary metric; none decides.
REPORTED: Final = (
    ("fully_correct", "fully_correct_rate"),
    ("item_precision", "item_precision"),
    ("item_recall", "item_recall"),
    ("fully_correct_with_add_ons", "fully_correct_with_add_ons_rate"),
    ("add_on_precision", "add_on_precision"),
    ("add_on_recall", "add_on_recall"),
)
# Record keys a re-run must give back (`--verify`); the rest is when and where it ran.
_VERIFIED: Final = ("plan", "sources", "comparisons", "verdict")


class PairedRefused(ValueError):
    """The two records can't be compared by the plan (exit 2)."""


@dataclass(frozen=True)
class PlanFile:
    """A plan and the file it was read from."""

    plan: Plan
    path: Path
    sha256: str

    @classmethod
    def read(cls, path: Path) -> PlanFile:
        data = path.read_bytes()
        plan = Plan.from_json(json.loads(data.decode("utf-8")))
        return cls(plan, path, hashlib.sha256(data).hexdigest())

    def source(self) -> dict[str, Any]:
        return {
            "path": _repo_path(self.path),
            "sha256": self.sha256,
            "pre_registered": self.sha256 == PRE_REGISTERED_PLAN_SHA256,
        }


def _repo_path(path: Path) -> str:
    """The path from the repo root, or only the name of a file outside it (a local path says
    nothing to another reader)."""
    try:
        return path.resolve().relative_to(harness.REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return path.name


def is_pre_registered(plan: Mapping[str, Any]) -> bool:
    """Whether `plan`, as a record holds it, is the plan committed before the runs."""
    committed = PlanFile.read(DEFAULT_PLAN)
    if committed.sha256 != PRE_REGISTERED_PLAN_SHA256:
        raise PairedRefused(f"{_repo_path(DEFAULT_PLAN)} is not the plan committed before the runs")
    return dict(plan) == dict(committed.plan.data)


@dataclass(frozen=True)
class ExclusionSet:
    name: str
    reason: str
    ids: frozenset[str]
    labelled_add_ons: bool  # also every document whose label has an add-on


@dataclass(frozen=True)
class Plan:
    data: Mapping[str, Any]  # as read, stored in the record
    baseline: str
    candidate: str
    sample_set: str | None
    resamples: int
    seed: int
    confidence: Fraction
    exclusion_sets: tuple[ExclusionSet, ...]

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Plan:
        if data.get("format") != PLAN_FORMAT:
            raise PairedRefused(f"not a {PLAN_FORMAT} file")
        try:
            plan = cls(
                data=data,
                baseline=str(data["baseline"]),
                candidate=str(data["candidate"]),
                sample_set=data["sample_set"],
                resamples=int(data["resamples"]),
                seed=int(data["seed"]),
                confidence=Fraction(str(data["confidence"])),
                exclusion_sets=tuple(
                    ExclusionSet(
                        str(e["name"]),
                        str(e["reason"]),
                        frozenset(e["ids"]),
                        e.get("labelled_add_ons") is True,
                    )
                    for e in data["exclusion_sets"]
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise PairedRefused(f"malformed plan ({type(exc).__name__}: {exc})") from exc
        if plan.resamples < 1000 or not 0 < plan.confidence < 1:
            raise PairedRefused("a plan needs at least 1000 resamples and a confidence in (0, 1)")
        return plan


@dataclass(frozen=True)
class Scored:
    """One record's scores: per repeat, each document's `DocScore` by sample id."""

    run_id: str
    repeats: tuple[Mapping[str, DocScore], ...]

    @classmethod
    def of(cls, record: Mapping[str, Any]) -> Scored:
        truth = {s["id"]: Receipt.model_validate(s["truth"]) for s in record["samples"]}
        repeats = []
        for rep in record["repeats"]:
            repeats.append(
                {
                    p["sample_id"]: score_document(
                        p["sample_id"],
                        truth[p["sample_id"]],
                        None if p["receipt"] is None else Receipt.model_validate(p["receipt"]),
                    )
                    for p in rep["predictions"]
                }
            )
        return cls(record["run_id"], tuple(repeats))

    def counts(self, ids: Sequence[str]) -> list[tuple[list[int], list[int]]]:
        """Per repeat, the (correct, scored) field counts in the order of `ids`."""
        return [([r[i].correct for i in ids], [r[i].scored for i in ids]) for r in self.repeats]

    def rates(self, ids: Sequence[str]) -> dict[str, Any]:
        scores = [RepeatScore(tuple(r[i] for i in ids)) for r in self.repeats]
        return {
            "field_accuracy": mean_and_spread([s.accuracy for s in scores]),
            "fields_correct_per_repeat": [s.field_correct for s in scores],
            "fields_scored_per_repeat": [s.field_scored for s in scores],
            **{
                key: mean_and_spread([getattr(s, attribute) for s in scores])
                for key, attribute in REPORTED
            },
        }


def _accuracy(counts: Sequence[tuple[list[int], list[int]]], draw: Sequence[int]) -> Fraction:
    """The mean over repeats of the micro field accuracy of the drawn documents."""
    total = Fraction(0)
    for correct, scored in counts:
        den = sum(scored[i] for i in draw)
        if not den:
            raise PairedRefused("a draw scores no field: too few documents to bootstrap")
        total += Fraction(sum(correct[i] for i in draw), den)
    return total / len(counts)


def bootstrap(
    baseline: Sequence[tuple[list[int], list[int]]],
    candidate: Sequence[tuple[list[int], list[int]]],
    *,
    resamples: int,
    seed: int,
    confidence: Fraction,
) -> tuple[Fraction, Fraction, Fraction]:
    """(difference, lower, upper) of candidate - baseline micro accuracy, documents paired."""
    n = len(baseline[0][0])
    everything = range(n)
    difference = _accuracy(candidate, everything) - _accuracy(baseline, everything)
    rng = random.Random(seed)  # noqa: S311 (reproducible resampling, not security)
    draws = []
    for _ in range(resamples):
        draw = rng.choices(everything, k=n)
        draws.append(_accuracy(candidate, draw) - _accuracy(baseline, draw))
    draws.sort()
    tail = (1 - confidence) / 2
    lower = draws[math.floor(tail * resamples)]
    upper = draws[math.ceil((1 - tail) * resamples) - 1]
    return difference, lower, upper


def _number(value: Fraction) -> dict[str, Any]:
    return {"num": value.numerator, "den": value.denominator, "value": float(value)}


def _compare(plan: Plan, base: Scored, cand: Scored, ids: Sequence[str]) -> dict[str, Any]:
    b, c = base.counts(ids), cand.counts(ids)
    difference, lower, upper = bootstrap(
        b, c, resamples=plan.resamples, seed=plan.seed, confidence=plan.confidence
    )
    per_document = []
    signs = {"candidate_better": 0, "baseline_better": 0, "tied": 0}
    for k, sid in enumerate(ids):
        row = {
            "sample_id": sid,
            "baseline": [[correct[k], scored[k]] for correct, scored in b],
            "candidate": [[correct[k], scored[k]] for correct, scored in c],
        }
        per_document.append(row)
        # Errors (scored minus correct), not accuracy: a document can score a different number of
        # fields under each model, since a spurious value adds one.
        errors_b = sum(scored[k] - correct[k] for correct, scored in b)
        errors_c = sum(scored[k] - correct[k] for correct, scored in c)
        signs[
            "candidate_better"
            if errors_c < errors_b
            else "baseline_better"
            if errors_b < errors_c
            else "tied"
        ] += 1
    return {
        "documents": len(ids),
        "difference": _number(difference),
        "interval": {"lower": _number(lower), "upper": _number(upper)},
        "recommended": plan.candidate if lower > 0 else plan.baseline,
        "documents_by_field_errors": signs,
        "baseline": base.rates(ids),
        "candidate": cand.rates(ids),
        "per_document": per_document,
    }


def _check(plan: Plan, baseline: Mapping[str, Any], candidate: Mapping[str, Any]) -> None:
    try:
        harness.check_same_sample([baseline, candidate])
        harness.check_same_parse([baseline, candidate])
        for record in (baseline, candidate):
            harness.check_current_versions(record)
            if not harness.rescore(record)[1]:
                raise PairedRefused(f"{record['run_id']}: re-scored results differ from the stored")
    except PairedRefused:
        raise
    except ValueError as exc:
        raise PairedRefused(str(exc)) from exc
    for role, name, record in (
        ("baseline", plan.baseline, baseline),
        ("candidate", plan.candidate, candidate),
    ):
        config = record["configuration"]
        if config["name"] != name or config.get("sample_set") != plan.sample_set:
            raise PairedRefused(
                f"{record['run_id']} is {config['name']!r} on sample set"
                f" {config.get('sample_set')!r}; the plan's {role} is {name!r} on"
                f" {plan.sample_set!r}"
            )
        if len(record["repeats"]) < harness.MIN_REPEATS:
            raise PairedRefused(f"{record['run_id']}: fewer than {harness.MIN_REPEATS} repeats")
        found = harness.call_provenance(record)
        if found["predictions_unknown"] or found["calls_replayed"]:
            raise PairedRefused(f"{record['run_id']}: not every model call was made in its run")
    for key in ("prompt_sha256", "input_mode", "thinking", "gpu"):
        values = [r["configuration"].get(key) for r in (baseline, candidate)]
        if values[0] != values[1]:
            raise PairedRefused(f"the records differ in {key}: the model must be the only change")


def _source(record: Mapping[str, Any], data: bytes) -> dict[str, Any]:
    config = record["configuration"]
    summary = record["results"]["summary"]
    return {
        "run_id": record["run_id"],
        "record_sha256": hashlib.sha256(data).hexdigest(),
        "name": config["name"],
        "model_requested": config["model_requested"],
        "model_digest_requested": config["model_digest_requested"],
        "pipeline_sha": record["pipeline_sha"],
        "latency_s": summary["latency_s"],
        "failed_calls": summary["failed_calls"],
        "repair_calls": summary["repair_calls"],
    }


def compare(
    plan: Plan,
    baseline: tuple[Mapping[str, Any], bytes],
    candidate: tuple[Mapping[str, Any], bytes],
) -> dict[str, Any]:
    """The comparison's deterministic part (`_VERIFIED`). Raises `PairedRefused`."""
    _check(plan, baseline[0], candidate[0])
    base, cand = Scored.of(baseline[0]), Scored.of(candidate[0])
    truth = {s["id"]: Receipt.model_validate(s["truth"]) for s in baseline[0]["samples"]}
    ids = sorted(truth)
    comparisons = [{"name": "all documents", "excluded": [], **_compare(plan, base, cand, ids)}]
    for exclusion in plan.exclusion_sets:
        stray = sorted(exclusion.ids - set(ids))
        if stray:
            raise PairedRefused(f"exclusion set {exclusion.name!r} names no sample: {stray}")
        out = set(exclusion.ids)
        if exclusion.labelled_add_ons:
            out |= {i for i in ids if any(item.add_ons for item in truth[i].line_items)}
        kept = [i for i in ids if i not in out]
        comparisons.append(
            {
                "name": exclusion.name,
                "excluded": sorted(out),
                **_compare(plan, base, cand, kept),
            }
        )
    return {
        "plan": dict(plan.data),
        "sources": {"baseline": _source(*baseline), "candidate": _source(*candidate)},
        "comparisons": comparisons,
        "verdict": {
            "recommended": comparisons[0]["recommended"],
            "rule": "the candidate only if the interval's lower end on all documents is above 0",
        },
    }


def _load(path: Path) -> tuple[dict[str, Any], bytes]:
    try:
        return harness.load_record(path), path.read_bytes()
    except (OSError, ValueError) as exc:
        raise PairedRefused(f"{path.name}: {exc}") from exc


def build(plan: PlanFile, baseline: Path, candidate: Path) -> dict[str, Any]:
    first, second = _load(baseline), _load(candidate)
    found = compare(plan.plan, first, second)
    started = datetime.now(UTC)
    sha, _, tree = harness.unpack_git(harness.git_snapshot())
    return {
        "record_format": FORMAT,
        "run_id": harness.new_run_id(started).replace("eval-", RUN_PREFIX, 1),
        "date": started.isoformat(),
        "purpose": first[0]["purpose"],
        "pipeline_sha": sha,
        "working_tree": tree,
        "metric_version": first[0]["metric_version"],
        "labels_audited": first[0]["configuration"].get("labels_audited") is True,
        "attribution": first[0]["attribution"],
        "plan_source": plan.source(),
        **found,
    }


def plan_line(record: Mapping[str, Any]) -> str:
    source = record.get("plan_source")
    if source is None:
        kind = "is" if is_pre_registered(record["plan"]) else "is NOT"
        return f"plan: file not recorded; the plan it holds {kind} the pre-registered one"
    kind = "pre-registered" if source["pre_registered"] else "NOT the pre-registered plan"
    return f"plan: {source['path']} (sha256 {source['sha256'][:12]}), {kind}"


def plan_source_holds(record: Mapping[str, Any]) -> bool:
    """Whether a record's `plan_source` agrees with the plan it holds: marked pre-registered
    exactly when it is the committed plan, by its sha256 and by its content. A record without one
    (made before it existed) claims nothing."""
    source = record.get("plan_source")
    if source is None:
        return True
    by_hash = source["sha256"] == PRE_REGISTERED_PLAN_SHA256
    # The same content in a file with other bytes (reformatted) is not marked: only the claim to
    # be the committed plan is checked against the content.
    return source["pre_registered"] is by_hash and (
        not by_hash or is_pre_registered(record["plan"])
    )


def write(record: Mapping[str, Any], out_dir: Path) -> Path:
    """`<run_id>.json`, never overwriting one; a comparison of test fixtures never goes in
    docs/runs/."""
    fixture = str(record["purpose"]).startswith("test fixture")
    if fixture and out_dir.resolve() == harness.RUNS_DIR.resolve():
        raise PairedRefused("a comparison of test fixtures never goes in docs/runs/")
    path = out_dir / f"{record['run_id']}.json"
    out_dir.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(record, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return path


def summary_lines(record: Mapping[str, Any]) -> list[str]:
    labels = "labels audited" if record["labels_audited"] else "labels unaudited"
    sources = record["sources"]
    lines = [
        f"{record['run_id']} ({record['purpose']}; {labels}): candidate"
        f" {sources['candidate']['run_id']} minus baseline {sources['baseline']['run_id']}"
    ]
    for c in record["comparisons"]:
        lines.append(f"{c['name']}: {c['documents']} documents ({len(c['excluded'])} left out)")
        for role in ("baseline", "candidate"):
            r = c[role]
            rates = ", ".join(
                f"{key} {'undefined' if r[key] is None else format(r[key]['mean']['value'], '.4f')}"
                for key in ("field_accuracy", *(k for k, _ in REPORTED))
            )
            lines.append(
                f"  {role}: {rates}; fields correct {r['fields_correct_per_repeat']}"
                f" of {r['fields_scored_per_repeat']}"
            )
        lines.append(
            f"  difference {c['difference']['value']:+.4f}, interval"
            f" [{c['interval']['lower']['value']:+.4f}, {c['interval']['upper']['value']:+.4f}];"
            f" documents {c['documents_by_field_errors']}; recommended: {c['recommended']}"
        )
    lines.append(plan_line(record))
    lines.append(f"verdict: {record['verdict']['recommended']} ({record['verdict']['rule']})")
    return lines


def _cli(args: argparse.Namespace) -> int:
    try:
        if args.verify:
            stored = json.loads(Path(args.verify).read_text(encoding="utf-8"))
            if stored.get("record_format") != FORMAT:
                raise PairedRefused(f"not a {FORMAT} record")
            runs = Path(args.verify).parent
            paths = [runs / f"{stored['sources'][r]['run_id']}.json" for r in ROLES]
            found = compare(Plan.from_json(stored["plan"]), _load(paths[0]), _load(paths[1]))
            differ = [k for k in _VERIFIED if json.loads(json.dumps(found[k])) != stored[k]]
            if not plan_source_holds(stored):
                differ.append("plan_source")
            print(
                f"{stored['run_id']}: "
                + (f"DIFFERS in {', '.join(differ)}" if differ else "re-run gives the same")
            )
            print(plan_line(stored))
            return 1 if differ else 0
        if not args.baseline or not args.candidate:
            raise PairedRefused("--baseline and --candidate are needed")
        plan = PlanFile.read(Path(args.plan))
        record = build(plan, Path(args.baseline), Path(args.candidate))
        path = write(record, Path(args.out_dir))
    except (OSError, ValueError, KeyError) as exc:
        print(f"paired: refused: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {path}")
    print("\n".join(summary_lines(record)))
    return 0


def add_command(sub: Any) -> None:
    parser = sub.add_parser(
        "paired", help="paired bootstrap of two records by a plan (docs/evals/dev-holdout.md)"
    )
    parser.add_argument("--plan", default=str(DEFAULT_PLAN))
    parser.add_argument("--baseline")
    parser.add_argument("--candidate")
    parser.add_argument("--out-dir", default=str(harness.RUNS_DIR))
    parser.add_argument("--verify", metavar="RECORD", help="re-run a comparison record and compare")
    parser.set_defaults(func=_cli)
