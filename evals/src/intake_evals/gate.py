"""The CI eval gate (3.4): does a candidate run record score worse than its baseline?

The rule (docs/evals/gate.md, ADR 0020) is ADR 0014's "A beats B" turned into a regression test.
For each gated metric, with per-repeat values recomputed from each record's stored truth and
predictions (never read from the stored summary):

    drop    = mean(baseline) - mean(candidate)
    allowed = max(spread(baseline), spread(candidate)) + tolerance
    regression if drop > allowed (strictly)

With tolerance 0 that is exactly "the baseline beats the candidate". The gated metrics are the
micro-averaged scalar field accuracy (the winner metric) and the accuracy of each scalar field
on its own (correct / scored for that field). A field with no scored pair in some repeat of either
record has no accuracy there and is reported as not compared; the micro accuracy, which every
spurious value still counts against, is always compared.

Outcomes: `PASS`, `FAIL` (a regression, or a record whose stored results differ from the
re-scored ones), or a refusal (`GateRefused`): the records are not comparable
(`harness.check_same_sample`), were recorded under another metric, normalisation or schema
version than the code's (`harness.version_differences`), are the same run, have fewer than
`MIN_REPEATS` repeats, or score no field. `gate-ci` skips re-scoring a record of a retired
version (`harness.RETIRED_*`), with a warning, instead of failing it: a version bump never forces
an edit of a recorded run. A missing or unknown version is refused (exit 2), never skipped.
Line items and the fully-correct rate are printed, not gated (ADR 0014: they do not decide).
Runs on the synthetic adversarial set (`harness.is_adversarial`, follow-up 87) are never a
baseline or a candidate: `compare` refuses them, `gate-ci` re-scores them (or skips one recorded
under earlier rules, with a warning) and refuses one pinned as a baseline, and `gate-changes`
does not count one as the new recorded run.
Call provenance (follow-up 611): each gated record's model calls are counted from its predictions
(`harness.call_provenance`) and printed, replayed from the local call cache vs made in its run. A
baseline whose calls were wholly or partly replayed, or whose provenance is unknown (every record
written before the call-cache marker), gets a warning line (`eval gate: warning: ...`, a workflow
warning in `gate-ci`), never a failure: the gate re-scores recorded predictions, which a replay
does not change, but a pinned baseline should say whether its outputs were its run's own.
Arithmetic is exact (`Fraction`), so a drop equal to the allowance never fails by float rounding.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from pathlib import Path, PurePosixPath
from typing import Any, Final

from intake_evals.harness import (
    MIN_REPEATS,
    REPO_ROOT,
    RUNS_DIR,
    UnknownVersion,
    call_provenance,
    check_same_sample,
    compute_results,
    is_adversarial,
    is_fixture,
    load_record,
    version_differences,
)
from intake_evals.metrics import SCALAR_FIELDS, fraction_from_json
from intake_schemas.receipt import Receipt

OVERALL: Final = "field_accuracy"
GATE_CONFIG: Final = REPO_ROOT / "evals" / "configs" / "gate.json"
SKIP_NO_BASELINE: Final = "eval gate: skipped: no recorded baseline"
SKIP_NO_DATASET: Final = "eval gate: skipped: dataset not available"


class GateRefused(ValueError):
    """The gate makes no decision (exit 2): the inputs cannot be compared."""


def parse_tolerance(text: str) -> Fraction:
    """An exact tolerance from "0", "0.01" or "1/100"; at least 0 and below 1."""
    try:
        value = Fraction(text)
    except (ValueError, ZeroDivisionError) as exc:
        raise GateRefused(f"tolerance {text!r} is not a number") from exc
    if not 0 <= value < 1:
        raise GateRefused(f"tolerance {text!r} must be at least 0 and below 1")
    return value


def _series(results: Mapping[str, Any]) -> dict[str, list[Fraction | None]]:
    """Per-repeat values of every gated metric, from recomputed results."""
    per_repeat = results["per_repeat"]
    series: dict[str, list[Fraction | None]] = {
        OVERALL: [fraction_from_json(r["field_accuracy"]) for r in per_repeat]
    }
    for name in SCALAR_FIELDS:
        values: list[Fraction | None] = []
        for r in per_repeat:
            counts = r["per_field"][name]
            scored = counts["correct"] + counts["wrong"] + counts["missed"] + counts["spurious"]
            values.append(Fraction(counts["correct"], scored) if scored else None)
        series[name] = values
    return series


@dataclass(frozen=True)
class Comparison:
    """One gated metric. `baseline`/`candidate` are None when some repeat has no value."""

    metric: str
    baseline: tuple[Fraction, ...] | None
    candidate: tuple[Fraction, ...] | None
    tolerance: Fraction

    @staticmethod
    def _mean(v: Sequence[Fraction]) -> Fraction:
        return sum(v, Fraction(0)) / len(v)

    @staticmethod
    def _spread(v: Sequence[Fraction]) -> Fraction:
        return max(v) - min(v)

    @property
    def compared(self) -> bool:
        return self.baseline is not None and self.candidate is not None

    def _pair(self) -> tuple[tuple[Fraction, ...], tuple[Fraction, ...]]:
        if self.baseline is None or self.candidate is None:
            raise ValueError(f"{self.metric} is not compared")
        return self.baseline, self.candidate

    @property
    def drop(self) -> Fraction:
        b, c = self._pair()
        return self._mean(b) - self._mean(c)

    @property
    def allowed(self) -> Fraction:
        b, c = self._pair()
        return max(self._spread(b), self._spread(c)) + self.tolerance

    @property
    def regression(self) -> bool:
        return self.compared and self.drop > self.allowed

    def line(self) -> str:
        if self.baseline is None or self.candidate is None:
            which = [
                n
                for n, v in (("baseline", self.baseline), ("candidate", self.candidate))
                if v is None
            ]
            return (
                f"{self.metric}: not compared (no scored pair in at least one repeat of the "
                f"{' and '.join(which)})"
            )
        b, c = self.baseline, self.candidate
        verdict = "REGRESSION" if self.regression else "ok"
        return (
            f"{self.metric}: baseline mean {float(self._mean(b)):.4f} spread "
            f"{float(self._spread(b)):.4f}; candidate mean {float(self._mean(c)):.4f} spread "
            f"{float(self._spread(c)):.4f}; drop {float(self.drop):.4f}, allowed "
            f"{float(self.allowed):.4f}: {verdict}"
        )


def _optional(values: Sequence[Fraction | None]) -> tuple[Fraction, ...] | None:
    if any(v is None for v in values):
        return None
    return tuple(v for v in values if v is not None)


def labels_marker(records: Iterable[Mapping[str, Any]]) -> str:
    """CLAUDE.md section 4: "labels audited" only when every record's overlay is audited."""
    audited = all(r["configuration"].get("labels_audited") is True for r in records)
    return "labels audited" if audited else "labels unaudited"


