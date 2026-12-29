"""The two records every eval module shares (3.2): a labelled sample and one prediction.

The CORD v2 loader (`intake_evals.cord`) produces `Sample`s; an extractor (the rules
baseline, or a model configuration) turns one `Sample` into one `Prediction`. Both are
immutable so a run cannot change its inputs after the fact.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from intake_schemas.receipt import Receipt


@dataclass(frozen=True)
class Sample:
    """One labelled document: the image the extractor sees and the ground truth it is scored on.

    `truth` is the dataset label mapped to the receipt schema (for CORD v2 via
    `intake_schemas.receipt.CORD_V2_FIELDS`), values as printed. `label_sha256` is the sha256 of
    the label as released (`audit.label_sha256`; None where no released label exists, as for
    hand-written samples): opt-in label exclusions match on it (`intake_evals.label_exclusions`).
    """

    id: str
    split: str
    image_path: Path
    truth: Receipt
    label_sha256: str | None = None


@dataclass(frozen=True)
class ModelCall:
    """Where one model call behind a prediction came from (follow-up 87).

    `kind` is "first" or "repair"; `cached` is True when the call's output was replayed from the
    local call cache instead of being made in this run; `called_on` is the UTC date (YYYY-MM-DD)
    the call was made: the original call's for a replay (the cache stores the date, not a
    time), or None when not known; `gpu` is the GPU the call was made on as the operator stated
    it (follow-up 660): the cache entry's for a replay, None when not known (a Gemini call, or an
    entry written before entries kept it)."""

    kind: str
    cached: bool
    called_on: str | None = None
    gpu: str | None = None


@dataclass(frozen=True)
class Prediction:
    """What one extractor call returned for one sample.

    `receipt` is None when the call failed; `error` then says why (never document text).
    `latency_s` is wall-clock seconds for the call; `cost_usd` is the recorded spend (0 for
    local models and the rules baseline).

    The fields after `error` are optional (defaults keep the five-field constructor valid):
    token counts as the provider reported them (None if not reported or no model call),
    the model the provider says served the call (Ollama digest, Gemini `modelVersion`), and
    the number of schema-repair calls made on top of the first call (ADR 0015), and the
    `pipeline_version` the extraction stage recorded on its `extraction_runs` row (None when no
    stage ran, as for the in-process rules baseline). The harness refuses a reported version
    that is not the run's commit, `"dev"` included (follow-up 41).

    `calls` says where each model call behind the prediction came from (follow-up 87): one
    `ModelCall` per call (the first, then the repair when one was needed), made in this run or
    replayed from the local call cache; `()` when no model call was needed (the rules baseline,
    a sample refused before any call); None when the extractor does not say, which a record
    reads as unknown, never as live.
    """

    sample_id: str
    receipt: Receipt | None
    latency_s: float
    cost_usd: Decimal
    error: str | None
    input_tokens: int | None = None
    output_tokens: int | None = None
    model_served: str | None = None
    repair_calls: int = 0
    pipeline_version: str | None = None
    calls: tuple[ModelCall, ...] | None = None
