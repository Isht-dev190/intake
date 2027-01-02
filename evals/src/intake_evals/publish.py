"""Publish an eval run record's summary into the database for the /runs accuracy panel (S4.6,
follow-up 97): `python -m intake_evals publish RECORD.json [--historical] [--allow-replayed]` (from
apps/api).

The UI reads the database only (CLAUDE.md §5) and eval results are run records in
`docs/runs/`, so this copies one record's summary into `eval_results` (migration 0024) as the
`importer` role (`load_settings("importer")`, the role that loads public datasets). Every value
is copied from the record, never computed afresh: the one computation is the harness's own
re-score (`harness.rescore`), which must give back exactly the results the record stores.

Refused (exit 2, nothing written; `PublishRefused`):
- a stopped run's failure record (`stopped-eval-*`), or any file that is not an `eval-run-v1`
  record;
- a run that used opt-in label exclusions (`configuration.label_exclusions`): the table and
  the page can't show them yet (follow-up 188);
- a run on the dev holdout (`configuration.sample_set`): the table and the page have no place to
  say which dev documents a run took (docs/evals/dev-holdout.md);
- a test fixture (`harness.is_fixture`), a run on the adversarial set (`harness.is_adversarial`:
  an injection measurement, not an accuracy result), or a purpose its split does not allow
  (`harness.PURPOSE_FOR_SPLIT`), or fewer than `harness.MIN_REPEATS` repeats;
- a record whose re-scored results differ from its stored ones, or that names an unknown version;
- a record of a retired metric, normalisation or schema version, unless `--historical` says so
  (it is then published without a re-score, which the current code cannot do, and the row and
  the page say it is historical); `--historical` on a current record is refused too;
- a record that is not traceable: not a file in `docs/runs/` named `<run_id>.json`, not
  committed with no local change, or with no row in the PROJECT.md results registry (§12);
- a record whose model calls were not all made in its run (follow-up 611): any call replayed from
  the local call cache, or any prediction that does not say (`harness.call_provenance`; every
  record written before the call-cache marker is unknown, never live), or a stored
  `call_provenance` its predictions don't give (compared on the keys this harness knows,
  `stored_provenance_agrees`). `--allow-replayed` would publish such a record
  with the fact on its row, but `eval_results` has no column that can carry it, so with the flag
  it is refused too, with that reason (follow-up 690: a migration adding the counts is the
  maintainer's call). A record with no model call at all (the rules baseline, `calls: []` on
  every prediction) is live in this sense: nothing was replayed.

Idempotent by run ID and the sha256 of the record file's bytes: the same record again writes
nothing (exit 0, "unchanged"); another file with the same run ID is refused (exit 2). The same
record of a withdrawn result also writes nothing, but exits 2 and says when and why it was
withdrawn: publishing again never brings a withdrawn result back on the page.

`python -m intake_evals unpublish RUN_ID --reason TEXT` (follow-up 204, migration 0025)
withdraws a published result later found wrong: the row is kept, marked withdrawn with the
reason, and the /runs panel no longer lists it by default. Nothing is deleted, and a
withdrawal is final: a second one changes nothing (exit 0, "already withdrawn"). A run ID that
was never published, or a reason the table refuses (1 to 500 characters of plain text), is
refused (exit 2). A corrected result is a new run with a new ID, published as usual.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import subprocess
import sys
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from intake_evals import winners
from intake_evals.harness import (
    MIN_REPEATS,
    PURPOSE_FOR_SPLIT,
    RECORD_FORMAT,
    REPO_ROOT,
    RUNS_DIR,
    NotRescorable,
    StoppedRunRecord,
    UnknownVersion,
    call_provenance,
    is_adversarial,
    is_fixture,
    is_stopped,
    rescore,
    version_differences,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

REGISTRY: Final = REPO_ROOT / "docs" / "PROJECT.md"
SERVICE: Final = "importer"


class PublishRefused(ValueError):
    """The record can't be published; nothing was written."""