def _describe(role: str, record: Mapping[str, Any], results: Mapping[str, Any]) -> str:
    config, s = record["configuration"], results["summary"]
    dirty = "; working tree dirty" if record.get("working_tree_dirty") else ""
    return (
        f"{role}: {record['run_id']} ({config['name']}; {record['purpose']}; split "
        f"{config['split']}; {s['docs']} docs x {s['repeats']} repeats; pipeline "
        f"{record.get('pipeline_sha')}{dirty})"
    )


def _reported(results: Mapping[str, Any]) -> str:
    """Line items and fully correct: printed for the reader, not gated (ADR 0014)."""
    s = results["summary"]
    parts = []
    for key in ("fully_correct", "item_precision", "item_recall"):
        v = s[key]
        parts.append(f"{key} {'undefined' if v is None else format(v['mean']['value'], '.4f')}")
    return f"not gated: {', '.join(parts)}, failed calls {s['failed_calls']}"


def provenance(role: str, record: Mapping[str, Any]) -> tuple[str, str | None]:
    """The record's call-provenance line and, for a baseline wholly or partly replayed or of
    unknown provenance, a warning line (follow-up 611; never a failure)."""
    found = call_provenance(record)
    run_id = record["run_id"]
    unknown = found["predictions_unknown"]
    if found["calls_live"] is None:
        line = (
            f"{role} {run_id}: calls replayed unknown: provenance not recorded (the extractor "
            "did not report its calls, as no record before the call-cache marker does; not "
            "counted as made in the run)"
        )
    else:
        line = (
            f"{role} {run_id}: calls replayed {found['calls_replayed']}, made in the run "
            f"{found['calls_live']}"
        )
        if unknown:
            line += f"; {unknown} prediction(s) not reported (unknown)"
    if role != "baseline":
        return line, None
    if found["calls_live"] is None:
        warning = f"has unknown call provenance for all {found['predictions']} prediction(s)"
    elif found["calls_replayed"] and not found["calls_live"]:
        warning = f"was wholly replayed ({found['calls_replayed']} call(s) from the call cache)"
    elif found["calls_replayed"]:
        total = found["calls_replayed"] + found["calls_live"]
        warning = (
            f"was partly replayed ({found['calls_replayed']} of {total} call(s) from the cache)"
        )
    elif unknown:
        warning = (
            f"has unknown call provenance for {unknown} of {found['predictions']} prediction(s)"
        )
    else:
        return line, None
    return line, (
        f"eval gate: warning: baseline {run_id} {warning}: its outputs may not be its run's "
        "own (not a failure; docs/evals/gate.md)"
    )


