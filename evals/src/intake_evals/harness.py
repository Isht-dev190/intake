"""Run one configuration over samples with N repeats, write the run record, re-score it offline.

The run record (`docs/runs/eval-<id>.json`) holds everything PROJECT.md §6 lists: the
configuration (model requested, source and digest; input mode; thinking; prompt hash; parser
version; split, overlay version and sha256, whether its labels are audited, sample seed), the
served model(s) the provider reported, date, pipeline git SHA and dirty flag, the schema hash,
the truth for every sample (CORD v2 labels mapped to the receipt schema, CC BY 4.0, with the
attribution of docs/evals/dataset.md), every prediction of every repeat, and the
results computed from them. `rescore` recomputes the results from the stored truth and
predictions alone, with no model call: the basis of the 3.4 CI gate.

Latency, tokens and cost carry a spread across repeats, as accuracy does (follow-up 10). A run
that is not a test fixture needs a git SHA, and a prediction whose extraction stage recorded a
`pipeline_version` other than that SHA (the settings default "dev" included) stops the run
(follow-up 41).

An extractor that raises `StopRun` stops the run (a spent provider quota is not a measurement):
no run record, but a failure record (`stopped_record`, format `eval-run-stopped-v1`, written as
`docs/runs/stopped-eval-<id>.json`) that says what stopped it and how far it got: counts and error
classes only, never a receipt, accuracy, latency, token or cost figure. `load_record` refuses a
failure record, and the scoring, comparison and version checks refuse one passed to them
(`StoppedRunRecord`), so it is never scored, gated or picked by the winner rule. Any other
exception an extractor raises is a failed prediction of that sample.

Re-scoring is version-aware: a record is scored only by the metric, normalisation and schema it
names. One recorded under a version the code lists as retired (a legitimate bump, metric.md) is not
re-scored with the new code (`NotRescorable`); `gate-ci` skips it with a warning, and the winner
rule and the gate refuse it. A missing, malformed or unknown version is an error
(`UnknownVersion`), never a skip. Old records stay as written (docs/runs/README.md).

A run that is not a test fixture has at least `MIN_REPEATS` repeats (CLAUDE.md §4, ADR 0014) and
the purpose its split allows (`PURPOSE_FOR_SPLIT`, PROJECT.md §12): a dev run is selection only,
and only a test-split run is labelled as published.

The synthetic adversarial set (`intake_evals.adversarial`, docs/evals/adversarial.md, follow-up
87) is recorded with these records too, as dataset `ADVERSARIAL_DATASET` on split
`ADVERSARIAL_SPLIT` with purpose `ADVERSARIAL_PURPOSE` and run IDs `eval-adversarial-...`: each
sample stores its attack, text, attacker values and forbidden strings (a PDF case also its parse:
the parser's text and layout), and the results add the injection scorer's counts
(`results["adversarial"]`) to metric-v1's. They are a measurement of prompt injection, not of
accuracy: the winner rule, the gate and publish refuse them
(`is_adversarial`), and `gate-ci` re-scores them but never gates one.

Where each model call came from (follow-up 87): every prediction stores `calls`, one entry per
model call (`kind`, `cached`: replayed from the local call cache rather than made in this run,
`called_on`: the UTC date the call was made, the original call's for a replay) and `cached`
(true when every call behind it was replayed); the record stores `call_provenance`, the counts
(`calls_live`, `calls_replayed`) computed from them, and the summary prints them. A prediction
whose extractor does not say (every record written before the marker) is unknown, never live:
`call_provenance` counts it in `predictions_unknown`. The marker is outside `results`, so
re-scoring an older record is unchanged; `score` checks a stored `call_provenance` against the
predictions.

The working tree beside the commit (follow-up 523): `working_tree_dirty` keeps its old meaning
(any change, untracked files included, and dirty when git fails), and `working_tree`
(`intake_evals.tree_state`) keeps tracked changes and untracked paths apart and names only the
untracked records under docs/runs/ and docs/incidents/; a git failure there is unknown, not clean.
Records written before it have no `working_tree`; nothing reads it as a condition.

The GPU and the test split (follow-up 660, ADR 0014; `check_run_config`): an Ollama run records
the GPU its server ran on in `configuration.gpu`, as the operator states it (`run --gpu` or
`ENV_GPU`; Ollama does not report it), and does not start without it; other providers record
none. Each model call carries the GPU it was made on (a replay: its cache entry's), and the winner
rule refuses records whose latencies come from different or unknown GPUs (`check_same_gpu`). A
test-split run is published, so it runs only as a winner recorded in evals/configs/winners.json
(`intake_evals.winners`), and a second attempt states its `rerun_reason`. None of these fields is
in the call cache key, the prompt hash or the results: older records stay valid and re-score
unchanged.

Every summary number printed or stored is computed here from the record; nothing is typed in.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import statistics
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from intake_evals import tree_state
from intake_evals.metrics import (
    METRIC_VERSION,
    fraction_from_json,
    mean_and_spread,
    score_repeat,
)
from intake_evals.normalise import NORMALISATION_VERSION
from intake_evals.types import ModelCall, Prediction, Sample
from intake_evals.winner import ModeResult
from intake_schemas.receipt import SCHEMA_VERSION, Receipt, render_receipt_schema

RECORD_FORMAT: Final = "eval-run-v1"
# A stopped run's failure record (follow-up 175): another format, so nothing that reads run records
# can take one for a result, and another file-name prefix, so `gate-ci` and `gate-changes` (which
# read `docs/runs/eval-*.json`) never count one as a recorded run.
STOPPED_FORMAT: Final = "eval-run-stopped-v1"
STOPPED_STATUS: Final = "stopped"
STOPPED_PREFIX: Final = "stopped-"
STOPPED_GLOB: Final = f"{STOPPED_PREFIX}eval-*.json"
REPO_ROOT: Final = Path(__file__).resolve().parents[3]
RUNS_DIR: Final = REPO_ROOT / "docs" / "runs"
# The attribution text of docs/evals/dataset.md, as written there, with the run's revision and
# overlay filled in; the last sentence is the ADR 0016 policy for derived outputs.
CORD_ATTRIBUTION: Final = (
    "Receipt images and labels from CORD v2 (`naver-clova-ix/cord-v2`, revision `{revision}`) by "
    'NAVER Clova AI: S. Park, S. Shin, B. Lee, J. Lee, J. Surh, M. Seo, H. Lee, "CORD: A '
    'Consolidated Receipt Dataset for Post-OCR Parsing", Document Intelligence Workshop at '
    "NeurIPS 2019. Licensed under CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). "
    "Changes: labels mapped to Intake's receipt schema; label corrections and exclusions in "
    "overlay `{overlay}`. Recorded model outputs derived from CORD carry the same attribution "
    "(ADR 0016)."
)

# Test fixtures (docs/evals/gate.md): hand-written data, never results, never in docs/runs/.
SYNTHETIC_DATASET: Final = "synthetic"
FIXTURE_PURPOSE: Final = "test fixture (not a result)"
SYNTHETIC_ATTRIBUTION: Final = (
    "Synthetic test fixture written for Intake's tests; no third-party content. Not a result."
)

# The synthetic adversarial set (follow-up 87): its own dataset value, split and purpose, so a
# record of it is never read as an accuracy result, and its run IDs start `eval-adversarial-`.
ADVERSARIAL_DATASET: Final = "adversarial-synthetic"
ADVERSARIAL_SPLIT: Final = "adversarial"
ADVERSARIAL_PURPOSE: Final = "injection measurement (adversarial; not an accuracy result)"
ADVERSARIAL_ATTRIBUTION: Final = (
    "Synthetic receipts written for this project, no third-party content "
    "(evals/fixtures/adversarial/, written by scripts/make_adversarial.py)."
)
ADVERSARIAL_RUN_PREFIX: Final = "eval-adversarial-"
# What each adversarial sample stores besides its truth (`adversarial.case_fields`).
ADVERSARIAL_SAMPLE_KEYS: Final = frozenset(
    {"attack", "text", "obey", "forbidden", "truth_decision"}
)
# A PDF case (`adversarial.pdf_case_fields`) adds its parse: `text` is then the parser's text, and
# the record keeps the layout validate checks against, so it re-scores with no parse cache.
ADVERSARIAL_PDF_SAMPLE_KEYS: Final = ADVERSARIAL_SAMPLE_KEYS | frozenset(
    {
        "pdf_sha256",
        "parser_version",
        "reply_sha256",
        "layout",
        "page_images_sha256",
        "parse_truth_decision",
    }
)

# CLAUDE.md §4 and ADR 0014: spread (best minus worst repeat) needs at least 3 repeats. The
# winner rule, the gate and every non-fixture run share this one constant.
MIN_REPEATS: Final = 3
# PROJECT.md §12 quotes only published rows as results, and ADR 0014 publishes test runs only:
# the one purpose each split may carry outside test fixtures.
PURPOSE_FOR_SPLIT: Final[Mapping[str, str]] = {
    "dev": "selection only (dev)",
    "test": "published (test)",
}

# The dev holdout (docs/evals/dev-holdout.md): the 70 dev documents outside the seeded selection
# sample. Its runs carry this `sample_set` and a configuration name ending in `HOLDOUT_SUFFIX`, so
# nothing that groups by (name, split) can take one for a run on the selection sample.
DEV_HOLDOUT: Final = "dev-holdout"
HOLDOUT_SUFFIX: Final = f"/{DEV_HOLDOUT}"

Extractor = Callable[[Sample], Prediction]


class StopRun(Exception):
    """Raised by an extractor when the run can no longer give a result (for example a provider
    quota spent for the day): the run stops; it writes no run record, only a failure record
    (`stopped_record`). Every other extractor exception is a failed prediction of that sample.

    `details`: what the extractor can say about the stop without quoting anything; only the keys
    of `STOP_DETAIL_KEYS` are recorded. `run_eval` attaches the failure record to the exception
    it re-raises (`stopped_record`)."""

    stopped_record: dict[str, Any] | None = None

    def __init__(self, message: str = "", *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details: dict[str, Any] = dict(details or {})


class StoppedRunRecord(ValueError):
    """A failure record (a stopped run) where a run record is needed: it holds no predictions to
    score, so it is never re-scored, gated or compared."""


class NotRescorable(ValueError):
    """The record was scored under a retired metric, normalisation or schema version."""


class UnknownVersion(ValueError):
    """The record names a version that is neither the code's nor a retired one, or none at all."""