def record_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _versions(record: Mapping[str, Any], historical: bool) -> None:
    try:
        differences = version_differences(record)
    except UnknownVersion as exc:
        raise PublishRefused(str(exc)) from exc
    if differences and not historical:
        raise PublishRefused(
            f"{record.get('run_id')}: recorded under {'; '.join(differences)}: the current code "
            "can't re-score it; pass --historical to publish it marked as historical"
        )
    if historical and not differences:
        raise PublishRefused(
            f"{record.get('run_id')}: --historical is for records of a retired version; this "
            "one is current and is published re-scored"
        )


def _rescored(record: Mapping[str, Any]) -> None:
    try:
        _, same = rescore(record)
    except (NotRescorable, UnknownVersion, StoppedRunRecord) as exc:
        raise PublishRefused(str(exc)) from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise PublishRefused(
            f"{record.get('run_id')}: the record can't be re-scored: {exc}"
        ) from exc
    if not same:
        raise PublishRefused(
            f"{record.get('run_id')}: the re-scored results differ from the stored ones: the "
            "record was edited or the scoring changed without a version bump"
        )


# Why `--allow-replayed` can't publish yet: no `eval_results` column (migrations 0024, 0025) can
# say that a row's outputs were replayed, so the page would show it as a run's own calls.
NO_PROVENANCE_COLUMN: Final = (
    "--allow-replayed is refused for now: eval_results has no column that can carry call "
    "provenance, so the published row would read as made in its run (follow-up 690)"
)


def stored_provenance_agrees(stored: Any, found: Mapping[str, Any]) -> bool:
    """Whether a stored `call_provenance` block agrees with the recomputed one on the keys this
    harness knows (`found`'s) that the block holds (follow-up 690): a key the harness adds
    later doesn't make an older record's block differ, and a key a later harness wrote that this
    one doesn't know is not compared (what publish and the gate decide comes from the
    recomputed counts only). A block that is not a mapping, or that holds none of the known keys
    (nothing in it can be checked), does differ."""
    if not isinstance(stored, Mapping):
        return False
    known = [key for key in found if key in stored]
    return bool(known) and all(stored[key] == found[key] for key in known)


def _calls_well_formed(record: Mapping[str, Any]) -> bool:
    """Every reported call is a mapping whose `cached` is a bool: a call whose `cached` is missing
    or null would read as made in the run (`harness.call_provenance`), and unknown is never live.
    The writer always writes a bool, so only an edited record fails this."""
    for rep in record["repeats"]:
        for p in rep["predictions"]:
            calls = p.get("calls")
            if isinstance(calls, list) and not all(
                isinstance(c, Mapping) and isinstance(c.get("cached"), bool) for c in calls
            ):
                return False
    return True


def replayed_problem(record: Mapping[str, Any]) -> str | None:
    """Why the record's model calls are not all its run's own (follow-up 611), or None.

    Recomputed from the predictions (`harness.call_provenance`); a prediction that does not say
    where its calls came from is unknown, never live. A stored `call_provenance` that the
    predictions don't give is a problem too. Raises `PublishRefused` on a malformed record,
    including a call whose `cached` is not a bool."""
    run_id = record.get("run_id")
    try:
        found = call_provenance(record)
        well_formed = _calls_well_formed(record)
    except StoppedRunRecord as exc:
        raise PublishRefused(str(exc)) from exc
    except (KeyError, TypeError, AttributeError) as exc:
        raise PublishRefused(
            f"{run_id}: malformed record (its predictions' calls: {type(exc).__name__})"
        ) from exc
    if not well_formed:
        raise PublishRefused(
            f"{run_id}: malformed record (a model call whose `cached` is not true or false)"
        )
    stored = record.get("call_provenance")
    if stored is not None and not stored_provenance_agrees(stored, found):
        return "its stored call_provenance differs from its predictions' calls"
    if found["predictions_unknown"]:
        return (
            f"{found['predictions_unknown']} of {found['predictions']} prediction(s) don't say "
            "where their model calls came from (the extractor did not report its calls; every "
            "record written before the call-cache marker, follow-up 87): unknown, not counted as "
            "made in the run"
        )
    if found["calls_replayed"]:
        dates = ", ".join(found["replayed_call_dates"]) or "dates not recorded"
        total = found["calls_replayed"] + found["calls_live"]
        return (
            f"{found['calls_replayed']} of {total} model call(s) were replayed from the local "
            f"call cache (made on UTC dates: {dates})"
        )
    return None