@dataclass(frozen=True)
class GateResult:
    passed: bool
    lines: tuple[str, ...]
    # Lines also in `lines` that `gate-ci` raises as workflow warnings (a replayed baseline).
    warnings: tuple[str, ...] = ()


def check_current(records: Iterable[Mapping[str, Any]]) -> None:
    """Refuse records of another metric, normalisation or schema version than the code's."""
    for record in records:
        try:
            differences = version_differences(record)
        except UnknownVersion as exc:
            raise GateRefused(str(exc)) from exc
        if differences:
            raise GateRefused(
                f"{record['run_id']}: recorded under {'; '.join(differences)}; a new version makes "
                "old records incomparable: record a new baseline (docs/evals/gate.md)"
            )


def compare(
    baseline: Mapping[str, Any], candidate: Mapping[str, Any], tolerance: Fraction = Fraction(0)
) -> GateResult:
    """Gate `candidate` against `baseline`. Raises `GateRefused` when no decision can be made."""
    if baseline["run_id"] == candidate["run_id"]:
        raise GateRefused(f"baseline and candidate are the same run ({baseline['run_id']})")
    for record in (baseline, candidate):
        if is_adversarial(record):
            raise GateRefused(
                f"{record['run_id']} is a run on the adversarial set: an injection measurement, "
                "never a gate baseline or candidate"
            )
    try:
        check_same_sample([baseline, candidate])
    except ValueError as exc:
        raise GateRefused(str(exc)) from exc
    check_current([baseline, candidate])
    lines: list[str] = []
    warnings: list[str] = []
    recomputed = []
    stale = []
    for role, record in (("baseline", baseline), ("candidate", candidate)):
        try:
            results = compute_results(record)
        except (ValueError, KeyError) as exc:
            raise GateRefused(f"{record['run_id']}: cannot be re-scored ({exc})") from exc
        if results["summary"]["repeats"] < MIN_REPEATS:
            raise GateRefused(
                f"{record['run_id']}: {results['summary']['repeats']} repeat(s); the gate needs "
                f"at least {MIN_REPEATS} to measure spread"
            )
        lines.append(_describe(role, record, results))
        line, warning = provenance(role, record)
        lines.append(line)
        if warning is not None:
            lines.append(warning)
            warnings.append(warning)
        if results != record["results"]:
            stale.append(record["run_id"])
            lines.append(
                f"{record['run_id']}: re-scored results DIFFER from the stored results (a metric "
                "change without a new metric version, or an edited record)"
            )
        recomputed.append(results)
    base_series, cand_series = (_series(r) for r in recomputed)
    comparisons = [
        Comparison(m, _optional(base_series[m]), _optional(cand_series[m]), tolerance)
        for m in base_series
    ]
    if not comparisons[0].compared:
        raise GateRefused("no scalar field was scored in some repeat: nothing to gate")
    marker = labels_marker([baseline, candidate])
    lines.append(f"rule: drop > max(spread) + tolerance {tolerance} fails ({marker})")
    lines.extend(c.line() for c in comparisons)
    lines.append(f"baseline {_reported(recomputed[0])}")
    lines.append(f"candidate {_reported(recomputed[1])}")
    regressed = [c.metric for c in comparisons if c.regression]
    passed = not regressed and not stale
    if passed:
        verdict = "eval gate: PASS"
    else:
        reasons = [f"regression in {', '.join(regressed)}"] if regressed else []
        reasons += [f"stored results differ for {', '.join(stale)}"] if stale else []
        verdict = f"eval gate: FAIL ({'; '.join(reasons)})"
    lines.append(f"{verdict} ({marker})")
    return GateResult(passed, tuple(lines), tuple(warnings))


