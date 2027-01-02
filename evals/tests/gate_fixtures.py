"""Builds the gate's committed test fixtures (evals/tests/fixtures/gate/, docs/evals/gate.md).

Run from apps/api to regenerate them after a schema, metric or rules change makes the committed
ones stale (the gate then refuses or reports differing stored results):

    uv run --no-sync python ../../evals/tests/gate_fixtures.py

Every record here is synthetic (`dataset` "synthetic", purpose "test fixture (not a result)"):
hand-written truth, scripted predictions, a fixed date, git SHA and clock. None is a result.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from intake_evals import synthetic
from intake_evals.harness import FIXTURE_PURPOSE, RunConfig, fill_config, run_eval
from intake_evals.types import ModelCall, Prediction, Sample
from intake_schemas.receipt import Receipt

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "gate"
NOW = datetime(2026, 12, 25, 9, 0, 0, tzinfo=UTC)

SAMPLES = (
    Sample(
        "fx-0001", "dev", Path("unused"), Receipt(subtotal="10.000", tax="1.000", total="11.000")
    ),
    Sample("fx-0002", "dev", Path("unused"), Receipt(total="5.000", cash="10.000", change="5.000")),
    Sample(
        "fx-0003",
        "dev",
        Path("unused"),
        Receipt(subtotal="20.000", service_charge="1.000", total="21.000"),
    ),
)

CONFIG = RunConfig(
    name="fixture/scripted",
    purpose=FIXTURE_PURPOSE,
    provider="fake",
    input_mode="text-first",
    thinking=False,
    split="dev",
    model_requested="fake-model",
    dataset="synthetic",
    dataset_revision="fixture-v1",
    overlay_version="none",
    overlay_sha256="none",
    sample_seed=0,
    repeats=3,
    notes="gate test fixture: scripted predictions on hand-written truth; not a result",
)

# repeat -> sample id -> field -> predicted value (where it differs from the truth).
Schedule = Mapping[int, Mapping[str, Mapping[str, str]]]

BASELINE: Schedule = {2: {"fx-0001": {"tax": "1.100"}}}
# Within the spread: one wrong field in two of the repeats.
PASS: Schedule = {1: {"fx-0002": {"cash": "1.000"}}, 3: {"fx-0003": {"subtotal": "2.000"}}}
# Every total wrong in every repeat: a drop far beyond either spread.
DROP: Schedule = {r: {s.id: {"total": "0"} for s in SAMPLES} for r in (1, 2, 3)}


def ticking() -> Callable[[], float]:
    ticks: Iterator[float] = iter(float(i) for i in range(10_000))
    return lambda: next(ticks)


def scripted(
    schedule: Schedule, model_calls: tuple[ModelCall, ...] | None = None
) -> Callable[[Sample], Prediction]:
    """`model_calls`: what each prediction reports about its calls (follow-up 87); None, the
    committed fixtures' default, says nothing (unknown provenance)."""
    calls: dict[str, int] = {}

    def extract(sample: Sample) -> Prediction:
        repeat = calls[sample.id] = calls.get(sample.id, 0) + 1
        changes = schedule.get(repeat, {}).get(sample.id, {})
        receipt = sample.truth.model_copy(update=dict(changes))
        return Prediction(
            sample.id, receipt, 0.25, Decimal(0), None, model_served="fake", calls=model_calls
        )

    return extract


def scripted_record(
    run_id: str,
    schedule: Schedule,
    *,
    model_calls: tuple[ModelCall, ...] | None = None,
    **config: Any,
) -> dict[str, Any]:
    run_config = RunConfig(**{**asdict(CONFIG), **config})
    record = run_eval(
        run_config,
        SAMPLES,
        scripted(schedule, model_calls),
        now=NOW,
        git=lambda: ("fixture", False),
        clock=ticking(),
    )
    record["run_id"] = run_id
    return record


def rules_synthetic_record(run_id: str) -> dict[str, Any]:
    """The rules baseline on the synthetic texts, as the CI step runs it (fixed clock and date)."""
    config = RunConfig.from_json(
        json.loads((FIXTURES / "rules-synthetic.json").read_text(encoding="utf-8"))
    )
    sample_set = synthetic.samples()
    extractor = synthetic.rules_extractor()
    extractor.clock = ticking()
    config = fill_config(config, sample_set.run_fields, extractor.prepare(list(sample_set)))
    record = run_eval(
        config,
        list(sample_set),
        extractor,
        now=NOW,
        git=lambda: ("fixture", False),
        clock=ticking(),
    )
    record["run_id"] = run_id
    return record


def build() -> dict[str, dict[str, Any]]:
    return {
        "baseline.json": scripted_record("fixture-gate-baseline", BASELINE),
        "candidate-pass.json": scripted_record("fixture-gate-candidate-pass", PASS),
        "candidate-drop.json": scripted_record("fixture-gate-candidate-drop", DROP),
        "candidate-incomparable.json": scripted_record(
            "fixture-gate-candidate-incomparable", PASS, dataset_revision="fixture-v2"
        ),
        "rules-synthetic-baseline.json": rules_synthetic_record("fixture-rules-synthetic-baseline"),
    }


def write(out: Path = FIXTURES) -> None:
    for name, record in build().items():
        with (out / name).open("w", encoding="utf-8", newline="\n") as f:
            json.dump(record, f, indent=2, ensure_ascii=False)
            f.write("\n")
        print(f"wrote {out / name}")


if __name__ == "__main__":
    write()