def _provenance(record: Mapping[str, Any], allow_replayed: bool) -> None:
    problem = replayed_problem(record)
    if problem is None:
        return
    run_id = record.get("run_id")
    if allow_replayed:
        raise PublishRefused(f"{run_id}: {problem}; {NO_PROVENANCE_COLUMN}")
    raise PublishRefused(
        f"{run_id}: {problem}; a published result needs every model call made in its run: "
        "record a new run with `run --no-cache` (--allow-replayed can't publish it yet either, "
        "follow-up 690)"
    )


def published_row(
    record: Mapping[str, Any], sha256: str, *, historical: bool, allow_replayed: bool = False
) -> dict[str, Any]:
    """The `eval_results` row for a record, every value copied from it. Raises `PublishRefused`."""
    run_id = record.get("run_id")
    if is_stopped(record):
        raise PublishRefused(f"{run_id} is the failure record of a stopped run: not a result")
    if record.get("record_format") != RECORD_FORMAT:
        raise PublishRefused(f"{run_id}: not an {RECORD_FORMAT} record")
    try:
        config = record["configuration"]
        summary = record["results"]["summary"]
        per_repeat = record["results"]["per_repeat"]
        if is_fixture(record):
            raise PublishRefused(f"{run_id} is a test fixture: never a result")
        if is_adversarial(record):
            raise PublishRefused(
                f"{run_id} is a run on the adversarial set: an injection measurement, not an "
                "accuracy result; eval_results has no place for it"
            )
        # Opt-in label exclusions drop samples before a run, and eval_results has no column or
        # mark for them, so such a run would read as one on the full sample (CLAUDE.md §4).
        # Refused until exclusions are accepted (follow-up 188) and the table and page show them.
        if config.get("label_exclusions") is not None or (
            config.get("label_exclusions_sha256") is not None
        ):
            raise PublishRefused(
                f"{run_id}: the run used label exclusions, which the published row can't show "
                "yet (follow-up 188)"
            )
        # The same for a run with its own per-call timeout (follow-up 1001): over 140 s it counts
        # answers the extract worker would have cut, and nothing on the page would say so.
        if config.get("call_timeout_s") is not None:
            raise PublishRefused(
                f"{run_id}: the run set its own per-call timeout (call_timeout_s), which the"
                " published row can't show yet (follow-up 1001)"
            )
        if config.get("sample_set") is not None:
            raise PublishRefused(
                f"{run_id}: a run on sample set {config['sample_set']!r}, which the published row"
                " can't show: it would read as a run on the selection sample"
            )
        if config.get("prompt_candidate") is not None:
            raise PublishRefused(
                f"{run_id}: the run sent a prompt candidate, not the extract stage's prompt"
            )
        split, purpose = config["split"], record["purpose"]
        if PURPOSE_FOR_SPLIT.get(split) != purpose or config.get("purpose") != purpose:
            raise PublishRefused(f"{run_id}: purpose {purpose!r} is not the {split!r} split's")
        if split == "test":
            # ADR 0014: a published test-split row is a recorded winner's (or the rules
            # baseline's) run, as `harness.check_run_config` required before it ran.
            problem = winners.winner_problem(config)
            if problem is not None:
                raise PublishRefused(f"{run_id}: not a recorded winner's test-split run: {problem}")
        _versions(record, historical)
        if not historical:
            _rescored(record)
        _provenance(record, allow_replayed)
        repeats = len(record["repeats"])
        if repeats < MIN_REPEATS or summary["repeats"] != repeats or len(per_repeat) != repeats:
            raise PublishRefused(
                f"{run_id}: {repeats} repeat(s); a published result needs at least {MIN_REPEATS}"
            )
        if summary["docs"] != len(record["samples"]):
            raise PublishRefused(f"{run_id}: the summary's document count is not the sample's")
        run_date = datetime.fromisoformat(record["date"])
        if run_date.tzinfo is None:
            raise PublishRefused(f"{run_id}: the record's date has no time zone")
        row = {
            "run_id": run_id,
            "record_sha256": sha256,
            "run_date": run_date,
            "purpose": purpose,
            "split": split,
            "config_name": config["name"],
            "provider": config["provider"],
            "model_requested": config.get("model_requested"),
            "model_digest_requested": config.get("model_digest_requested"),
            "models_served": list(summary["model_served"]),
            "input_mode": config["input_mode"],
            "thinking": bool(config["thinking"]),
            "prompt_sha256": config.get("prompt_sha256"),
            "parser_version": config.get("parser_version"),
            "pipeline_sha": record["pipeline_sha"],
            "working_tree_dirty": record["working_tree_dirty"] is not False,
            "metric_version": record["metric_version"],
            "normalisation_version": record["normalisation_version"],
            "schema_version": record["schema"]["version"],
            "schema_sha256": record["schema"]["sha256"],
            "dataset": config["dataset"],
            "dataset_revision": config.get("dataset_revision"),
            "overlay_version": config.get("overlay_version"),
            # CLAUDE.md §4: anything but an explicit True is unaudited.
            "labels_audited": config.get("labels_audited") is True,
            "sample_count": summary["docs"],
            "repeats": repeats,
            "field_accuracy": summary["field_accuracy"],
            "fully_correct": summary["fully_correct"],
            "field_accuracy_per_repeat": [
                {"repeat": r["repeat"], "field_accuracy": r["field_accuracy"]} for r in per_repeat
            ],
            "failed_calls": summary["failed_calls"],
            "historical": historical,
        }
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, PublishRefused):
            raise
        raise PublishRefused(f"{run_id}: malformed record ({type(exc).__name__}: {exc})") from exc
    _check_shapes(row)
    return row