# --- the CI wiring (`python -m intake_evals gate-ci`) -----------------------------------------


@dataclass(frozen=True)
class GateConfig:
    """`evals/configs/gate.json`: the tolerance and the pinned baseline run ids."""

    tolerance: Fraction
    baselines: tuple[str, ...]

    @classmethod
    def load(cls, path: Path) -> GateConfig:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            tolerance = parse_tolerance(str(data["tolerance"]))
            baselines = data["baselines"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise GateRefused(f"{path}: not a gate config ({exc})") from exc
        if not isinstance(baselines, list) or not all(isinstance(b, str) for b in baselines):
            raise GateRefused(f"{path}: baselines must be a list of run ids")
        if len(set(baselines)) != len(baselines):
            raise GateRefused(f"{path}: a baseline is listed twice")
        return cls(tolerance, tuple(baselines))


def _key(record: Mapping[str, Any]) -> tuple[str, str, str | None]:
    """What pairs a candidate with a baseline: the configuration name, the split and the sample set
    (the dev holdout's records are never a selection-sample baseline's candidate)."""
    config = record["configuration"]
    return config["name"], config["split"], config.get("sample_set")


def _date(record: Mapping[str, Any]) -> datetime:
    return datetime.fromisoformat(record["date"])


def current_prompt_sha256(config: Mapping[str, Any]) -> str | None:
    """The prompt hash the checked-out code records for a run of `config`'s input mode: the rules
    baseline's config hash for `rules`, else the extract stage's prompt hash of the mode
    (`extract.prompt_hash`, which covers the prompt, schema and limits). None for an input mode
    the code doesn't know, which no record can then match."""
    from intake_api import baseline
    from intake_api.extract import prompt_hash
    from intake_evals.adapters import MODEL_INPUT_MODES

    mode = config.get("input_mode")
    if mode == "rules":
        return baseline.config_hash()
    model_mode = MODEL_INPUT_MODES.get(str(mode))
    return None if model_mode is None else prompt_hash(model_mode)


def _dataset_root() -> Path | None:
    """The unpacked CORD snapshot if this machine has it, else None."""
    from intake_evals.adapters import snapshot_dir

    try:
        path = snapshot_dir()
    except ValueError:
        return None
    return path if path.is_dir() else None


def _truth_problems(records: Sequence[Mapping[str, Any]], root: Path) -> list[str]:
    """Check stored truth against the snapshot and the current overlay, where they match."""
    from intake_evals.cord import CordSplit, load_split

    problems: list[str] = []
    loaded: dict[str, CordSplit | None] = {}
    for r in records:
        config = r["configuration"]
        split = config["split"]
        if split not in loaded:
            try:
                loaded[split] = load_split(split, root=root.parent)
            except FileNotFoundError:
                loaded[split] = None
        cord = loaded[split]
        if cord is None:
            print(f"{r['run_id']}: truth not checked: split {split!r} is not in the snapshot")
            continue
        if (cord.revision, cord.overlay_sha256) != (
            config["dataset_revision"],
            config["overlay_sha256"],
        ):
            print(
                f"{r['run_id']}: truth not checked: recorded on another revision or overlay "
                "than the snapshot and overlay checked out here"
            )
            continue
        truth = {s.id: s.truth for s in cord.samples}
        wrong = [
            s["id"]
            for s in r["samples"]
            if s["id"] not in truth or Receipt.model_validate(s["truth"]) != truth[s["id"]]
        ]
        if wrong:
            problems.append(
                f"{r['run_id']}: stored truth differs from the snapshot for {len(wrong)} sample(s)"
                f" ({', '.join(wrong[:5])}{', ...' if len(wrong) > 5 else ''})"
            )
        else:
            print(
                f"{r['run_id']}: stored truth equals the snapshot's ({len(r['samples'])} samples)"
            )
    return problems


def _notice(message: str) -> None:
    """A visible annotation on the workflow run, so a skip is never a silent pass."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::notice title=eval gate::{message}")


def _warning(message: str) -> None:
    """A warning annotation: a record the gate did not re-score must stand out on the run."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning title=eval gate::{message}")