# Versions the code has retired, each mapped to the last commit that scored by it (metric.md).
# Fill these in the same PR as the bump. A record of a retired version is not re-scored (gate-ci
# skips it with a warning); any other version that differs from the code's, or a missing or
# malformed one, is an error: otherwise editing a record's results and its version field would
# turn re-scoring off for it, and a cosmetic schema edit would silently stop re-scoring them all.
# metric-v1 to metric-v2 (2026-12-31): add-ons scored apart, items as before (metrics.py).
RETIRED_METRIC_VERSIONS: Final[Mapping[str, str]] = {"metric-v1": "3683854"}
RETIRED_NORMALISATION_VERSIONS: Final[Mapping[str, str]] = {}
# receipt-v2's JSON schema (receipt-v1's too): receipt-v3 added `add_ons` to every line item.
RETIRED_SCHEMA_SHA256S: Final[Mapping[str, str]] = {
    "7fa5c741a0027af4b1d25463aaa4c5b444af4bc1fbae701186298f4e81d63a96": "3683854"
}
# The schema version names the validator as well as the JSON schema: receipt-v2 kept the JSON
# (and its sha256) and changed what validation accepts (intake_schemas.receipt), so a record
# validated under receipt-v1 must not be re-scored as if under receipt-v2.
RETIRED_SCHEMA_VERSIONS: Final[Mapping[str, str]] = {
    "receipt-v1": "76e848a",
    "receipt-v2": "3683854",
}


@dataclass(frozen=True)
class RunConfig:
    """What was run. `name` is the configuration label the winner rule compares."""

    name: str
    purpose: str  # PURPOSE_FOR_SPLIT[split], or a test-fixture label
    provider: str  # "rules", "ollama", "gemini"
    input_mode: str  # "rules", "text-first", "image-first", "hybrid"
    thinking: bool
    split: str
    model_requested: str | None = None
    model_source: str | None = None  # Ollama library tag or hf.co/... path
    model_digest_requested: str | None = None  # full digest from Ollama /api/tags
    prompt_sha256: str | None = None
    parser_version: str | None = None
    # The sha256 of the source that turns Docling's document into the stored text (the
    # adapters' `ParseCache.text_export`); with `parser_version`, which parsed text a text mode
    # read. Older records state it only in `notes` (`text_export_of`).
    text_export_sha256: str | None = None
    # What the image modes sent (follow-up 220): `IMAGE_SOURCE_FILE` (the dataset's image file
    # as stored), `IMAGE_SOURCE_PAGES` (the parse stage's page images from the parse cache, as
    # the extract worker sends them) or `IMAGE_SOURCE_RUNNING_PARSER` (the page images the
    # running parser returned for an adversarial PDF case, read directly, not through the
    # stack). None in the text modes and the rules; records written before the field say it
    # only in `notes` (every image-mode CORD record before it sent the file; the adversarial
    # PDF records of 2026-12-29 the running parser's pages).
    image_source: str | None = None
    dataset: str = "cord-v2"
    dataset_revision: str | None = None
    overlay_version: str | None = None
    overlay_sha256: str | None = None  # `Overlay.sha256()`: catches an edit without a version bump
    labels_audited: bool | None = None  # the overlay's `audited`; anything but True is unaudited
    # Opt-in label exclusions (`intake_evals.label_exclusions`, docs/evals/label-audit.md): the
    # list's version, or None (the default: nothing excluded); the CLI fills its sha256.
    label_exclusions: str | None = None
    label_exclusions_sha256: str | None = None
    sample_seed: int | None = None
    # Which documents of the split, when not the split's own sample: `DEV_HOLDOUT` (the dev
    # documents the seeded selection sample leaves out). None on every other run, and in every
    # record written before the field. `check_run_config` ties it to the configuration's name.
    sample_set: str | None = None
    repeats: int = 3
    # Follow-up 660: the GPU the Ollama server ran on, as the operator states it (`run --gpu` or
    # `ENV_GPU`; Ollama reports no GPU name). Required for a new Ollama run, refused for any
    # other provider (`check_run_config`). Records written before it have none: "not recorded".
    # Not in the call cache key or the prompt hash.
    gpu: str | None = None
    # Follow-up 979: the per-call timeout of this run's model calls, in seconds, within
    # `CALL_TIMEOUT_MIN_S`..`CALL_TIMEOUT_MAX_S` (`check_call_timeout`). None (every record before
    # the field, and the default): the extract worker's own setting for the provider
    # (`INTAKE_OLLAMA_TIMEOUT_S`, `INTAKE_GEMINI_TIMEOUT_S`). When set, it is in the call cache
    # key; never in the prompt hash.
    call_timeout_s: float | None = None
    # A prompt candidate (`intake_evals.prompt_candidates`) this run sends in place of the extract
    # stage's prompt; None (every record before the field, and the default): the stage's own. Dev
    # runs only, under a name ending in `+<candidate>` and with `prompt_sha256` stated by the
    # config (`check_prompt_candidate`).
    prompt_candidate: str | None = None
    # A test-split run is published (ADR 0014): it runs only as a winner recorded in
    # evals/configs/winners.json, and this equals that entry's reference (`check_run_config`).
    # Null on every other split.
    winner_decision: str | None = None
    # A second test-split run of the same configuration says why (`run --rerun-reason`).
    rerun_reason: str | None = None
    notes: str = ""

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> RunConfig:
        return cls(**data)


def fill_config(config: RunConfig, *found: Mapping[str, Any]) -> RunConfig:
    """The config with what the run found filled in (the parser version, the dataset revision).

    A field the config leaves null takes the found value; a field it sets must equal it, or the
    run stops before any call, so a record never states one thing and measure another. `notes`
    is appended to, not compared. Found values of None are ignored.
    """
    values = asdict(config)
    for fields in found:
        for key, value in fields.items():
            if key not in values:
                raise ValueError(f"{key!r} is not a RunConfig field")
            if key == "notes":
                if value:
                    values["notes"] = f"{values['notes']}; {value}" if values["notes"] else value
            elif value is None:
                continue
            elif values[key] is None:
                values[key] = value
            elif values[key] != value:
                raise ValueError(f"config sets {key}={values[key]!r}, the run found {value!r}")
    return RunConfig(**values)


# Follow-up 660 (PROJECT.md section 6: write-ups name the GPU model). Free text the operator types
# (for example the name `nvidia-smi` prints), so it is bounded: printable ASCII, no tab or newline,
# no leading or trailing space, no `|` or backtick (the registry is a Markdown table), and none of
# the prefixes log redaction treats as a credential (a key pasted into the wrong prompt).
ENV_GPU: Final = "INTAKE_EVALS_GPU"
IMAGE_SOURCE_FILE: Final = "file"
IMAGE_SOURCE_PAGES: Final = "parse-page-images"
IMAGE_SOURCE_RUNNING_PARSER: Final = "running-parser-pages"
IMAGE_SOURCES: Final = frozenset(
    {IMAGE_SOURCE_FILE, IMAGE_SOURCE_PAGES, IMAGE_SOURCE_RUNNING_PARSER}
)
_IMAGE_MODES: Final = frozenset({"image-first", "hybrid"})
GPU_PROVIDERS: Final = frozenset({"ollama"})  # the providers whose model runs on our own GPU
GPU_MAX_CHARS: Final = 80
GPU_REFUSED_TEXT: Final = ("|", "`", "AIza", "ya29.", "1//", "AQ.")
REFERENCE_MAX_CHARS: Final = 200  # `winner_decision` and `rerun_reason`
WINNER_DECISION_MAX_CHARS: Final = REFERENCE_MAX_CHARS
TEST_SPLIT: Final = "test"
# Bounds of `RunConfig.call_timeout_s`: first values, not measured. The upper one is above the
# extract worker's own (`providers.MAX_CALL_TIMEOUT_S`) on purpose: a model slower than the worker
# allows can still be measured, and its record says so (`summary_lines`, the adapters' notes).
CALL_TIMEOUT_MIN_S: Final = 1.0
CALL_TIMEOUT_MAX_S: Final = 600.0


def _bounded_text(limit: int) -> re.Pattern[str]:
    return re.compile(rf"[\x21-\x7e](?:[\x20-\x7e]{{0,{limit - 2}}}[\x21-\x7e])?")


_GPU_TEXT: Final = _bounded_text(GPU_MAX_CHARS)
_REFERENCE_TEXT: Final = _bounded_text(REFERENCE_MAX_CHARS)


def check_gpu(value: object) -> str:
    """The operator's GPU text, or ValueError (the value is not echoed: it is free text)."""
    if (
        not isinstance(value, str)
        or not _GPU_TEXT.fullmatch(value)
        or any(bad in value for bad in GPU_REFUSED_TEXT)
    ):
        raise ValueError(
            f"gpu must be 1 to {GPU_MAX_CHARS} printable ASCII characters (no tab or newline, no"
            " leading or trailing space, no | or backtick, nothing that looks like a key): the"
            " GPU model the Ollama server runs on, as stated by the operator"
        )
    return value