def _check_shapes(row: Mapping[str, Any]) -> None:
    """The row as the API will serve it: refuse here what `GET /runs/evals` could not read."""
    from pydantic import ValidationError

    from intake_api.eval_results import PUBLISHED_COLUMNS, RateSpread, RepeatRate

    if set(row) != PUBLISHED_COLUMNS:
        raise PublishRefused(f"{row['run_id']}: the row's columns are not the table's")
    try:
        for key in ("field_accuracy", "fully_correct"):
            if row[key] is not None:
                RateSpread.model_validate(row[key])
        for rate in row["field_accuracy_per_repeat"]:
            RepeatRate.model_validate(rate)
    except ValidationError as exc:
        raise PublishRefused(f"{row['run_id']}: a rate is not in the record format") from exc


# -- traceability -------------------------------------------------------------------------


def git_unchanged(path: Path) -> bool:
    """The file is tracked by git and has no change against HEAD (staged or not)."""
    try:
        relative = path.resolve().relative_to(REPO_ROOT)
    except ValueError:
        return False
    for command in (
        ["git", "ls-files", "--error-unmatch", "--", str(relative)],
        ["git", "diff", "--quiet", "HEAD", "--", str(relative)],
    ):
        try:
            done = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, check=False)  # noqa: S603
        except OSError:
            return False
        if done.returncode != 0:
            return False
    return True