def run_ci(
    config_path: Path = GATE_CONFIG,
    runs_dir: Path = RUNS_DIR,
    *,
    require_dataset: bool = False,
    dataset_root: Callable[[], Path | None] = _dataset_root,
) -> int:
    """The real gate over docs/runs/: 0 pass or skip (printed), 1 fail, 2 refused."""
    try:
        config = GateConfig.load(config_path)
        paths = sorted(runs_dir.glob("eval-*.json"))
        records = {p: load_record(p) for p in paths}
    except (GateRefused, OSError, ValueError) as exc:
        print(f"eval gate: refused: {exc}")
        return 2
    fixtures = [r["run_id"] for r in records.values() if is_fixture(r)]
    if fixtures:
        print(f"eval gate: refused: test fixtures in {runs_dir}: {', '.join(fixtures)}")
        return 2

    status = 0
    # Every recorded run of the code's metric, normalisation and schema versions re-scores to its
    # stored results, baseline or not (PROJECT.md 3.4). One of a retired version is skipped, with
    # a warning: the code can't score it by its own rules, and records are never edited. A
    # missing or unknown version is refused, never skipped: else an edit of the results plus the
    # version field would pass.
    other_version: set[str] = set()
    for record in records.values():
        try:
            differences = version_differences(record)
        except UnknownVersion as exc:
            print(f"eval gate: FAIL: refused: {exc}")
            return 2
        if differences:
            other_version.add(record["run_id"])
            message = f"{record['run_id']}: recorded under {'; '.join(differences)}: not re-scored"
            print(message)
            _warning(message)
            continue
        try:
            same = compute_results(record) == record["results"]
        except (ValueError, KeyError) as exc:
            print(f"eval gate: refused: {record['run_id']} cannot be re-scored ({exc})")
            return 2
        if not same:
            status = 1
            print(f"{record['run_id']}: re-scored results DIFFER from the stored results")
    adversarial = {r["run_id"] for r in records.values() if is_adversarial(r)}
    if records:
        skipped = (
            f"; {len(other_version)} of another version not re-scored" if other_version else ""
        )
        never = f"; {len(adversarial)} on the adversarial set, never gated" if adversarial else ""
        print(
            f"eval gate: re-scored {len(records) - len(other_version)} eval record(s) in "
            f"{runs_dir.name}/{skipped}{never}"
        )

    if not config.baselines:
        message = (
            f"{SKIP_NO_BASELINE} ({config_path.name} lists none; {len(records)} eval-* records)"
        )
        print(message)
        _notice(message)
        return status

    by_id = {r["run_id"]: r for r in records.values()}
    missing = [b for b in config.baselines if b not in by_id]
    if missing:
        print(f"eval gate: refused: baseline(s) not in {runs_dir}: {', '.join(missing)}")
        return 2
    pinned_adversarial = [b for b in config.baselines if b in adversarial]
    if pinned_adversarial:
        print(
            "eval gate: refused: adversarial-set run(s) pinned as a baseline (an injection "
            f"measurement, never gated): {', '.join(pinned_adversarial)}"
        )
        return 2
    baselines = [by_id[b] for b in config.baselines]
    keys = [_key(b) for b in baselines]
    if len(set(keys)) != len(keys):
        print("eval gate: refused: two baselines share a configuration name, split and sample set")
        return 2

    root = dataset_root()
    if root is None:
        if require_dataset:
            message = f"{SKIP_NO_DATASET} (--require-dataset; no CORD snapshot on this machine)"
            print(message)
            _notice(message)
            return status
        print(
            "eval gate: truth labels as stored in the records (no CORD snapshot here, so not "
            "checked against the dataset)"
        )

    refused = False
    for base in baselines:
        later = [
            r
            for r in records.values()
            if _key(r) == _key(base)
            and r["run_id"] != base["run_id"]
            and _date(r) > _date(base)
            and r["run_id"] not in adversarial
        ]
        if not later:
            done = "not re-scored" if base["run_id"] in other_version else "re-scored only"
            print(
                f"eval gate: baseline {base['run_id']} ({base['configuration']['name']}, "
                f"{base['configuration']['split']}): no later run of this configuration; {done}"
            )
            # Pinned all the same: say where its calls came from (follow-up 611).
            line, warning = provenance("baseline", base)
            print(line)
            if warning is not None:
                print(warning)
                _warning(warning)
            continue
        # The candidate is a run of the code as checked out: a later run recorded under another
        # prompt (a control run of the old prompt, say) is not what this commit extracts with,
        # so gating it would certify the wrong record (review of 2026-12-31, M1).
        current = current_prompt_sha256(base["configuration"])
        current_runs = [r for r in later if r["configuration"].get("prompt_sha256") == current]
        if not current_runs:
            others = ", ".join(sorted(r["run_id"] for r in later))
            message = (
                f"eval gate: baseline {base['run_id']} ({base['configuration']['name']}, "
                f"{base['configuration']['split']}): no later run under the current prompt "
                f"(sha256 {(current or 'unknown')[:12]}); {len(later)} later run(s) under another "
                f"prompt not gated ({others}); re-scored only"
            )
            print(message)
            _notice(message)
            continue
        candidate = max(current_runs, key=lambda r: (_date(r), r["run_id"]))
        try:
            # Before the truth check, which reads stored truth with the current schema.
            check_current([base, candidate])
        except GateRefused as exc:
            refused = True
            print(f"eval gate: refused: {exc}")
            continue
        if root is not None:
            for problem in _truth_problems([base, candidate], root):
                status = 1
                print(problem)
        try:
            result = compare(base, candidate, config.tolerance)
        except GateRefused as exc:
            refused = True
            print(f"eval gate: refused: {exc}")
            continue
        print("\n".join(result.lines))
        for warning in result.warnings:
            _warning(warning)
        if not result.passed:
            status = 1
    return 2 if refused else status


