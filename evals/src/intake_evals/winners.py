"""The recorded Eval 0 winners (`evals/configs/winners.json`, ADR 0014) and the test-split checks
that rest on them.

ADR 0014 keeps the CORD v2 test split unseen until each model's winning mode is chosen on dev.
The maintainer records each choice in `winners.json`: per provider and model, the configuration
name that runs on the test split, the decision's reference (the ADR 0014 note), and the dev
screening records it rests on. `winner_problem` says why a configuration may not run (or be
published) on the test split: no entry for its provider and model, another configuration named,
a `winner_decision` other than the entry's reference, a per-call timeout (`call_timeout_s`) other
than the winner's screening ran under, or a cited record that is missing from
docs/runs or is not that model's dev screening. `earlier_test_runs` lists the test-split records
already written for a configuration: a second attempt needs a recorded reason.

This module reads files only; it imports nothing from the harness, which calls it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

REPO_ROOT: Final = Path(__file__).resolve().parents[3]
WINNERS_FILE: Final = REPO_ROOT / "evals" / "configs" / "winners.json"
DEFAULT_RUNS_DIR: Final = REPO_ROOT / "docs" / "runs"
WINNERS_FORMAT: Final = "eval0-winners-v1"
_RUN_ID: Final = re.compile(r"eval-\d{8}-\d{6}-\d{3}-[0-9a-f]{4}")
_DATE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")
_RUN_FORMAT: Final = "eval-run-v1"  # harness.RECORD_FORMAT (not imported: no cycle)


class WinnersError(ValueError):
    """`winners.json` is missing or malformed."""


@dataclass(frozen=True)
class Winner:
    provider: str
    model_requested: str
    winner: str  # the configuration name that runs on the test split
    reference: str  # the decision, as a test config's `winner_decision` must state it
    decided_on: str
    winner_runs: tuple[str, ...]  # the winner's dev screening records
    other_runs: tuple[str, ...]  # the other modes' dev records the decision cites


def _text(entry: Mapping[str, Any], key: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value or value != value.strip():
        raise WinnersError(f"winners entry: {key} must be a non-empty string")
    return value


def _runs(entry: Mapping[str, Any], key: str, *, required: bool) -> tuple[str, ...]:
    value = entry.get(key)
    if not isinstance(value, list) or (required and not value):
        raise WinnersError(f"winners entry: {key} must be a list of run IDs")
    if not all(isinstance(v, str) and _RUN_ID.fullmatch(v) for v in value):
        raise WinnersError(f"winners entry: {key} holds something that is not an eval run ID")
    if len(set(value)) != len(value):
        raise WinnersError(f"winners entry: {key} names a run twice")
    return tuple(value)


def load_winners(path: Path = WINNERS_FILE) -> dict[tuple[str, str], Winner]:
    """The entries by (provider, model requested). Raises WinnersError."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WinnersError(f"{path.name}: unreadable ({type(exc).__name__})") from None
    if not isinstance(data, Mapping) or data.get("format") != WINNERS_FORMAT:
        raise WinnersError(f"{path.name}: not a {WINNERS_FORMAT} file")
    entries = data.get("winners")
    if not isinstance(entries, list):
        raise WinnersError(f"{path.name}: no winners list")
    found: dict[tuple[str, str], Winner] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise WinnersError(f"{path.name}: an entry is not an object")
        winner = Winner(
            provider=_text(entry, "provider"),
            model_requested=_text(entry, "model_requested"),
            winner=_text(entry, "winner"),
            reference=_text(entry, "reference"),
            decided_on=_text(entry, "decided_on"),
            winner_runs=_runs(entry, "winner_runs", required=True),
            other_runs=_runs(entry, "other_runs", required=False),
        )
        if not _DATE.fullmatch(winner.decided_on):
            raise WinnersError(f"{path.name}: decided_on must be YYYY-MM-DD")
        if set(winner.winner_runs) & set(winner.other_runs):
            raise WinnersError(f"{path.name}: a run is cited as the winner's and as another's")
        key = (winner.provider, winner.model_requested)
        if key in found:
            raise WinnersError(f"{path.name}: two entries for {' '.join(key)}")
        found[key] = winner
    return found


