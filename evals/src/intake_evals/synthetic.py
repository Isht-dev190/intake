"""Synthetic test fixtures for the CI gate's rules-baseline path (3.4, docs/evals/gate.md).

The real rules baseline reads Docling text of CORD images, which needs the dataset and the
parse stack; CI has neither. This module instead runs the same rules (`intake_api.baseline`) on
hand-written receipt texts with hand-written labels (`evals/tests/fixtures/gate/
rules_synthetic_samples.json`), so a change to the rules that scores worse on them fails the gate
in CI. The records are test fixtures (`dataset` "synthetic", purpose "test fixture (not a
result)"): `write_record` refuses to put them in docs/runs/, and no number from them is a result.

- `--samples intake_evals.synthetic:samples`: the fixture's samples; the dataset revision is the
  sha256 of the fixture file, so an edit to it makes old records incomparable (exit 2, regenerate).
- `--extractor intake_evals.synthetic:rules_extractor`: `baseline.extract_receipt` on the text.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from intake_api import baseline
from intake_evals.adapters import SampleSet
from intake_evals.harness import REPO_ROOT
from intake_evals.types import Prediction, Sample
from intake_schemas.receipt import Receipt

FIXTURE: Final = (
    REPO_ROOT / "evals" / "tests" / "fixtures" / "gate" / "rules_synthetic_samples.json"
)


def _load(path: Path) -> tuple[str, dict[str, Any]]:
    raw = path.read_bytes().replace(b"\r\n", b"\n")  # a checkout's line endings change nothing
    return "sha256:" + hashlib.sha256(raw).hexdigest(), json.loads(raw)


def samples(path: Path = FIXTURE) -> SampleSet:
    digest, data = _load(path)
    split = data["split"]
    found = tuple(
        Sample(s["id"], split, path, Receipt.model_validate(s["truth"])) for s in data["samples"]
    )
    return SampleSet(found, {"dataset_revision": digest})


@dataclass
class SyntheticRulesExtractor:
    """`Sample -> Prediction`: the rules baseline on the fixture's text for that sample."""

    texts: Mapping[str, str]
    clock: Callable[[], float] = time.perf_counter
    _seen: set[str] = field(default_factory=set, init=False)

    def prepare(self, samples: Sequence[Sample]) -> dict[str, Any]:
        unknown = sorted(s.id for s in samples if s.id not in self.texts)
        if unknown:
            raise ValueError(f"no synthetic text for {', '.join(unknown)}")
        return {
            "model_requested": baseline.BASELINE_VERSION,
            "prompt_sha256": baseline.config_hash(),
        }

    def __call__(self, sample: Sample) -> Prediction:
        start = self.clock()
        receipt = baseline.extract_receipt(self.texts[sample.id])
        return Prediction(
            sample.id,
            receipt,
            self.clock() - start,
            Decimal(0),
            None,
            model_served=baseline.BASELINE_VERSION,
            calls=(),  # no model call, as the real rules adapter reports (follow-up 87)
        )


def rules_extractor(path: Path = FIXTURE) -> SyntheticRulesExtractor:
    _, data = _load(path)
    return SyntheticRulesExtractor({s["id"]: s["text"] for s in data["samples"]})
