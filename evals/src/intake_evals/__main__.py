"""CLI: `python -m intake_evals run|score|winner|gate|gate-ci|gate-changes|...` (from apps/api).

- `run --config CONFIG.json --samples MOD:ATTR --extractor MOD:ATTR [--out-dir DIR] [--no-cache]`:
  CONFIG.json holds the `RunConfig` fields; `--samples` names a zero-argument callable that
  returns the samples; `--extractor` names a zero-argument factory that returns the
  extractor (a callable `Sample -> Prediction`). Writes `docs/runs/eval-<id>.json`.
  If the samples object has `run_fields`, or the extractor a `prepare(samples)` method, what
  they return fills the config's null fields and must agree with the ones it sets
  (`harness.fill_config`); `prepare` runs once, before the timed repeats. An extractor that
  stops the run (`harness.StopRun`, for example a spent daily quota) gets one line on stderr
  naming the failure record written to the out dir (`stopped-eval-<id>.json`, never a result;
  `harness.stopped_record`), no run record and exit 3. The synthetic adversarial set runs the
  same way (`--samples intake_evals.adversarial:samples`, configs
  `evals/configs/adversarial-ollama-*.json`, docs/evals/adversarial.md): its records
  (`eval-adversarial-*.json`) add the injection scores and are never gated or published.
  `--no-cache` turns the model adapters' local call cache off for this run, as
  `INTAKE_EVALS_NO_CALL_CACHE=1` does: every model call is made in the run. Each record says per
  call whether it was made in the run or replayed from the cache (`call_provenance`, follow-up
  87), and the summary prints the counts.
  An Ollama run records the GPU its server runs on (`--gpu TEXT`, else `$INTAKE_EVALS_GPU`;
  Ollama does not report it, follow-up 660) and refuses to start without it; `--gpu` is refused
  for any other provider. A test-split config (purpose "published (test)") refuses to start unless
  it is its provider and model's winner in `evals/configs/winners.json` with `winner_decision`
  equal to the entry's reference, and every cited dev record is in docs/runs (ADR 0014,
  `intake_evals.winners`); a second test-split run of a configuration needs `--rerun-reason TEXT`
  (recorded). These checks run before the samples load (`harness.check_run_config`).
  A config may set `"call_timeout_s"` (1 to 600 s, follow-up 979): this run's per-call timeout in
  place of the extract settings'. It is recorded, and in the call cache key.
  A config may set `"prompt_candidate"` (dev runs only): the run sends that stated edit of the
  extraction prompt (`intake_evals.prompt_candidates`) in place of the default.
- `compare-prompts CONTROL.json CANDIDATE.json`: what changed per document and field between two
  dev records of one model, mode and parse (`intake_evals.prompt_compare`); no model call. With
  `--expect-identical`, the control check: exit 1 if the same prompt gave any other answer. Exit 2
  if they are not comparable.
- `score RECORD.json ...`: re-score recorded predictions offline (no model calls); exit 1 if
  any recomputed result differs from the stored one, 2 if a record is of another metric,
  normalisation or schema version than the code's (not re-scored, `harness.NotRescorable`) or is
  a stopped run's failure record (`harness.StoppedRunRecord`). A stored `call_provenance` that
  its predictions don't give is exit 1 too (compared on the keys this harness knows, so a key a
  later harness adds is not "DIFFERS", follow-up 690); a record without one (written before
  follow-up 87) prints its call provenance as unknown. Every record read prints its provenance line
  (`harness.provenance_line`: calls made in the run vs replayed from the local call cache), one
  that can't be re-scored too, and whether the stored `call_provenance` agrees.
- `winner RECORD.json ...`: apply the ADR 0014 winner rule to one model's screening records
  (plus the rules baseline's); exit 2 without a decision if the records are not comparable
  (`harness.check_comparable`: same dev sample, overlay, versions and schema; one model).
- `gate --baseline RECORD.json --candidate RECORD.json [--tolerance T]`: the 3.4 eval gate
  (`intake_evals.gate`, docs/evals/gate.md): exit 0 pass, 1 a regression or a record whose stored
  results differ from the re-scored ones, 2 refused (not comparable, same run, too few repeats).
- `gate-ci [--config gate.json] [--runs-dir DIR] [--require-dataset]`: the gate as CI runs it
  over docs/runs/: re-scores every eval record, then gates the newest later run of each pinned
  baseline's configuration; prints "skipped: no recorded baseline" when none is pinned. Failure
  records (`stopped-eval-*.json`) are listed as skipped, never scored; exit 2 if one is malformed
  or a test fixture. Each gated record's replayed-call count is printed, and a baseline wholly or
  partly replayed, or of unknown provenance, gets a warning line (never a failure; follow-up 611).
- `publish RECORD.json [--historical] [--allow-replayed]`: copy a re-scored record's summary into
  the database for the /runs accuracy panel, as the importer role (`intake_evals.publish`); exit 2
  if refused, including a record whose calls were not all made in its run (replayed or unknown;
  `--allow-replayed` is refused too until eval_results can carry it, follow-up 690).
  `unpublish RUN_ID --reason TEXT` withdraws one (kept, marked withdrawn; exit 2 if refused).
- `gate-changes --base REF`: warns (exit 0, a workflow warning in Actions) when the diff from
  the merge base with REF changes extraction code (`gate.EXTRACTION_PATHS`) and adds no
  `docs/runs/eval-*.json`; exit 2 if git cannot give the diff (follow-up 103).
- `audit-labels [--splits dev test] [--out-dir DIR] [--exclusions-out PATH --exclusions-version
  V]`: the deterministic CORD v2 label audit (`intake_evals.audit`, docs/evals/label-audit.md):
  writes `docs/runs/label-audit-<id>.json`, and with the two flags the opt-in exclusion list;
  `--verify RECORD` re-runs a record's checks: exit 1 if the findings differ, 2 refused.
  A run config with `"label_exclusions": "<version>"` drops the listed samples before any call
  (`intake_evals.label_exclusions`; null, the default, drops none).
- `grounding-report RECORD.json [--parse-cache DIR] [--parser-version V] [--out-dir DIR]`: the
  validate rules on an image-first or hybrid record's predictions, exact and with OCR tolerance,
  against the cached parsed text (`intake_evals.grounding`, follow-ups 353 and 500): writes
  `docs/runs/grounding-report-<id>.json`; `--verify REPORT [RECORD]` re-runs one: exit 1 if it
  differs, 2 refused. A record whose images were not the dataset's files (`image_source`
  `parse-page-images` or `running-parser-pages`) is refused: the report states that the eval sent
  each CORD PNG as stored (follow-up 220).
- `rule-candidates RECORD.json... [--parse-cache DIR] [--parser-version V] [--out-dir DIR]`: what
  stricter rules would newly send to review, on dev records of the 30-document selection sample
  only (`intake_evals.rule_candidates`, follow-ups 1011, 1012, 1013, 1016): writes
  `docs/runs/rule-candidates-<id>.json`; `--verify REPORT` re-runs one: exit 1 if it differs, 2
  refused.
- `paired --baseline RECORD.json --candidate RECORD.json [--plan PLAN.json] [--out-dir DIR]`: the
  pre-registered paired comparison of two models on the dev holdout (`intake_evals.paired`,
  docs/evals/dev-holdout.md): writes `docs/runs/paired-comparison-<id>.json`; exit 2 if the records
  are not the plan's or not comparable. `--verify RECORD` re-runs one: exit 1 if it differs.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from intake_evals import grounding, label_exclusions
from intake_evals.audit import add_command as add_audit_command
from intake_evals.gate import (
    GATE_CONFIG,
    GateRefused,
    check_changes,
    compare,
    parse_tolerance,
    run_ci,
)
from intake_evals.grounding import add_command as add_grounding_command
from intake_evals.harness import (
    ENV_GPU,
    GPU_PROVIDERS,
    IMAGE_SOURCE_FILE,
    REPO_ROOT,
    RUNS_DIR,
    NotRescorable,
    RunConfig,
    StoppedRunRecord,
    StopRun,
    UnknownVersion,
    call_provenance,
    check_comparable,
    check_gpu,
    check_run_config,
    fill_config,
    image_source_of,
    is_fixture,
    load_record,
    mode_result,
    provenance_line,
    rescore,
    run_eval,
    stopped_record,
    stopped_records,
    summary_lines,
    write_record,
)
from intake_evals.paired import add_command as add_paired_command
from intake_evals.prompt_compare import add_command as add_compare_command
from intake_evals.publish import add_command as add_publish_command
from intake_evals.publish import add_unpublish_command, stored_provenance_agrees
from intake_evals.rule_candidates import add_command as add_candidates_command
from intake_evals.winner import choose


def _resolve(spec: str) -> Any:
    module, sep, attr = spec.partition(":")
    if not sep or not module or not attr:
        raise SystemExit(f"expected MODULE:ATTRIBUTE, got {spec!r}")
    return getattr(importlib.import_module(module), attr)


def _with_gpu(config: RunConfig, flag: str | None) -> RunConfig:
    """The config with the operator's GPU (`--gpu`, else `ENV_GPU`) for an Ollama run (follow-up
    660); a config that names another GPU is refused (`fill_config`). `--gpu` for any other
    provider is refused; the variable is ignored there (it may stay set in a shell). For an Ollama
    run the GPU and where it came from are printed before anything loads, and `ENV_GPU` is set to
    it for the extractor factory, which stores it in each call cache entry it writes."""
    env = os.environ.get(ENV_GPU) or None
    gpu = flag if flag is not None else env
    if config.provider not in GPU_PROVIDERS:
        if flag is not None:
            raise ValueError(
                f"--gpu is recorded only for an Ollama run, not provider {config.provider!r}"
            )
        return config
    if gpu is not None:
        config = fill_config(config, {"gpu": check_gpu(gpu)})
    if config.gpu is not None:
        source = "--gpu" if flag is not None else ENV_GPU if env is not None else "the config"
        print(f"gpu: {config.gpu} (from {source})", file=sys.stderr, flush=True)
        os.environ[ENV_GPU] = config.gpu
    return config


def _run(args: argparse.Namespace) -> int:
    config = RunConfig.from_json(json.loads(Path(args.config).read_text(encoding="utf-8")))
    # Before the samples load or `prepare` parses anything: an Ollama run's GPU, a test-split
    # run's winner decision (`harness.check_run_config`).
    out_dir = Path(args.out_dir)
    try:
        config = _with_gpu(config, args.gpu)
        if args.rerun_reason is not None:
            config = fill_config(config, {"rerun_reason": args.rerun_reason})
        check_run_config(config, out_dir=out_dir)
    except ValueError as exc:
        raise SystemExit(f"{args.config}: {exc}") from exc
    sample_set = _resolve(args.samples)()
    # Opt-in label exclusions (off unless the config names a list; docs/evals/label-audit.md):
    # dropped before `prepare`, so an excluded document is never parsed or sent to a model.
    try:
        samples, excluded = label_exclusions.exclusion_fields(
            config.label_exclusions, config.label_exclusions_sha256, list(sample_set)
        )
    except (label_exclusions.LabelExclusionError, OSError, ValueError) as exc:
        raise SystemExit(f"{args.config}: {exc}") from exc
    if args.no_cache:
        # Before the factory runs: it reads the variable (`adapters.model_extractor`).
        from intake_evals.adapters import ENV_NO_CALL_CACHE

        os.environ[ENV_NO_CALL_CACHE] = "1"
    extractor = _resolve(args.extractor)()
    if config.call_timeout_s is not None:
        # Follow-up 979: before `prepare`, which builds the cache keys and the notes.
        apply = getattr(extractor, "use_call_timeout", None)
        if not callable(apply):
            raise SystemExit(
                f"{args.config}: call_timeout_s is set, but {args.extractor} makes no model call"
                " it could apply to"
            )
        apply(config.call_timeout_s)
    if config.prompt_candidate is not None:
        send = getattr(extractor, "use_prompt_candidate", None)
        if not callable(send):
            raise SystemExit(
                f"{args.config}: prompt_candidate is set, but {args.extractor} sends no prompt"
            )
        send(config.prompt_candidate)
    # Optional hooks (intake_evals.adapters): the samples say which snapshot they came from, and
    # `prepare` does the untimed work (parsing) before the repeats and reports what it used.
    found = [getattr(sample_set, "run_fields", {}), excluded]
    prepare = getattr(extractor, "prepare", None)
    try:
        if callable(prepare):
            found.append(prepare(samples))
        try:
            config = fill_config(config, *found)
        except ValueError as exc:
            raise SystemExit(f"{args.config}: {exc}") from exc
        # Per-sample fields the record stores (the adversarial set's attacks), for the samples
        # kept; none for CORD.
        extra = getattr(sample_set, "sample_fields", None) or {}
        fields = {s.id: extra[s.id] for s in samples if s.id in extra} or None
        record = run_eval(config, samples, extractor, sample_fields=fields, out_dir=out_dir)
    except StopRun as exc:
        # One line, no traceback: the reason, the failure record (follow-up 175; a stop before
        # the repeats, in `prepare`, gets one too), and how to go on when the extractor says
        # (adapters.QuotaExhausted.resume: re-run the same command after the quota resets).
        failure = exc.stopped_record or stopped_record(config, exc, extractor=extractor)
        try:
            written = f"failure record {write_record(failure, Path(args.out_dir))} (not a result)"
        except (OSError, ValueError) as write_error:
            written = f"failure record not written ({write_error})"
        resume = getattr(exc, "resume", "")
        line = f"run stopped, no run record: {exc}; {written}"
        print(f"{line}; to resume, {resume}" if resume else line, file=sys.stderr)
        return 3
    path = write_record(record, Path(args.out_dir))
    print(f"wrote {path}")
    print("\n".join(summary_lines(record)))
    return 0


def _provenance_checked(record: dict[str, Any]) -> bool:
    """Print whether a stored `call_provenance` agrees with the predictions; False if it differs.
    A record without one says so (unknown, never live; follow-up 87)."""
    stored = record.get("call_provenance")
    if stored is None:
        print(f"{record['run_id']}: no stored call_provenance (unknown, not counted as live)")
        return True
    found = call_provenance(record)
    if not stored_provenance_agrees(stored, found):
        print(f"{record['run_id']}: call_provenance DIFFERS from its predictions' calls")
        return False
    if stored == found:
        print(f"{record['run_id']}: stored call_provenance equals its predictions' calls")
    else:  # an older block lacks a key, or a later harness wrote one this one doesn't know
        print(
            f"{record['run_id']}: stored call_provenance agrees with its predictions' calls on"
            " the keys this harness knows (any other key not compared)"
        )
    return True


def _score(args: argparse.Namespace) -> int:
    status = 0
    for name in args.records:
        try:
            record = load_record(Path(name))
        except StoppedRunRecord as exc:
            print(f"score: {exc}")
            status = 2
            continue
        try:
            results, same = rescore(record)
        except (NotRescorable, UnknownVersion) as exc:
            print(f"score: {exc}")
            # Not re-scored, but where its calls came from is still read (follow-up 611).
            print(f"{record['run_id']}: {provenance_line(record)}")
            _provenance_checked(record)  # exit 2 already: not re-scored
            status = 2
            continue
        print("\n".join(summary_lines({**record, "results": results})))
        if not _provenance_checked(record):
            status = max(status, 1)
        if same:
            print(f"{record['run_id']}: re-scored results equal the recorded results")
        else:
            status = max(status, 1)
            changed = sorted(
                k
                for k in results["summary"]
                if results["summary"][k] != record["results"]["summary"].get(k)
            )
            where = ", ".join(changed) or "per-repeat detail"
            print(f"{record['run_id']}: re-scored results DIFFER from the record ({where})")
    return status


def _winner(args: argparse.Namespace) -> int:
    try:
        records = [load_record(Path(name)) for name in args.records]
        check_comparable(records)
        modes = [mode_result(r) for r in records]
        decision = choose(modes)
    except ValueError as exc:  # incomparable records, or a mode name given twice
        print(f"winner: refused: {exc}", file=sys.stderr)
        return 2
    # CLAUDE.md section 4: numbers before the label audit say so wherever they are printed.
    audited = all(r["configuration"].get("labels_audited") is True for r in records)
    marker = "labels audited" if audited else "labels unaudited"
    for m in modes:
        print(
            f"{m.name}: mean {float(m.mean):.4f}, spread {float(m.spread):.4f}, "
            f"median latency {m.median_latency_s:.3f} s ({marker})"
        )
    leaders = ", ".join(decision.leaders)
    print(f"winner: {decision.winner or 'none'} ({decision.reason}); leaders: {leaders}")
    return 0


def _gate(args: argparse.Namespace) -> int:
    try:
        tolerance = parse_tolerance(args.tolerance)
        baseline = load_record(Path(args.baseline))
        candidate = load_record(Path(args.candidate))
        result = compare(baseline, candidate, tolerance)
    except (GateRefused, OSError, ValueError, KeyError) as exc:
        print(f"eval gate: refused: {exc}", file=sys.stderr)
        return 2
    print("\n".join(result.lines))
    return 0 if result.passed else 1


def _grounding_source(args: argparse.Namespace) -> Path | None:
    """The record `grounding-report` would read (RECORD, or the source a `--verify` report
    names); None when it can't be told here (the command itself then refuses)."""
    if args.record:
        return Path(args.record)
    if not args.verify:
        return None
    try:
        report = json.loads(Path(args.verify).read_text(encoding="utf-8"))
        source = report["source"]["path"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return REPO_ROOT / source if isinstance(source, str) else None


def _grounding_report(args: argparse.Namespace) -> int:
    """`grounding-report`, refusing a record whose images were not the dataset's files: the
    report's limits state that the eval sent each CORD PNG as stored, and its classification
    reads the text the record's parse wrote (follow-up 220). Refused here, not in
    `intake_evals.grounding`, whose source is in the reports' `rules_source_sha256` (an edit
    would stop the committed reports from verifying)."""
    path = _grounding_source(args)
    try:
        record = json.loads(path.read_text(encoding="utf-8")) if path is not None else None
    except (OSError, ValueError):
        record = None  # unreadable: the command's own load refuses it
    if isinstance(record, dict) and isinstance(record.get("configuration"), dict):
        source = image_source_of(record)
        if source not in (None, IMAGE_SOURCE_FILE):
            print(
                f"grounding-report: refused: {record.get('run_id')} sent image_source {source},"
                " not the dataset's files; the report is written for records that sent each"
                " CORD PNG as stored (follow-up 220)",
                file=sys.stderr,
            )
            return 2
    return grounding._cli(args)


def _gate_ci(args: argparse.Namespace) -> int:
    runs_dir = Path(args.runs_dir)
    # Failure records of stopped runs (follow-up 175) are not results: `run_ci` reads only
    # `eval-*.json`, and they are named `stopped-eval-*.json`. Say so rather than pass silently.
    try:
        stopped = stopped_records(runs_dir)
    except (OSError, ValueError) as exc:
        print(f"eval gate: refused: {exc}")
        return 2
    fixtures = [r["run_id"] for r in stopped if is_fixture(r)]
    if fixtures:
        print(f"eval gate: refused: test fixtures in {runs_dir}: {', '.join(fixtures)}")
        return 2
    if stopped:
        ids = ", ".join(r["run_id"] for r in stopped)
        print(
            f"eval gate: skipped {len(stopped)} failure record(s) of stopped runs in "
            f"{runs_dir.name}/ (not results; never scored or gated): {ids}"
        )
    return run_ci(Path(args.config), runs_dir, require_dataset=args.require_dataset)


def _gate_changes(args: argparse.Namespace) -> int:
    return check_changes(args.base)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m intake_evals")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run a configuration and write its record")
    run.add_argument("--config", required=True)
    run.add_argument("--samples", required=True)
    run.add_argument("--extractor", required=True)
    run.add_argument("--out-dir", default=str(RUNS_DIR))
    run.add_argument(
        "--gpu",
        help="the GPU model the Ollama server runs on, as you state it (Ollama does not report"
        f" it; follow-up 660): required for an Ollama run unless {ENV_GPU} is set; refused for"
        " any other provider",
    )
    run.add_argument(
        "--rerun-reason",
        help="why a configuration that already has a test-split record runs on the test split"
        " again (recorded); refused when it has none",
    )
    run.add_argument(
        "--no-cache",
        action="store_true",
        help="no local call cache: every model call is made in this run"
        " (as INTAKE_EVALS_NO_CALL_CACHE=1)",
    )
    run.set_defaults(func=_run)
    score = sub.add_parser("score", help="re-score recorded runs offline")
    score.add_argument("records", nargs="+")
    score.set_defaults(func=_score)
    win = sub.add_parser("winner", help="apply the ADR 0014 winner rule to records")
    win.add_argument("records", nargs="+")
    win.set_defaults(func=_winner)
    gate = sub.add_parser("gate", help="fail if a candidate record regresses against a baseline")
    gate.add_argument("--baseline", required=True)
    gate.add_argument("--candidate", required=True)
    gate.add_argument("--tolerance", default="0", help='exact, e.g. "0", "0.01", "1/100"')
    gate.set_defaults(func=_gate)
    gate_ci = sub.add_parser("gate-ci", help="the gate over docs/runs/ (docs/evals/gate.md)")
    gate_ci.add_argument("--config", default=str(GATE_CONFIG))
    gate_ci.add_argument("--runs-dir", default=str(RUNS_DIR))
    gate_ci.add_argument(
        "--require-dataset",
        action="store_true",
        help="skip (printed) instead of gating on stored truth when no CORD snapshot is here",
    )
    gate_ci.set_defaults(func=_gate_ci)
    changes = sub.add_parser(
        "gate-changes", help="warn when extraction changed without a new recorded run"
    )
    changes.add_argument("--base", required=True, help="the ref the change is merged into")
    changes.set_defaults(func=_gate_changes)
    add_compare_command(sub)  # `compare-prompts CONTROL CANDIDATE` (intake_evals.prompt_compare)
    add_publish_command(sub)  # `publish RECORD [--historical]` (intake_evals.publish)
    add_unpublish_command(sub)  # `unpublish RUN_ID --reason TEXT` (intake_evals.publish)
    add_audit_command(sub)  # `audit-labels` (intake_evals.audit)
    add_grounding_command(sub)  # `grounding-report` (intake_evals.grounding)
    # ... refusing records that did not send the dataset's files (`_grounding_report`).
    sub.choices["grounding-report"].set_defaults(func=_grounding_report)
    add_candidates_command(sub)  # `rule-candidates` (intake_evals.rule_candidates)
    add_paired_command(sub)  # `paired --baseline B --candidate C` (intake_evals.paired)
    args = parser.parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    sys.exit(main())