# --- extraction changes without a recorded run (follow-up 103) ------------------------------

# Files whose change can move a recorded score: the prompt and provider calls, the rules
# baseline, the receipt schema, the code that turns Docling's document into parsed text, and
# the parser image (its base image and apt-installed tesseract-ocr, and the model manifest),
# which changes OCR text. The metric and normaliser are left out: `gate-ci` re-scores every
# record of their version with them already, and a version bump comes with a new run.
EXTRACTION_PATHS: Final = (
    "apps/api/src/intake_api/extract.py",
    "apps/api/src/intake_api/providers.py",
    "apps/api/src/intake_api/baseline.py",
    "apps/api/src/intake_api/rules.py",  # the baseline uses its amount parsing
    "apps/api/src/intake_api/parse.py",
    "apps/parser/src/intake_parser/child.py",
    # The parser image: Dependabot moves its base-image digest weekly (tesseract-ocr comes from
    # that image's apt), and the manifest pins the models Docling's OCR and layout use.
    "apps/parser/Dockerfile",
    "apps/parser/models.sha256",
    "packages/schemas/src/intake_schemas/receipt.py",
    # Locked dependencies: a Docling bump changes parsed text, a provider SDK bump model calls.
    "apps/parser/uv.lock",
    "apps/api/uv.lock",
)
NEW_RUN_GLOB: Final = "docs/runs/eval-*.json"
# A run on the adversarial set measures prompt injection, not the extraction's accuracy.
ADVERSARIAL_RUN_GLOB: Final = "docs/runs/eval-adversarial-*.json"
WARN_UNRECORDED: Final = "eval gate: warning: extraction changed without a new recorded run"