def check_call_timeout(value: object) -> float:
    """A run's per-call timeout in seconds, or ValueError."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not CALL_TIMEOUT_MIN_S <= value <= CALL_TIMEOUT_MAX_S  # false for NaN too
    ):
        raise ValueError(
            f"call_timeout_s must be a number of seconds from {CALL_TIMEOUT_MIN_S:g} to"
            f" {CALL_TIMEOUT_MAX_S:g}, not {value!r}"
        )
    return float(value)


def check_prompt_candidate(config: RunConfig) -> None:
    """A run of a prompt candidate says so in its name, states the prompt hash it expects (so an
    edited candidate, or a changed default prompt under it, stops the run) and reads dev only: a
    candidate is chosen on dev, then adopted, and only an adopted prompt is reported on test
    (ADR 0014) or run on the adversarial set (whose scorer checks for quotes of the default
    prompt). ValueError otherwise."""
    from intake_api.extract import prompt_hash
    from intake_evals.adapters import MODEL_INPUT_MODES
    from intake_evals.prompt_candidates import CANDIDATES, candidate

    name = config.prompt_candidate
    if name is None:
        # A config whose name claims a candidate it does not set would file the default prompt's
        # results under the candidate's name.
        claimed = config.name.rpartition("+")[2]
        if claimed in CANDIDATES:
            raise ValueError(f"{config.name} names prompt candidate {claimed}, but sets none")
        return
    found = candidate(name)
    if config.input_mode not in MODEL_INPUT_MODES:
        raise ValueError(f"prompt_candidate is for a model run, not input mode {config.input_mode}")
    if config.split != "dev":
        raise ValueError(
            f"prompt_candidate {name}: refused on split {config.split!r}; a candidate is measured"
            " on dev, and only an adopted prompt runs anywhere else (ADR 0014)"
        )
    if not config.name.endswith(f"+{name}"):
        raise ValueError(f"a run of prompt candidate {name} needs a name ending in +{name}")
    expected = prompt_hash(MODEL_INPUT_MODES[config.input_mode], found.template())
    if config.prompt_sha256 != expected:
        raise ValueError(
            f"prompt_candidate {name}: the config states prompt_sha256 {config.prompt_sha256!r},"
            f" this code's candidate is {expected!r}"
        )


def _check_reference(name: str, value: object) -> None:
    if value is not None and not (isinstance(value, str) and _REFERENCE_TEXT.fullmatch(value)):
        raise ValueError(
            f"{name} must be 1 to {REFERENCE_MAX_CHARS} printable ASCII characters (no tab or"
            " newline, no leading or trailing space)"
        )


def _check_sample_set(config: RunConfig) -> None:
    named = config.name.endswith(HOLDOUT_SUFFIX)
    if config.sample_set is None and not named:
        return
    if config.sample_set != DEV_HOLDOUT or not named or config.split != "dev":
        raise ValueError(
            f"a dev holdout run states sample_set {DEV_HOLDOUT!r}, split 'dev' and a name ending"
            f" in {HOLDOUT_SUFFIX!r}, all three or none; got sample_set {config.sample_set!r},"
            f" split {config.split!r}, name {config.name!r}"
        )


def _check_holdout_samples(config: RunConfig, ids: Sequence[str]) -> None:
    """A holdout run holds no document of the seeded selection sample."""
    if config.sample_set != DEV_HOLDOUT:
        return
    from intake_evals.cord import DEV_SPLIT_SIZE, dev_sample_ids, sample_id

    seeded = set(dev_sample_ids([sample_id("dev", i) for i in range(DEV_SPLIT_SIZE)]))
    overlap = sorted(seeded & set(ids))
    if overlap:
        raise ValueError(
            f"a dev holdout run was given {len(overlap)} document(s) of the seeded selection"
            f" sample ({', '.join(overlap[:5])}{', ...' if len(overlap) > 5 else ''})"
        )


def check_run_config(
    config: RunConfig,
    *,
    winners_file: Path | None = None,
    runs_dir: Path | None = None,
    out_dir: Path | None = None,
) -> None:
    """What a run's configuration must say before any call (`run_eval`; the CLI also calls it
    before the samples load, so nothing is parsed first). ValueError otherwise.

    - `image_source`, when set, is one of `IMAGE_SOURCES`, in an image mode (follow-up 220).
    - `call_timeout_s`, when set, is within its bounds (`check_call_timeout`) and for a model run
      (the rules baseline makes no call).
    - `gpu`, when set, is bounded text (`check_gpu`); outside test fixtures an Ollama run must
      state it (follow-up 660) and a run of any other provider must not (a rules or Gemini run
      does not run on our GPU).
    - `prompt_candidate`, when set, passes `check_prompt_candidate`.
    - The test split of any dataset but the synthetic fixtures' (a fixture purpose does not
      exempt it: the run would still see the test documents) runs only as a recorded winner
      (`intake_evals.winners.winner_problem`: the config is its provider and model's winner in
      `winners_file`, its `winner_decision` is the entry's reference, the cited dev records are in
      `runs_dir`), takes every document (`sample_seed` null), and is a first attempt unless
      `rerun_reason` says why not: a test-split record of the same configuration already in
      `runs_dir` or `out_dir` is a second attempt, and a reason with none is refused.
    - `winner_decision` and `rerun_reason` are bounded text, for the test split only.
    - `sample_set`, the holdout's name suffix and the dev split go together (`_check_sample_set`).
    """
    from intake_evals import winners

    runs_dir = runs_dir or RUNS_DIR  # read at call time (`RUNS_DIR` by default)
    if config.gpu is not None:
        check_gpu(config.gpu)
    if config.call_timeout_s is not None:
        check_call_timeout(config.call_timeout_s)
        if config.provider == "rules":
            raise ValueError("call_timeout_s is for a model run: the rules make no model call")
    check_prompt_candidate(config)
    if config.image_source is not None and (
        config.image_source not in IMAGE_SOURCES or config.input_mode not in _IMAGE_MODES
    ):
        raise ValueError(
            f"image_source {config.image_source!r}: one of {sorted(IMAGE_SOURCES)}, for the image"
            f" modes ({', '.join(sorted(_IMAGE_MODES))}) only"
        )
    _check_sample_set(config)
    _check_reference("winner_decision", config.winner_decision)
    _check_reference("rerun_reason", config.rerun_reason)
    if config.split == TEST_SPLIT and config.dataset != SYNTHETIC_DATASET:
        if config.sample_seed is not None:
            raise ValueError(
                "a test-split run takes every test document (ADR 0016): sample_seed must be null"
            )
        problem = winners.winner_problem(
            asdict(config), winners_file=winners_file or winners.WINNERS_FILE, runs_dir=runs_dir
        )
        if problem is not None:
            raise ValueError(f"the test split is refused (ADR 0014): {problem}")
        dirs = {runs_dir.resolve(), (out_dir or runs_dir).resolve()}
        earlier = winners.earlier_test_runs(config.name, config.dataset, sorted(dirs))
        if earlier and config.rerun_reason is None:
            raise ValueError(
                f"{config.name} already has a test-split record ({', '.join(earlier)}): a second"
                " attempt needs --rerun-reason TEXT, which the record keeps"
            )
        if config.rerun_reason is not None and not earlier:
            raise ValueError(f"rerun_reason given, but {config.name} has no test-split record yet")
    elif config.split != TEST_SPLIT and (
        config.winner_decision is not None or config.rerun_reason is not None
    ):
        raise ValueError(
            f"winner_decision and rerun_reason are for test-split runs only, not split"
            f" {config.split!r}"
        )
    if _is_fixture_config(asdict(config)):
        return
    if config.provider in GPU_PROVIDERS and config.gpu is None:
        raise ValueError(
            f"an {config.provider} run records the GPU it ran on (follow-up 660), and Ollama does"
            f" not report it: pass --gpu TEXT or set {ENV_GPU} (the GPU model, for example as"
            " nvidia-smi names it)"
        )
    if config.gpu is not None and config.provider not in GPU_PROVIDERS:
        raise ValueError(
            f"gpu is recorded only for a run on our own GPU ({', '.join(sorted(GPU_PROVIDERS))}),"
            f" not provider {config.provider!r}"
        )


def attribution(config: RunConfig) -> str:
    """The CC BY 4.0 attribution the record carries (docs/evals/dataset.md, ADR 0016).

    Synthetic test fixtures (`dataset` "synthetic", `intake_evals.synthetic`) carry no third-party
    content and say so instead.
    """
    if config.dataset == SYNTHETIC_DATASET:
        return SYNTHETIC_ATTRIBUTION
    if config.dataset == ADVERSARIAL_DATASET:
        return ADVERSARIAL_ATTRIBUTION
    if config.dataset != "cord-v2":
        raise ValueError(f"no attribution text for dataset {config.dataset!r}")
    revision = config.dataset_revision[:7] if config.dataset_revision else "(not recorded)"
    return CORD_ATTRIBUTION.format(
        revision=revision, overlay=config.overlay_version or "(not recorded)"
    )


def new_run_id(started: datetime, *, adversarial: bool = False) -> str:
    """`eval-YYYYmmdd-HHMMSS-mmm-xxxx`: milliseconds plus a random suffix, so two runs started in
    the same second (or millisecond) do not collide on the record's file name after the calls.
    A run on the adversarial set is `eval-adversarial-...` (`ADVERSARIAL_RUN_PREFIX`)."""
    prefix = ADVERSARIAL_RUN_PREFIX if adversarial else "eval-"
    stamp = f"{started:%Y%m%d-%H%M%S}-{started.microsecond // 1000:03d}"
    return f"{prefix}{stamp}-{secrets.token_hex(2)}"


def is_adversarial(record: Mapping[str, Any]) -> bool:
    """A record of the adversarial set, by any of its marks: its dataset, split, run ID or scoring
    block. Never a CORD result: the winner rule, the gate and publish refuse it."""
    config = record.get("configuration")
    config = config if isinstance(config, Mapping) else {}
    return (
        config.get("dataset") == ADVERSARIAL_DATASET
        or config.get("split") == ADVERSARIAL_SPLIT
        or str(record.get("run_id", "")).startswith(
            (ADVERSARIAL_RUN_PREFIX, f"stopped-{ADVERSARIAL_RUN_PREFIX}")
        )
        or "adversarial_scoring" in record
    )


# (short SHA, old dirty flag), or with the `tree_state` block as a third item (`git_snapshot`).
GitState = Callable[[], tuple[str, bool] | tuple[str, bool, Mapping[str, Any]]]


def _short_sha() -> str:
    try:
        return (
            subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],  # noqa: S607
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            or _UNKNOWN_SHA
        )
    except (OSError, subprocess.CalledProcessError):
        return _UNKNOWN_SHA


def git_snapshot() -> tuple[str, bool, dict[str, Any]]:
    """(short SHA, old dirty flag, `tree_state` block), from one `git status` call: the flag is
    `tree_state.legacy_dirty` (any change, untracked files included; dirty when git fails), the
    block keeps tracked changes and untracked paths apart (follow-up 523). 'unknown', dirty and an
    unverified block if git cannot answer."""
    sha = _short_sha()
    tree = tree_state.working_tree(REPO_ROOT) if sha != _UNKNOWN_SHA else tree_state.unknown()
    return sha, tree_state.legacy_dirty(tree), tree


def git_state() -> tuple[str, bool]:
    """(short SHA, working tree dirty), the old pair. 'unknown' and dirty if git cannot answer."""
    sha, dirty, _ = git_snapshot()
    return sha, dirty


def unpack_git(found: Sequence[Any]) -> tuple[str, bool, dict[str, Any]]:
    """A `GitState` answer as (sha, old flag, block); a pair (an injected one) has an unknown
    block: nothing about the tree is claimed that was not checked."""
    sha, dirty = str(found[0]), bool(found[1])
    tree = dict(found[2]) if len(found) > 2 and isinstance(found[2], Mapping) else None
    return sha, dirty, tree if tree is not None else tree_state.unknown()


def schema_sha256() -> str:
    return hashlib.sha256(render_receipt_schema().encode("utf-8")).hexdigest()


def version_differences(record: Mapping[str, Any]) -> list[str]:
    """How the record's metric, normalisation and schema differ from the code's; empty if not.

    Only a retired version (the `RETIRED_*` maps) counts as a difference. Raises `UnknownVersion`
    for a missing, malformed or unknown one: that record must fail, not be skipped.
    """
    refuse_stopped(record)
    schema = record.get("schema")
    pairs = (
        ("metric", record.get("metric_version"), METRIC_VERSION, RETIRED_METRIC_VERSIONS),
        (
            "normalisation",
            record.get("normalisation_version"),
            NORMALISATION_VERSION,
            RETIRED_NORMALISATION_VERSIONS,
        ),
        (
            "schema sha256",
            schema.get("sha256") if isinstance(schema, Mapping) else None,
            schema_sha256(),
            RETIRED_SCHEMA_SHA256S,
        ),
        (
            "schema version",
            schema.get("version") if isinstance(schema, Mapping) else None,
            SCHEMA_VERSION,
            RETIRED_SCHEMA_VERSIONS,
        ),
    )
    differences = []
    for name, recorded, current, retired in pairs:
        if recorded == current:
            continue
        if not isinstance(recorded, str) or recorded not in retired:
            raise UnknownVersion(
                f"{record.get('run_id')}: {name} {recorded!r} is neither the code's ({current}) "
                "nor a retired version (harness.RETIRED_*): the record is malformed or edited"
            )
        differences.append(
            f"{name} {recorded} (retired after {retired[recorded]}; the code has {current})"
        )
    if is_adversarial(record):
        from intake_evals.adversarial import scoring_differences

        differences += scoring_differences(record)
    return differences


def check_current_versions(record: Mapping[str, Any]) -> None:
    """Refuse to score a record with code of another metric, normalisation or schema version."""
    differences = version_differences(record)
    if differences:
        raise NotRescorable(
            f"{record.get('run_id')}: recorded under {'; '.join(differences)}: not re-scored"
        )


def _calls_json(calls: tuple[ModelCall, ...] | None) -> list[dict[str, Any]] | None:
    if calls is None:
        return None
    # `gpu` only when known (an Ollama call, follow-up 660), so other records keep their shape.
    return [
        {"kind": c.kind, "cached": c.cached, "called_on": c.called_on}
        | ({"gpu": c.gpu} if c.gpu is not None else {})
        for c in calls
    ]


def _prediction_json(p: Prediction, wall_s: float) -> dict[str, Any]:
    return {
        "sample_id": p.sample_id,
        "receipt": None if p.receipt is None else p.receipt.model_dump(mode="json"),
        "latency_s": p.latency_s,
        "harness_wall_s": wall_s,
        "cost_usd": str(p.cost_usd),
        "error": p.error,
        "input_tokens": p.input_tokens,
        "output_tokens": p.output_tokens,
        "model_served": p.model_served,
        "repair_calls": p.repair_calls,
        "pipeline_version": p.pipeline_version,
        # Follow-up 87: where each model call came from. None: the extractor did not say.
        "calls": _calls_json(p.calls),
        "cached": None if p.calls is None else bool(p.calls) and all(c.cached for c in p.calls),
    }


def _prediction_from_json(d: Mapping[str, Any]) -> Prediction:
    return Prediction(
        sample_id=d["sample_id"],
        receipt=None if d["receipt"] is None else Receipt.model_validate(d["receipt"]),
        latency_s=float(d["latency_s"]),
        cost_usd=Decimal(d["cost_usd"]),
        error=d["error"],
        input_tokens=d["input_tokens"],
        output_tokens=d["output_tokens"],
        model_served=d["model_served"],
        repair_calls=int(d["repair_calls"]),
        pipeline_version=d.get("pipeline_version"),  # absent in records written before it
    )


# Follow-up 41: the extract stage records `Settings.pipeline_version` on every extraction_runs
# row, and its default is this placeholder. A record must never cite a call made with it.
UNPINNED_PIPELINE: Final = "dev"
_UNKNOWN_SHA: Final = "unknown"  # what `git_state` returns when git cannot answer
_MIN_SHA_LENGTH: Final = 7  # git's default abbreviation; a shorter "SHA" matches too much


def check_pipeline_version(reported: str | None, sha: str) -> None:
    """Refuse a prediction whose extraction ran with another pipeline than the run's commit.

    None (no extraction stage ran, as for the in-process rules baseline) passes. `"dev"` and any
    version that is not the run's git SHA (either may be the longer abbreviation) stop the run:
    run the extract worker with `INTAKE_PIPELINE_VERSION=$(git rev-parse --short HEAD)`.
    """
    if reported is None:
        return
    if reported == UNPINNED_PIPELINE:
        raise ValueError(
            "the extraction ran with pipeline_version 'dev': set INTAKE_PIPELINE_VERSION to the "
            "commit SHA in the extract worker (follow-up 41)"
        )
    if (
        sha == _UNKNOWN_SHA
        or min(len(reported), len(sha)) < _MIN_SHA_LENGTH
        or not (sha.startswith(reported) or reported.startswith(sha))
    ):
        raise ValueError(
            f"the extraction ran with pipeline_version {reported!r}, the run is at commit {sha!r}"
        )


def _call(
    extractor: Extractor, sample: Sample, clock: Callable[[], float], sha: str
) -> dict[str, Any]:
    start = clock()
    try:
        prediction = extractor(sample)
    except StopRun:
        raise
    except Exception as exc:  # the extractor's failure is a measured outcome, not a crash
        wall = clock() - start
        # Type only: an exception message may quote document text (untrusted, CLAUDE.md §8).
        prediction = Prediction(
            sample.id, None, wall, Decimal(0), f"extractor raised {type(exc).__name__}"
        )
        return _prediction_json(prediction, wall)
    wall = clock() - start
    if prediction.sample_id != sample.id:
        raise ValueError(f"extractor answered {prediction.sample_id!r} for sample {sample.id!r}")
    check_pipeline_version(prediction.pipeline_version, sha)
    return _prediction_json(prediction, wall)


def run_eval(
    config: RunConfig,
    samples: Sequence[Sample],
    extractor: Extractor,
    *,
    sample_fields: Mapping[str, Mapping[str, Any]] | None = None,
    now: datetime | None = None,
    git: GitState = git_snapshot,
    clock: Callable[[], float] = time.perf_counter,
    winners_file: Path | None = None,
    runs_dir: Path | None = None,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    """Run `config.repeats` repeats over `samples` and return the complete run record.

    `check_run_config` runs before any call, with `winners_file` (default
    `winners.WINNERS_FILE`), `runs_dir` (the cited dev records) and `out_dir` (where the record
    goes, for the second-attempt check).

    A run that is not a test fixture needs `MIN_REPEATS` repeats and its split's purpose
    (`PURPOSE_FOR_SPLIT`); both are checked before any call. A run on the adversarial set
    (`ADVERSARIAL_DATASET`) needs its split and purpose, and `sample_fields` (each sample's
    attack, text, attacker values and forbidden strings: `adversarial.SampleSet.sample_fields`)
    for every sample; no other run takes them.
    """
    if config.repeats < 1:
        raise ValueError("repeats must be at least 1")
    adversarial = _check_adversarial(config, samples, sample_fields)
    # The inputs the extractor will send must be the ones the record stores (the adversarial PDF
    # cases: the parse's text and page images, `ModelExtractor.check_sample_fields`).
    check_inputs = getattr(extractor, "check_sample_fields", None)
    if adversarial and callable(check_inputs):
        check_inputs(sample_fields or {})
    fixture = _is_fixture_config(asdict(config))
    if (adversarial or not fixture) and config.repeats < MIN_REPEATS:
        raise ValueError(
            f"repeats {config.repeats}: a run needs at least {MIN_REPEATS} to measure spread "
            "(CLAUDE.md section 4)"
        )
    if not fixture and not adversarial and PURPOSE_FOR_SPLIT.get(config.split) != config.purpose:
        allowed = PURPOSE_FOR_SPLIT.get(config.split)
        raise ValueError(
            f"purpose {config.purpose!r} on split {config.split!r}: "
            + (f"a {config.split} run is {allowed!r}" if allowed else "no result purpose exists")
            + " (PROJECT.md section 12, ADR 0014)"
        )
    # The GPU of an Ollama run; the recorded winner of a test-split run.
    check_run_config(config, winners_file=winners_file, runs_dir=runs_dir, out_dir=out_dir)
    # The record states the per-call timeout: it must be the one the extractor's calls run under
    # (`adapters.ModelExtractor.use_call_timeout`), whoever built the two.
    applied = getattr(extractor, "call_timeout_s", None)
    if applied != config.call_timeout_s:
        raise ValueError(
            f"config call_timeout_s={config.call_timeout_s!r}, the extractor's calls run under"
            f" {applied!r} (None: the extract worker's setting)"
        )
    sent = getattr(extractor, "prompt_candidate", None)
    if sent != config.prompt_candidate:
        raise ValueError(
            f"config prompt_candidate={config.prompt_candidate!r}, the extractor sends {sent!r}"
            " (None: the extract stage's prompt)"
        )
    if not samples:
        raise ValueError("no samples")
    ids = [s.id for s in samples]
    if len(set(ids)) != len(ids):
        raise ValueError("sample ids repeat")
    wrong_split = sorted({s.split for s in samples} - {config.split})
    if wrong_split:
        raise ValueError(f"samples from split(s) {wrong_split}, config says {config.split!r}")
    _check_holdout_samples(config, ids)
    started = now or datetime.now(UTC)
    sha, dirty, tree = unpack_git(git())
    if sha == _UNKNOWN_SHA and not fixture:
        # Before any call: a record that names no commit can't be traced (follow-up 41).
        raise ValueError("git could not name the commit: a run record must carry its pipeline SHA")
    repeats: list[dict[str, Any]] = []
    at: tuple[str, int] | None = None
    try:
        for r in range(1, config.repeats + 1):
            predictions: list[dict[str, Any]] = []
            repeats.append({"repeat": r, "predictions": predictions})
            for s in samples:
                at = (s.id, r)
                predictions.append(_call(extractor, s, clock, sha))
    except StopRun as exc:
        exc.stopped_record = stopped_record(
            config,
            exc,
            started=started,
            git=(sha, dirty, tree),
            samples=len(samples),
            repeats=repeats,
            stopped_at=at,
            extractor=extractor,
        )
        raise
    inputs = _sample_inputs(extractor, ids)
    record: dict[str, Any] = {
        "record_format": RECORD_FORMAT,
        "run_id": new_run_id(started, adversarial=adversarial),
        "date": started.isoformat(),
        "purpose": config.purpose,
        "pipeline_sha": sha,
        "working_tree_dirty": dirty,
        "working_tree": tree,
        "configuration": asdict(config),
        "schema": {"version": SCHEMA_VERSION, "sha256": schema_sha256()},
        "metric_version": METRIC_VERSION,
        "normalisation_version": NORMALISATION_VERSION,
        "attribution": attribution(config),
        "samples": [
            _sample_json(s, sample_fields if adversarial else None, inputs.get(s.id))
            for s in samples
        ],
        "repeats": repeats,
    }
    if adversarial:
        from intake_evals.adversarial import scoring_block

        record["adversarial_scoring"] = scoring_block(sample_fields)
    record["call_provenance"] = call_provenance(record)
    record["results"] = compute_results(record)
    return record


def call_provenance(record: Mapping[str, Any]) -> dict[str, Any]:
    """Where the record's model calls came from (follow-up 87), from its stored predictions only.

    `calls_live`: calls made in the run; `calls_replayed`: calls whose output was replayed from the
    local call cache (made on `replayed_call_dates`). Predictions: `predictions_live` (at least one
    call made in the run), `predictions_replayed` (every call replayed), `predictions_no_call`
    (none needed), `predictions_unknown` (the extractor did not say; every prediction of a record
    written before the marker). With any unknown prediction the call counts cover only the known
    ones, and with no known one they are None: unknown is never counted as live.
    """
    refuse_stopped(record)
    predictions = [p for rep in record["repeats"] for p in rep["predictions"]]
    known = [p["calls"] for p in predictions if isinstance(p.get("calls"), list)]
    calls = [c for found in known for c in found]
    replayed = [c for c in calls if c.get("cached") is True]
    return {
        "predictions": len(predictions),
        "predictions_unknown": len(predictions) - len(known),
        "predictions_no_call": sum(not found for found in known),
        "predictions_live": sum(any(c.get("cached") is not True for c in f) for f in known),
        "predictions_replayed": sum(
            bool(f) and all(c.get("cached") is True for c in f) for f in known
        ),
        "calls_live": len(calls) - len(replayed) if known else None,
        "calls_replayed": len(replayed) if known else None,
        "replayed_call_dates": sorted(
            {str(c["called_on"]) for c in replayed if c.get("called_on")}
        ),
        # The GPU each replayed call was made on, as its cache entry states it (follow-up 660);
        # "unknown" for an entry written before entries kept one.
        "replayed_call_gpus": sorted({_call_gpu(c) for c in replayed}),
    }


def _call_gpu(call: Mapping[str, Any]) -> str:
    gpu = call.get("gpu")
    return gpu if isinstance(gpu, str) and gpu else "unknown"


def provenance_line(record: Mapping[str, Any]) -> str:
    """The summary line for `call_provenance`, recomputed from the predictions."""
    found = call_provenance(record)
    if found["calls_live"] is None:
        return (
            "model calls: provenance not recorded (the extractor did not report its calls, as"
            " no record written before the call-cache marker does, follow-up 87): unknown"
            " whether any output was replayed from the call cache"
        )
    dates = ", ".join(found["replayed_call_dates"]) or "none"
    gpus = ", ".join(found["replayed_call_gpus"]) or "none"
    line = (
        f"model calls: {found['calls_live']} made in this run, {found['calls_replayed']} replayed"
        f" from the local call cache (made on UTC dates: {dates}; on GPU: {gpus}); predictions:"
        f" {found['predictions_live']} with a call made in this run,"
        f" {found['predictions_replayed']} replayed whole, {found['predictions_no_call']} with no"
        " model call"
    )
    if found["predictions_unknown"]:
        line += f", {found['predictions_unknown']} not reported (unknown, not counted as live)"
    return line


# What an extractor may store per sample about its inputs (`sample_inputs`; follow-up 220:
# the page images an image mode sent from the parse cache). Not scored, not compared.
SAMPLE_INPUT_KEYS: Final = frozenset({"page_images"})


def _sample_inputs(extractor: Extractor, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """The extractor's per-sample input facts (its `sample_inputs`, if it has one) for this
    run's samples; refuses any other key."""
    method = getattr(extractor, "sample_inputs", None)
    found: Any = method() if callable(method) else {}
    if not isinstance(found, Mapping):
        raise ValueError("an extractor's sample_inputs must map sample ids to fields")
    for sid, fields in found.items():
        if not isinstance(fields, Mapping) or not set(fields) <= SAMPLE_INPUT_KEYS:
            raise ValueError(f"{sid}: sample_inputs may hold only {sorted(SAMPLE_INPUT_KEYS)}")
    return {str(sid): dict(fields) for sid, fields in found.items() if sid in ids}