def _read(path: Path) -> Mapping[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, Mapping) else None


def _cited_problem(winner: Winner, runs_dir: Path) -> str | None:
    """Why a cited record does not support the entry, or None."""
    for run_id in (*winner.winner_runs, *winner.other_runs):
        record = _read(runs_dir / f"{run_id}.json")
        if record is None or record.get("run_id") != run_id:
            return f"cited run {run_id} is not in {runs_dir.name}/"
        config = record.get("configuration")
        if (
            record.get("record_format") != _RUN_FORMAT
            or record.get("status") is not None
            or not isinstance(config, Mapping)
        ):
            return f"cited run {run_id} is not a run record"
        if (
            config.get("split") != "dev"
            or config.get("sample_set") is not None  # the dev holdout is not the screening
            or config.get("provider") != winner.provider
            or config.get("model_requested") != winner.model_requested
        ):
            return (
                f"cited run {run_id} is not a dev screening of {winner.provider}"
                f" {winner.model_requested}"
            )
        if run_id in winner.winner_runs and config.get("name") != winner.winner:
            return f"cited winner run {run_id} is configuration {config.get('name')!r}"
    return None


def winner_problem(
    config: Mapping[str, Any],
    *,
    winners_file: Path = WINNERS_FILE,
    runs_dir: Path = DEFAULT_RUNS_DIR,
) -> str | None:
    """Why `config` may not run, or be published, on the test split; None if it may."""
    try:
        winners = load_winners(winners_file)
    except WinnersError as exc:
        return str(exc)
    provider, model = config.get("provider"), config.get("model_requested")
    winner = winners.get((str(provider), str(model)))
    if winner is None:
        return (
            f"no Eval 0 winner is recorded for {provider} {model} in {winners_file.name}"
            " (ADR 0014: the test split stays unseen until the maintainer records one)"
        )
    if config.get("name") != winner.winner:
        return (
            f"the recorded winner for {provider} {model} is {winner.winner!r}, not"
            f" {config.get('name')!r} ({winner.reference})"
        )
    if config.get("winner_decision") != winner.reference:
        return (
            f"winner_decision must equal the recorded decision's reference in"
            f" {winners_file.name}: {winner.reference!r}"
        )
    problem = _cited_problem(winner, runs_dir)
    if problem is not None:
        return problem
    # Longer calls can win on that alone (a cut call is a failed prediction), so the test split
    # runs under the timeout that won; None (left out, and every older record): the settings'.
    for run_id in winner.winner_runs:
        screened = (_read(runs_dir / f"{run_id}.json") or {}).get("configuration", {})
        if screened.get("call_timeout_s") != config.get("call_timeout_s"):
            return (
                f"call_timeout_s is {config.get('call_timeout_s')!r}, but the winner's dev run"
                f" {run_id} ran under {screened.get('call_timeout_s')!r} (None: the extract"
                " settings')"
            )
    return None


def earlier_test_runs(name: str, dataset: str, dirs: Iterable[Path]) -> list[str]:
    """Run IDs of the test-split run records (failure records excluded) of configuration `name`
    on `dataset` already in any of `dirs`."""
    found: set[str] = set()
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in directory.glob("eval-*.json"):
            record = _read(path)
            config = record.get("configuration") if record is not None else None
            if record is None or not isinstance(config, Mapping):
                continue
            if record.get("record_format") != _RUN_FORMAT or record.get("status") is not None:
                continue
            if (config.get("split"), config.get("name"), config.get("dataset")) == (
                "test",
                name,
                dataset,
            ):
                found.add(str(record.get("run_id")))
    return sorted(found)