GitDiff = Callable[[str], list[tuple[str, str]]]


def git_diff(base: str) -> list[tuple[str, str]]:
    """(status letter, path) for every file changed from the merge base with `base` to HEAD."""
    if base.startswith("-"):
        raise ValueError(f"{base!r} is not a ref")  # never let it be read as a git option
    out = subprocess.run(  # noqa: S603 (a fixed argv; `base` is one argument, not an option)
        ["git", "diff", "--name-status", "--no-renames", f"{base}...HEAD"],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    changes = []
    for line in out.splitlines():
        status, _, path = line.partition("\t")
        if path:
            changes.append((status[:1], path))
    return changes


def gateable_sample(path: str) -> bool:
    """Whether the checked-out record at `path` (from the repo root) is a run on a split or on its
    selection sample, which the gate can pair with a baseline: not on another sample set (the dev
    holdout, docs/evals/dev-holdout.md), nor with a prompt candidate, which is not the prompt the
    extract stage runs (docs/evals/prompt-candidates.md). False for a file that does not read as
    a record."""
    try:
        record = json.loads((REPO_ROOT / path).read_text(encoding="utf-8"))
        config = record["configuration"]
        return config.get("sample_set") is None and config.get("prompt_candidate") is None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def unrecorded_extraction_changes(
    changes: Iterable[tuple[str, str]], gateable: Callable[[str], bool] = gateable_sample
) -> list[str]:
    """The extraction files changed when no eval record was added; empty otherwise.

    Any added `docs/runs/eval-*.json` counts as the new run, except a run on the adversarial set
    (`eval-adversarial-*.json`), on the dev holdout or with a prompt candidate (the last two are
    read from the record, `gateable_sample`), which the gate pairs with no baseline. Which
    configuration it ran is the PR review's call (docs/evals/gate.md): this only catches the PR
    that recorded none.
    """
    changes = list(changes)
    if any(
        status == "A"
        and PurePosixPath(path).match(NEW_RUN_GLOB)
        and not PurePosixPath(path).match(ADVERSARIAL_RUN_GLOB)
        and gateable(path)
        for status, path in changes
    ):
        return []
    return sorted({path for _, path in changes if path in EXTRACTION_PATHS})


def check_changes(base: str, diff: GitDiff = git_diff) -> int:
    """A warning, never a failure (ADR 0020 gates recorded runs only): 0, or 2 if git can't
    say what changed."""
    try:
        changes = diff(base)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:  # no git, a bad ref
        print(f"eval gate: changes not checked: git diff against {base!r} failed ({exc})")
        return 2
    changed = unrecorded_extraction_changes(changes)
    if not changed:
        print("eval gate: no extraction change without a recorded run")
        return 0
    message = (
        f"{WARN_UNRECORDED} ({', '.join(changed)}): record a run of each configuration it "
        "affects (docs/evals/running.md), or say in the PR why the score can't move"
    )
    print(message)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning title=eval gate::{message}")
    return 0