def in_registry(run_id: str, registry: Path = REGISTRY) -> bool:
    """The PROJECT.md results registry (§12) has a row for this run ID."""
    prefix = f"| {run_id} |"
    return any(
        line.startswith(prefix) for line in registry.read_text(encoding="utf-8").splitlines()
    )


def check_traceable(
    path: Path,
    run_id: str,
    *,
    runs_dir: Path = RUNS_DIR,
    registered: Callable[[str], bool] = in_registry,
    committed: Callable[[Path], bool] = git_unchanged,
) -> None:
    """Refuse a record whose numbers would not trace to a recorded run (CLAUDE.md §4)."""
    if path.resolve().parent != runs_dir.resolve() or path.name != f"{run_id}.json":
        raise PublishRefused(f"{path}: a published record is {runs_dir}/<run_id>.json")
    if not committed(path):
        raise PublishRefused(f"{path}: not committed, or changed since the last commit")
    if not registered(run_id):
        raise PublishRefused(f"{run_id}: no row in the PROJECT.md results registry (§12)")


def load_for_publish(
    path: Path,
    *,
    historical: bool = False,
    allow_replayed: bool = False,
    runs_dir: Path = RUNS_DIR,
    registered: Callable[[str], bool] = in_registry,
    committed: Callable[[Path], bool] = git_unchanged,
) -> dict[str, Any]:
    """Read, check and convert one record file: the row to insert. Raises `PublishRefused`."""
    try:
        data = path.read_bytes()
        record = json.loads(data.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PublishRefused(f"{path}: can't read a JSON record ({type(exc).__name__})") from exc
    if not isinstance(record, dict):
        raise PublishRefused(f"{path}: not a JSON object")
    row = published_row(
        record, record_sha256(data), historical=historical, allow_replayed=allow_replayed
    )
    check_traceable(
        path, str(row["run_id"]), runs_dir=runs_dir, registered=registered, committed=committed
    )
    return row


# -- the write ----------------------------------------------------------------------------


# How `publish_row` starts its answer for a withdrawn result's record (`_run` exits 2 on it).
WITHDRAWN_PREFIX: Final = "unchanged (withdrawn"


async def publish_row(sessions: async_sessionmaker[AsyncSession], row: dict[str, Any]) -> str:
    """Insert in one transaction: "inserted", "unchanged", or for a withdrawn result's record
    "unchanged (withdrawn <date>: <reason>; not shown)". Raises `PublishRefused` when the run ID
    is already published from another file, or when a table CHECK refuses a value the record
    holds (an identifier, hash or count `_check_shapes` does not repeat)."""
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    from intake_api.eval_results import PublishConflictError, eval_results, insert_result

    try:
        async with sessions() as session, session.begin():
            outcome = await insert_result(session, row)
            if outcome != "withdrawn":
                return outcome
            when, reason = (
                await session.execute(
                    select(eval_results.c.withdrawn_at, eval_results.c.withdrawn_reason).where(
                        eval_results.c.run_id == row["run_id"]
                    )
                )
            ).one()
            return f"{WITHDRAWN_PREFIX} {when:%Y-%m-%d}: {reason}; not shown)"
    except PublishConflictError as exc:
        raise PublishRefused(str(exc)) from exc
    except IntegrityError as exc:
        constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
        raise PublishRefused(
            f"{row.get('run_id')}: the database refused the row (constraint {constraint}): a "
            "record value is not in the table's format; nothing was written"
        ) from exc


async def _publish(row: dict[str, Any]) -> str:
    from intake_api.db import create_engine
    from intake_api.settings import load_settings
    from intake_api.tenancy import session_factory

    engine = create_engine(load_settings(SERVICE).database_url)
    try:
        return await publish_row(session_factory(engine), row)
    finally:
        await engine.dispose()


def _run(args: argparse.Namespace) -> int:
    try:
        row = load_for_publish(
            Path(args.record), historical=args.historical, allow_replayed=args.allow_replayed
        )
        # psycopg's async driver needs a selector loop on Windows (as in intake_api.importer).
        loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
        outcome = asyncio.run(_publish(row), loop_factory=loop_factory)
    except PublishRefused as exc:
        print(f"publish: refused: {exc}", file=sys.stderr)
        return 2
    if outcome.startswith(WITHDRAWN_PREFIX):
        # Nothing written, but the result is not on the page: a script must notice.
        print(f"{row['run_id']}: {outcome}", file=sys.stderr)
        return 2
    labels = "labels audited" if row["labels_audited"] else "labels unaudited"
    kind = "historical, not re-scored" if row["historical"] else "re-scored, results unchanged"
    print(f"{row['run_id']}: {outcome} ({kind}; {labels}; sha256 {row['record_sha256']})")
    return 0


# -- withdrawal ---------------------------------------------------------------------------


async def unpublish_row(
    sessions: async_sessionmaker[AsyncSession], run_id: str, reason: str
) -> str:
    """Withdraw one published result in one transaction: "withdrawn" or "already withdrawn".
    Raises `PublishRefused` for a run that was never published or a reason the table refuses."""
    from intake_api.eval_results import withdraw_result

    try:
        async with sessions() as session, session.begin():
            outcome = await withdraw_result(session, run_id, reason)
    except ValueError as exc:
        raise PublishRefused(f"{run_id}: {exc}") from exc
    if outcome == "not_published":
        raise PublishRefused(f"{run_id}: not published; nothing to withdraw")
    return "withdrawn" if outcome == "withdrawn" else "already withdrawn"


async def _unpublish(run_id: str, reason: str) -> str:
    from intake_api.db import create_engine
    from intake_api.settings import load_settings
    from intake_api.tenancy import session_factory

    engine = create_engine(load_settings(SERVICE).database_url)
    try:
        return await unpublish_row(session_factory(engine), run_id, reason)
    finally:
        await engine.dispose()


def _run_unpublish(args: argparse.Namespace) -> int:
    from intake_api.eval_results import reason_problem

    problem = reason_problem(args.reason)
    if problem is not None:  # before any connection
        print(f"unpublish: refused: {args.run_id}: {problem}", file=sys.stderr)
        return 2
    try:
        loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
        outcome = asyncio.run(_unpublish(args.run_id, args.reason), loop_factory=loop_factory)
    except PublishRefused as exc:
        print(f"unpublish: refused: {exc}", file=sys.stderr)
        return 2
    print(f"{args.run_id}: {outcome} (the row is kept; the /runs panel hides it by default)")
    return 0


def add_unpublish_command(sub: Any) -> None:
    """Register `unpublish` on the CLI's subparsers (`intake_evals.__main__`)."""
    cmd = sub.add_parser(
        "unpublish", help="withdraw a published result (kept, marked withdrawn with a reason)"
    )
    cmd.add_argument("run_id", help="eval-<id>")
    cmd.add_argument("--reason", required=True, help="why, in plain text (the page shows it)")
    cmd.set_defaults(func=_run_unpublish)


def add_command(sub: Any) -> None:
    """Register `publish` on the CLI's subparsers (`intake_evals.__main__`)."""
    cmd = sub.add_parser("publish", help="copy a re-scored record's summary into the database")
    cmd.add_argument("record", help="docs/runs/eval-<id>.json")
    cmd.add_argument(
        "--historical",
        action="store_true",
        help="publish a record of a retired version without a re-score, marked historical",
    )
    cmd.add_argument(
        "--allow-replayed",
        action="store_true",
        help="refused until eval_results has a column that can carry call provenance (follow-up"
        " 690): a record with calls replayed from the call cache or of unknown provenance is"
        " refused (exit 2, nothing written) with or without this flag; on a record whose calls"
        " were all made in its run the flag changes nothing",
    )
    cmd.set_defaults(func=_run)