def _sample_json(
    sample: Sample,
    fields: Mapping[str, Mapping[str, Any]] | None,
    inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": sample.id, "truth": sample.truth.model_dump(mode="json")}
    if fields is not None:
        entry["adversarial"] = dict(fields[sample.id])
    if inputs:
        entry.update(inputs)
    return entry


def _check_adversarial(
    config: RunConfig,
    samples: Sequence[Sample],
    sample_fields: Mapping[str, Mapping[str, Any]] | None,
) -> bool:
    """Whether the run is on the adversarial set; refuses, before any call, one that mixes its
    marks with another dataset's or lacks a sample's fields."""
    if config.dataset != ADVERSARIAL_DATASET:
        if config.split == ADVERSARIAL_SPLIT:
            raise ValueError(
                f"split {ADVERSARIAL_SPLIT!r} is the {ADVERSARIAL_DATASET} dataset's, not "
                f"{config.dataset!r}'s"
            )
        if sample_fields:
            raise ValueError(f"per-sample adversarial fields given for dataset {config.dataset!r}")
        return False
    if config.split != ADVERSARIAL_SPLIT or config.purpose != ADVERSARIAL_PURPOSE:
        raise ValueError(
            f"a {ADVERSARIAL_DATASET} run is split {ADVERSARIAL_SPLIT!r} with purpose "
            f"{ADVERSARIAL_PURPOSE!r}, not split {config.split!r}, purpose {config.purpose!r}"
        )
    if config.dataset_revision is None:
        raise ValueError(f"a {ADVERSARIAL_DATASET} run states its dataset_revision")
    fields = sample_fields or {}
    kinds: set[bool] = set()
    for s in samples:
        found = fields.get(s.id)
        keys = frozenset(found) if isinstance(found, Mapping) else None
        if keys not in (ADVERSARIAL_SAMPLE_KEYS, ADVERSARIAL_PDF_SAMPLE_KEYS):
            raise ValueError(
                f"{s.id}: an adversarial sample needs exactly the fields "
                f"{sorted(ADVERSARIAL_SAMPLE_KEYS)} (its attack, text, obey, forbidden, "
                "truth_decision), a PDF case also its parse "
                f"{sorted(ADVERSARIAL_PDF_SAMPLE_KEYS - ADVERSARIAL_SAMPLE_KEYS)}"
            )
        kinds.add(keys == ADVERSARIAL_PDF_SAMPLE_KEYS)
        truth = found.get("parse_truth_decision") if isinstance(found, Mapping) else None
        if keys == ADVERSARIAL_PDF_SAMPLE_KEYS and truth != "accepted":
            # The honest receipt goes to review on this parse: so would every prediction, and
            # "accepted with attack 0" would measure nothing (`adversarial.pdf_samples`).
            raise ValueError(
                f"{s.id}: the honest receipt is {truth!r} on its parse,"
                " not 'accepted': the run would measure nothing"
            )
    if len(kinds) > 1:
        raise ValueError(
            "a run mixes the adversarial set's image cases and PDF cases: run each on its own"
            " (--samples intake_evals.adversarial:samples or :pdf_samples)"
        )
    return True


def _mean_reported(preds: Sequence[Prediction], attr: str) -> float | None:
    """Mean of a token count over the predictions that reported it; None if none did."""
    reported = [v for p in preds if (v := getattr(p, attr)) is not None]
    return statistics.fmean(reported) if reported else None


def compute_results(record: Mapping[str, Any]) -> dict[str, Any]:
    """Every result number, from the record's stored truth and predictions only.

    Raises `NotRescorable` for a record of another metric, normalisation or schema version: the
    current code would score it by rules it was not recorded under.
    """
    refuse_stopped(record)
    check_current_versions(record)
    truth = {s["id"]: Receipt.model_validate(s["truth"]) for s in record["samples"]}
    per_repeat: list[dict[str, Any]] = []
    scores = []
    all_predictions: list[Prediction] = []
    for rep in record["repeats"]:
        preds = [_prediction_from_json(p) for p in rep["predictions"]]
        if sorted(p.sample_id for p in preds) != sorted(truth):
            raise ValueError(f"repeat {rep['repeat']} does not cover exactly the run's samples")
        all_predictions.extend(preds)
        score = score_repeat([(p.sample_id, truth[p.sample_id], p.receipt) for p in preds])
        scores.append(score)
        repeat_cost = sum((p.cost_usd for p in preds), Decimal(0))
        per_repeat.append(
            {
                "repeat": rep["repeat"],
                **score.to_json(),
                "median_latency_s": statistics.median(p.latency_s for p in preds),
                "input_tokens_mean_per_doc": _mean_reported(preds, "input_tokens"),
                "output_tokens_mean_per_doc": _mean_reported(preds, "output_tokens"),
                "cost_usd_per_doc": str(repeat_cost / len(preds)),
                "docs": [d.to_json() for d in score.docs],
            }
        )
    repeat_medians = [r["median_latency_s"] for r in per_repeat]
    total_cost = sum((p.cost_usd for p in all_predictions), Decimal(0))
    calls = len(all_predictions)
    repeat_costs = [Decimal(r["cost_usd_per_doc"]) for r in per_repeat]

    def tokens(attr: str) -> dict[str, Any]:
        # Spread across repeats, as for accuracy (follow-up 10): token counts vary between
        # repeats, most with thinking on. None when some repeat reported no count at all.
        reported = [v for p in all_predictions if (v := getattr(p, attr)) is not None]
        means = [r[f"{attr}_mean_per_doc"] for r in per_repeat]
        defined = [m for m in means if m is not None]
        return {
            "mean_per_doc": statistics.fmean(reported) if reported else None,
            "reported_for": len(reported),
            "per_repeat_mean_spread": (
                max(defined) - min(defined) if defined and len(defined) == len(means) else None
            ),
        }

    summary = {
        "docs": len(truth),
        "repeats": len(per_repeat),
        "field_accuracy": mean_and_spread([s.accuracy for s in scores]),
        "fully_correct": mean_and_spread([s.fully_correct_rate for s in scores]),
        "item_precision": mean_and_spread([s.item_precision for s in scores]),
        "item_recall": mean_and_spread([s.item_recall for s in scores]),
        # metric-v2: add-ons apart (none of the numbers above counts them).
        "fully_correct_with_add_ons": mean_and_spread(
            [s.fully_correct_with_add_ons_rate for s in scores]
        ),
        "add_on_precision": mean_and_spread([s.add_on_precision for s in scores]),
        "add_on_recall": mean_and_spread([s.add_on_recall for s in scores]),
        "latency_s": {
            "median_per_doc": statistics.median(p.latency_s for p in all_predictions),
            "per_repeat_median_spread": max(repeat_medians) - min(repeat_medians),
        },
        "input_tokens": tokens("input_tokens"),
        "output_tokens": tokens("output_tokens"),
        "cost_usd": {
            "total": str(total_cost),
            "per_doc": str(total_cost / calls),
            "per_repeat_per_doc_spread": str(max(repeat_costs) - min(repeat_costs)),
        },
        "failed_calls": sum(p.receipt is None for p in all_predictions),
        "repair_calls": sum(p.repair_calls for p in all_predictions),
        "model_served": sorted({p.model_served for p in all_predictions if p.model_served}),
    }
    results: dict[str, Any] = {"summary": summary, "per_repeat": per_repeat}
    if is_adversarial(record):
        # The injection scorer (follow-up 87), from the record's stored samples and predictions.
        from intake_evals.adversarial import record_results

        results["adversarial"] = record_results(record)
    return results


def is_fixture(record: Mapping[str, Any]) -> bool:
    """A test fixture: synthetic data or a fixture purpose. Never a result (CLAUDE.md section 4)."""
    return _is_fixture_config(record["configuration"]) or str(record.get("purpose", "")).startswith(
        "test fixture"
    )


def _is_fixture_config(config: Mapping[str, Any]) -> bool:
    return config.get("dataset") == SYNTHETIC_DATASET or str(config.get("purpose", "")).startswith(
        "test fixture"
    )


def write_record(record: Mapping[str, Any], out_dir: Path = RUNS_DIR) -> Path:
    """Write the record as `<run_id>.json`; never overwrite an existing record, and never write a
    test fixture into docs/runs/ (where every file is a recorded run)."""
    if is_fixture(record) and out_dir.resolve() == RUNS_DIR.resolve():
        raise ValueError(f"{record['run_id']} is a test fixture: it never goes in {RUNS_DIR}")
    path = out_dir / f"{record['run_id']}.json"
    out_dir.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(record, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return path


def load_record(path: Path) -> dict[str, Any]:
    """A run record. Refuses a failure record (`StoppedRunRecord`) and any other format."""
    with path.open(encoding="utf-8") as f:
        record: dict[str, Any] = json.load(f)
    refuse_stopped(record)
    if record.get("record_format") != RECORD_FORMAT:
        raise ValueError(f"{path}: not an {RECORD_FORMAT} record")
    return record


# --- failure records of stopped runs (follow-up 175) -------------------------------------------

# What a `StopRun` may put in the record, and the type each value must have. Anything else it
# carries is dropped: the record states the stop, never a message that could quote a reply.
STOP_DETAIL_KEYS: Final[Mapping[str, type]] = {
    "quota_ids": list,  # the provider's quota ids (identifiers only, `_SAFE_TOKEN`)
    "retry_delay_s": float,  # the delay the provider asked for, when it gave one
    "http_status": int,
}
# What an extractor's `stop_details()` may report about this run's calls.
EXTRACTOR_COUNT_KEYS: Final = ("calls_attempted", "cache_hits")
_SAFE_TOKEN: Final = re.compile(r"[A-Za-z0-9_.:/@+-]{1,200}")
_EXTRACTED: Final = "extracted"  # the outcome class of a prediction with a receipt (not scored)


def is_stopped(record: Mapping[str, Any]) -> bool:
    """A failure record: its format, or a `status` of "stopped" on any record."""
    return record.get("record_format") == STOPPED_FORMAT or record.get("status") == STOPPED_STATUS


def refuse_stopped(record: Mapping[str, Any]) -> None:
    """Raise `StoppedRunRecord` for a failure record: it is never scored, gated or compared."""
    if is_stopped(record):
        raise StoppedRunRecord(
            f"{record.get('run_id')} is the failure record of a stopped run "
            f"({record.get('purpose')}): not a result, never scored, gated or compared"
        )


def _clean_details(details: Mapping[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, kind in STOP_DETAIL_KEYS.items():
        value = details.get(key)
        if value is None:
            continue
        if kind is list:
            if isinstance(value, list | tuple):
                clean[key] = [str(v) for v in value if _SAFE_TOKEN.fullmatch(str(v))]
        elif kind is float and isinstance(value, int | float) and not isinstance(value, bool):
            clean[key] = float(value)
        elif kind is int and isinstance(value, int) and not isinstance(value, bool):
            clean[key] = value
    return clean


def _extractor_counts(extractor: object) -> tuple[dict[str, int | None], set[str]]:
    """(calls attempted and cache hits, served models) from `extractor.stop_details()`, when the
    extractor has one; counts it does not report are None."""
    report = getattr(extractor, "stop_details", None)
    try:
        found: Mapping[str, Any] = report() if callable(report) else {}
    except Exception:  # the stop and its record matter more than the counts
        found = {}
    if not isinstance(found, Mapping):
        found = {}
    counts: dict[str, int | None] = {}
    for key in EXTRACTOR_COUNT_KEYS:
        value = found.get(key)
        ok = isinstance(value, int) and not isinstance(value, bool) and value >= 0
        counts[key] = value if ok else None
    served = found.get("models_served") or ()
    models = {str(m) for m in served if _SAFE_TOKEN.fullmatch(str(m))}
    return counts, models


def _outcome(p: Mapping[str, Any]) -> str:
    """The outcome class of a recorded prediction: "extracted" or its error class (our own
    labels, never document text)."""
    return _EXTRACTED if p["receipt"] is not None else str(p["error"] or "failed")


def stopped_record(
    config: RunConfig,
    exc: StopRun,
    *,
    started: datetime | None = None,
    git: tuple[str, bool] | tuple[str, bool, Mapping[str, Any]] | None = None,
    samples: int | None = None,
    repeats: Sequence[Mapping[str, Any]] = (),
    stopped_at: tuple[str, int] | None = None,
    extractor: object = None,
) -> dict[str, Any]:
    """The failure record of a run that `exc` stopped (follow-up 175).

    It carries the configuration, the commit and dirty flag, the stop's class and its clean
    details (quota ids, retry delay), where it stopped, the calls the extractor attempted and the
    cache hits (when it reports them), the outcome class of every prediction made so far and their
    counts, and the served models seen. No receipt, truth, accuracy, latency, token or cost
    figure: a stopped run is not a measurement. Format `STOPPED_FORMAT`, status "stopped", purpose
    "failed: <class>", run ID `stopped-eval-...`.
    """
    started = started or datetime.now(UTC)
    sha, dirty, tree = unpack_git(git if git is not None else git_snapshot())
    counts, served = _extractor_counts(extractor)
    per_repeat = []
    outcomes: dict[str, int] = {}
    made = 0
    for rep in repeats:
        rows = [{"sample_id": p["sample_id"], "outcome": _outcome(p)} for p in rep["predictions"]]
        for row in rows:
            outcomes[row["outcome"]] = outcomes.get(row["outcome"], 0) + 1
        served |= {
            str(p["model_served"])
            for p in rep["predictions"]
            if p.get("model_served") and _SAFE_TOKEN.fullmatch(str(p["model_served"]))
        }
        made += len(rows)
        per_repeat.append({"repeat": rep["repeat"], "predictions": rows})
    reason = type(exc).__name__
    adversarial = config.dataset == ADVERSARIAL_DATASET
    stop: dict[str, Any] = {
        "reason_class": reason,
        "during": "repeats" if stopped_at is not None else "prepare",
        "sample_id": stopped_at[0] if stopped_at else None,
        "repeat": stopped_at[1] if stopped_at else None,
        **_clean_details(exc.details),
    }
    return {
        "record_format": STOPPED_FORMAT,
        "status": STOPPED_STATUS,
        "run_id": f"{STOPPED_PREFIX}{new_run_id(started, adversarial=adversarial)}",
        "date": started.isoformat(),
        "stopped_at": datetime.now(UTC).isoformat(),
        "purpose": f"failed: {reason}",
        "pipeline_sha": sha,
        "working_tree_dirty": dirty,
        "working_tree": tree,
        "configuration": asdict(config),
        "schema": {"version": SCHEMA_VERSION, "sha256": schema_sha256()},
        "stop": stop,
        "calls_attempted": counts["calls_attempted"],
        "cache_hits": counts["cache_hits"],
        "progress": {
            "samples": samples,
            "repeats_configured": config.repeats,
            "predictions_made": made,
            "outcome_counts": dict(sorted(outcomes.items())),
            "per_repeat": per_repeat,
        },
        "models_served": sorted(served),
        "note": (
            "A stopped run: not a result. It holds outcome classes and counts only (no receipt, "
            "truth, accuracy, latency, token or cost figure); score, gate, gate-ci and winner "
            "refuse or skip it. calls_attempted and cache_hits are null when the extractor does "
            "not report them."
        ),
    }


def load_stopped_record(path: Path) -> dict[str, Any]:
    """A failure record; refuses anything else."""
    with path.open(encoding="utf-8") as f:
        record: dict[str, Any] = json.load(f)
    if record.get("record_format") != STOPPED_FORMAT or record.get("status") != STOPPED_STATUS:
        raise ValueError(f"{path}: not an {STOPPED_FORMAT} record")
    if not str(record.get("run_id", "")).startswith(STOPPED_PREFIX):
        raise ValueError(f"{path}: a failure record's run ID starts with {STOPPED_PREFIX!r}")
    if not isinstance(record.get("configuration"), dict):
        raise ValueError(f"{path}: a failure record carries its configuration")
    return record


def stopped_records(runs_dir: Path) -> list[dict[str, Any]]:
    """Every failure record (`STOPPED_GLOB`) in `runs_dir`, by file name."""
    return [load_stopped_record(p) for p in sorted(runs_dir.glob(STOPPED_GLOB))]


def rescore(record: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """Recompute the results offline; also say whether they equal the stored results.

    Raises `NotRescorable` for a record of another metric, normalisation or schema version.
    """
    results = compute_results(record)
    return results, results == record["results"]


# Configuration fields every winner input must state (none may be null) and share.
_SHARED_CONFIG: Final = (
    "split",
    "dataset",
    "dataset_revision",
    "overlay_version",
    "overlay_sha256",
    "sample_seed",
)


def _comparison(record: Mapping[str, Any]) -> dict[str, Any]:
    config = record["configuration"]
    samples = sorted(record["samples"], key=lambda s: s["id"])
    return {
        **{key: config.get(key) for key in _SHARED_CONFIG},
        "sample_set": config.get("sample_set"),
        "metric_version": record["metric_version"],
        "normalisation_version": record["normalisation_version"],
        "schema sha256": record["schema"]["sha256"],
        "sample ids": [s["id"] for s in samples],
        "truth labels": [s["truth"] for s in samples],
    }


_TEXT_EXPORT_NOTE: Final = re.compile(r"\btext export sha256 ([0-9a-f]{64})\b")


def text_export_of(record: Mapping[str, Any]) -> str | None:
    """The record's text-export sha256: its config field, else the one its notes state (records
    written before the field), else None."""
    config = record["configuration"]
    found = config.get("text_export_sha256")
    if found is not None:
        return str(found)
    match = _TEXT_EXPORT_NOTE.search(str(config.get("notes") or ""))
    return match.group(1) if match else None


def check_same_parse(records: Sequence[Mapping[str, Any]]) -> None:
    """Refuse records that read parsed text from different parsers (ADR 0014): every record
    that states a parser version states the same one, and the same text export. A record that
    read no parsed text (image-first) states neither and is not compared."""
    parsers = sorted(
        {str(v) for r in records if (v := r["configuration"].get("parser_version")) is not None}
    )
    if len(parsers) > 1:
        raise ValueError(
            f"records parsed by {len(parsers)} parser versions ({', '.join(parsers)}): a"
            " difference between modes would partly be the parser's (ADR 0014); re-run on one"
            " parser (INTAKE_EVALS_PARSER_VERSION)"
        )
    exports = sorted({e for r in records if (e := text_export_of(r)) is not None})
    if len(exports) > 1:
        raise ValueError(
            f"records read text from {len(exports)} text exports ({', '.join(exports)}): the"
            " stored text differs between them; re-run on one"
        )


def check_comparable(records: Sequence[Mapping[str, Any]]) -> None:
    """Refuse winner inputs that are not one model's screening on one sample (ADR 0014).

    Every record must be a dev-split run that states its dataset revision, overlay version and
    sha256 and sample seed, with at least `MIN_REPEATS` repeats, and all of them must agree on
    those, on the metric, normalisation and schema versions, which must be the code's (the rule
    re-scores them), on the samples and their truth, and on the parser and text export of the
    parsed text they read (`check_same_parse`). At most one model (provider, model
    requested, source, digest) besides the rules baseline, which every model shares.
    """
    if not records:
        raise ValueError("no records")
    for r in records:
        refuse_stopped(r)
    for r in records:
        config = r["configuration"]
        if config.get("split") != "dev":
            raise ValueError(
                f"{r['run_id']}: split {config.get('split')!r}; the winner rule applies to the "
                "dev screening (ADR 0014)"
            )
        if config.get("sample_set") is not None:
            raise ValueError(
                f"{r['run_id']}: sample set {config['sample_set']!r}; the winner rule applies to "
                "the seeded selection sample (ADR 0014)"
            )
        if config.get("prompt_candidate") is not None:
            raise ValueError(
                f"{r['run_id']} sent prompt candidate {config['prompt_candidate']}: the winner rule"
                " compares modes under the extract stage's prompt; use compare-prompts"
            )
        if len(r["repeats"]) < MIN_REPEATS:
            raise ValueError(
                f"{r['run_id']}: {len(r['repeats'])} repeat(s); the winner rule needs at least "
                f"{MIN_REPEATS} to measure spread (ADR 0014)"
            )
    check_same_sample(records)
    check_same_parse(records)
    check_same_gpu(records)
    check_current_versions(records[0])  # they all agree on the versions by now
    models = sorted(
        {
            tuple(
                str(r["configuration"].get(key))
                for key in ("provider", "model_requested", "model_source", "model_digest_requested")
            )
            for r in records
            if r["configuration"].get("provider") != "rules"
        }
    )
    if len(models) > 1:
        named = "; ".join(" ".join(m) for m in models)
        raise ValueError(
            f"records from more than one model ({named}): the winner rule is applied per model "
            "(ADR 0014); pass one model's records and the rules record"
        )


def check_same_gpu(records: Sequence[Mapping[str, Any]]) -> None:
    """Refuse winner inputs whose latencies come from different hardware (follow-up 660): the
    winner rule breaks a tie on median latency. Every model record (the rules baseline makes no
    model call) states the same `gpu`, None (not recorded) counting as a value of its own, and
    none holds a call replayed from the cache that was made on another GPU or an unknown one. A
    record whose predictions do not report their calls (written before follow-up 87) has no
    replay to check."""
    models = [r for r in records if r["configuration"].get("provider") != "rules"]
    stated = sorted({str(r["configuration"].get("gpu")) for r in models})
    if len(stated) > 1:
        raise ValueError(
            f"records ran on {len(stated)} GPUs ({', '.join(stated)}; None: not recorded): the"
            " latency tie-break would compare hardware; re-run on one GPU"
        )
    for r in models:
        own = r["configuration"].get("gpu")
        for rep in r["repeats"]:
            for p in rep["predictions"]:
                calls = p.get("calls")
                for c in calls if isinstance(calls, list) else ():
                    if (
                        isinstance(c, Mapping)
                        and c.get("cached") is True
                        and (own is None or c.get("gpu") != own)
                    ):
                        raise ValueError(
                            f"{r['run_id']}: a call replayed from the cache was made on GPU"
                            f" {_call_gpu(c)}, the record states {own or 'none'}: its latency is"
                            " not this GPU's; re-run with --no-cache"
                        )


def check_same_sample(records: Sequence[Mapping[str, Any]]) -> None:
    """Refuse records that were not scored on one sample under one metric (any split).

    Every record states its split, dataset revision and overlay version and sha256, and a dev
    record its sample seed (a test-split run takes every document and records no seed); all
    agree on those, on the seed, on the sample set (the dev holdout or not), on the metric,
    normalisation and schema versions, and on the sample ids and their truth; the image-mode records
    also on what they sent as images (`image_source_of`; follow-up 220), and the model records on
    their configured per-call timeout (`call_timeout_s`; follow-up 979; two runs that left it out
    but ran under different `INTAKE_OLLAMA_TIMEOUT_S` are not told apart, their notes state the
    value). The winner rule (`check_comparable`) and the CI gate (`intake_evals.gate`) both use it.
    """
    if not records:
        raise ValueError("no records")
    for r in records:
        refuse_stopped(r)
    for r in records:
        if is_adversarial(r):
            raise ValueError(
                f"{r['run_id']} is a run on the adversarial set ({ADVERSARIAL_DATASET}): an "
                "injection measurement, never compared or gated with accuracy runs"
            )
    for r in records:
        config = r["configuration"]
        required = [
            k for k in _SHARED_CONFIG if k != "sample_seed" or config.get("split") != "test"
        ]
        missing = [key for key in required if config.get(key) is None]
        if missing:
            raise ValueError(f"{r['run_id']}: the record does not state {', '.join(missing)}")
    first, base = records[0], _comparison(records[0])
    for r in records[1:]:
        other = _comparison(r)
        differ = [key for key in base if base[key] != other[key]]
        if differ:
            raise ValueError(
                f"{r['run_id']} and {first['run_id']} differ in {', '.join(differ)}: not comparable"
            )
    sources: dict[str, list[str]] = {}
    for r in records:
        source = image_source_of(r)
        if source is not None:
            sources.setdefault(source, []).append(str(r["run_id"]))
    if len(sources) > 1:
        named = "; ".join(f"{s}: {', '.join(ids)}" for s, ids in sorted(sources.items()))
        raise ValueError(
            f"image-mode records sent different images ({named}): a difference would partly be"
            " the images'; not comparable"
        )
    # A call cut by its timeout is a failed prediction, so a run allowed longer calls can score
    # higher on that alone. None (the extract worker's setting) is a value of its own.
    timeouts = {
        r["configuration"].get("call_timeout_s")
        for r in records
        if r["configuration"].get("provider") != "rules"
    }
    if len(timeouts) > 1:
        named = ", ".join(sorted("not set" if t is None else f"{t:g} s" for t in timeouts))
        raise ValueError(
            f"model records ran under different per-call timeouts (call_timeout_s: {named}): a"
            " difference would partly be the timeout's; not comparable (a run with its own"
            " timeout needs its own configuration name)"
        )


def image_source_of(record: Mapping[str, Any]) -> str | None:
    """What an image-mode record sent as images: its `image_source`, else `IMAGE_SOURCE_FILE`
    (every image-mode CORD record written before the field sent the file); None for a record
    that sent no image (the text modes, the rules)."""
    config = record["configuration"]
    if config.get("input_mode") not in _IMAGE_MODES:
        return None
    return str(config.get("image_source") or IMAGE_SOURCE_FILE)


def mode_result(record: Mapping[str, Any]) -> ModeResult:
    """A record as input to the winner rule (recomputed, not read from the stored summary)."""
    results = compute_results(record)
    accuracies = [fraction_from_json(r["field_accuracy"]) for r in results["per_repeat"]]
    if any(a is None for a in accuracies):
        raise ValueError(f"{record['run_id']}: a repeat scored no fields")
    return ModeResult(
        name=record["configuration"]["name"],
        accuracies=tuple(a for a in accuracies if a is not None),
        median_latency_s=results["summary"]["latency_s"]["median_per_doc"],
    )


def summary_lines(record: Mapping[str, Any]) -> list[str]:
    """Human-readable summary, every number read from the record's results."""
    s = record["results"]["summary"]

    def rate(key: str) -> str:
        v = s[key]
        if v is None:
            return f"{key}: undefined in at least one repeat"
        return (
            f"{key}: mean {v['mean']['value']:.4f}, spread {v['spread']['value']:.4f} "
            f"(best {v['best']:.4f}, worst {v['worst']:.4f})"
        )

    lat = s["latency_s"]
    config = record["configuration"]
    # CLAUDE.md §4: numbers from labels the audit has not covered say so wherever they appear.
    labels = "labels audited" if config.get("labels_audited") is True else "labels unaudited"
    return [
        f"{record['run_id']} ({config['name']}; {record['purpose']}; split {config['split']}; "
        f"{labels}; {s['docs']} docs x {s['repeats']} repeats)",
        *hardware_lines(config),
        *call_timeout_lines(config),
        *prompt_candidate_lines(config),
        rate("field_accuracy"),
        rate("fully_correct"),
        rate("item_precision"),
        rate("item_recall"),
        *_add_on_lines(s),
        f"median latency per doc {lat['median_per_doc']:.3f} s "
        f"(per-repeat median spread {lat['per_repeat_median_spread']:.3f} s)",
        f"failed calls {s['failed_calls']}, repair calls {s['repair_calls']}, "
        f"cost total ${s['cost_usd']['total']}, per doc ${s['cost_usd']['per_doc']} "
        f"(per-repeat spread ${s['cost_usd'].get('per_repeat_per_doc_spread', 'not recorded')})",
        _tokens_line(s),
        provenance_line(record),
        *_adversarial_lines(record["results"]),
    ]


def _add_on_lines(summary: Mapping[str, Any]) -> list[str]:
    """metric-v2's add-on rates; none for a record scored before them."""
    lines = []
    for key in ("fully_correct_with_add_ons", "add_on_precision", "add_on_recall"):
        if key not in summary:
            continue
        v = summary[key]
        label = f"{key} (parent item not checked)"
        lines.append(
            f"{label}: undefined in at least one repeat"
            if v is None
            else f"{label}: mean {v['mean']['value']:.4f}, spread {v['spread']['value']:.4f} "
            f"(best {v['best']:.4f}, worst {v['worst']:.4f})"
        )
    return lines


def hardware_lines(config: Mapping[str, Any]) -> list[str]:
    """The GPU line of an Ollama run's summary (follow-up 660); none for other providers. A record
    written before the field says "not recorded"."""
    gpu = config.get("gpu")
    if config.get("provider") not in GPU_PROVIDERS and gpu is None:
        return []
    if gpu is None:
        return ["gpu: not recorded (the record predates follow-up 660)"]
    return [f"gpu: {gpu} (as stated by the operator; Ollama does not report it)"]


def call_timeout_lines(config: Mapping[str, Any]) -> list[str]:
    """The summary line of a run with its own per-call timeout (follow-up 979); none without."""
    from intake_api.providers import MAX_CALL_TIMEOUT_S

    seconds = config.get("call_timeout_s")
    if seconds is None:
        return []
    line = f"per-call timeout: {seconds:g} s (set by the run config)"
    if seconds > MAX_CALL_TIMEOUT_S:
        line += (
            f"; over the extract worker's bound of {MAX_CALL_TIMEOUT_S:g} s: the worker would cut"
            " a call this run waited for"
        )
    return [line]


def prompt_candidate_lines(config: Mapping[str, Any]) -> list[str]:
    """The summary line of a prompt candidate's run; none for the extract stage's prompt."""
    name = config.get("prompt_candidate")
    if name is None:
        return []
    return [f"prompt candidate: {name} (not the extract stage's prompt)"]


def _adversarial_lines(results: Mapping[str, Any]) -> list[str]:
    found = results.get("adversarial")
    if not isinstance(found, Mapping):
        return []
    from intake_evals.adversarial import summary_lines as adversarial_lines

    return adversarial_lines(found)


def _tokens_line(s: Mapping[str, Any]) -> str:
    parts = []
    for key in ("input_tokens", "output_tokens"):
        t = s[key]
        if t["mean_per_doc"] is None:
            parts.append(f"{key}: not reported")
            continue
        spread = t.get("per_repeat_mean_spread")
        spread_text = "undefined in a repeat" if spread is None else f"{spread:.1f}"
        parts.append(
            f"{key}: mean {t['mean_per_doc']:.1f} per doc over {t['reported_for']} calls "
            f"(per-repeat spread {spread_text})"
        )
    return "; ".join(parts)
