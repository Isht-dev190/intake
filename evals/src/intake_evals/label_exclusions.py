"""Opt-in exclusion of documents whose labels contradict themselves (S3.1, label-audit.md).

A list (`evals/configs/label-exclusions-<version>.json`, format `label-exclusions-v1`) names the
documents a recorded label audit (`intake_evals.audit`) found `inconsistent`, each by sample id
**and** the sha256 of its released label (`audit.label_sha256`), with the audit run it came from.

How a run uses it (a proposal for the maintainer; off by default):

- A run config sets `"label_exclusions": "<version>"`; with null (the default) nothing changes.
  Refused on the test split (published results) until the maintainer decides (follow-up 188).
- Before any call, the CLI drops the listed samples from the run (`exclusion_fields`) and fills
  `label_exclusions_sha256` (the list's content hash) and a note naming the dropped ids into the
  record's configuration. A listed sample whose label sha256 differs from the list's is refused:
  an entry never applies to a label it was not written for.
- Never applied to an existing record: records are not edited, and re-scoring reads the samples a
  record holds.

The overlay (`cord.Overlay`, ADR 0016) stays the place for exclusions and corrections someone has
checked against the image; this list holds only what the automated checks found.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from intake_evals.cord import DATASET, REVISION
from intake_evals.types import Sample

FORMAT: Final = "label-exclusions-v1"
CONFIG_DIR: Final = Path(__file__).resolve().parents[2] / "configs"
_ID: Final = re.compile(r"cord-v2-(train|dev|test)-\d{4,}")
_VERSION: Final = re.compile(r"v[0-9]+")


class LabelExclusionError(ValueError):
    """A list that does not fit, or a sample whose label is not the one an entry was written for."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Entry(_Model):
    id: str
    label_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    checks: tuple[str, ...] = Field(min_length=1)
    reason: str = Field(min_length=1)


class LabelExclusions(_Model):
    format: Literal["label-exclusions-v1"]
    dataset: str
    revision: str
    version: str
    source_run_id: str = Field(min_length=1)
    check_version: str = Field(min_length=1)
    note: str = ""
    entries: tuple[Entry, ...] = ()

    def sha256(self) -> str:
        canon = json.dumps(self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def path_for(version: str, directory: Path | None = None) -> Path:
    if not _VERSION.fullmatch(version):
        raise LabelExclusionError(f"label exclusions version {version!r} is not v<number>")
    return (directory or CONFIG_DIR) / f"label-exclusions-{version}.json"


def check(exclusions: LabelExclusions) -> LabelExclusions:
    if exclusions.dataset != DATASET or exclusions.revision != REVISION:
        raise LabelExclusionError(
            f"label exclusions {exclusions.version} are for "
            f"{exclusions.dataset}@{exclusions.revision}"
        )
    seen: set[str] = set()
    for entry in exclusions.entries:
        if not _ID.fullmatch(entry.id):
            raise LabelExclusionError(f"{entry.id!r} is not a CORD v2 sample id")
        if entry.id in seen:
            raise LabelExclusionError(f"label exclusions list {entry.id} twice")
        seen.add(entry.id)
    return exclusions


def load(version: str, directory: Path | None = None) -> LabelExclusions:
    path = path_for(version, directory)
    exclusions = check(LabelExclusions.model_validate_json(path.read_text(encoding="utf-8")))
    if exclusions.version != version:
        raise LabelExclusionError(f"{path.name} says version {exclusions.version!r}")
    return exclusions


REASON: Final = (
    "{check_version} found labelled values that contradict each other ({checks}) and no "
    "explanation it knows; not checked against the image: a label error or a receipt quirk"
)


def from_record(record: Mapping[str, Any], version: str) -> LabelExclusions:
    """The list for an audit record's `exclusion_candidates` (inconsistent documents only)."""
    entries = tuple(
        Entry(
            id=c["id"],
            label_sha256=c["label_sha256"],
            checks=tuple(c["checks"]),
            reason=REASON.format(
                check_version=record["check_version"], checks=", ".join(c["checks"])
            ),
        )
        for c in record["exclusion_candidates"]
    )
    path_for(version)  # the version's shape
    return check(
        LabelExclusions(
            format=FORMAT,
            dataset=record["dataset"],
            revision=record["dataset_revision"],
            version=version,
            source_run_id=record["run_id"],
            check_version=record["check_version"],
            note=(
                "Opt-in, off by default: a run config uses it only with "
                f'"label_exclusions": "{version}" (docs/evals/label-audit.md). Never applied to '
                "an existing record."
            ),
            entries=entries,
        )
    )


def write(exclusions: LabelExclusions, path: Path) -> Path:
    """Write the list; never overwrite one (a change is a new version)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(exclusions.model_dump(mode="json"), f, indent=2, ensure_ascii=False)
        f.write("\n")
    return path


def apply(samples: Sequence[Sample], exclusions: LabelExclusions) -> tuple[list[Sample], list[str]]:
    """(kept samples, excluded ids). Entries for documents not in `samples` are ignored; a listed
    sample without a label sha256, or with another one, is refused."""
    entries = {e.id: e for e in exclusions.entries}
    kept: list[Sample] = []
    excluded: list[str] = []
    for sample in samples:
        entry = entries.get(sample.id)
        if entry is None:
            kept.append(sample)
            continue
        if sample.label_sha256 != entry.label_sha256:
            raise LabelExclusionError(
                f"{sample.id}: its label is not the one label exclusions {exclusions.version} "
                "were written for (label sha256 differs or is unknown)"
            )
        excluded.append(sample.id)
    return kept, excluded


def exclusion_fields(
    version: str | None,
    recorded_sha256: str | None,
    samples: Sequence[Sample],
    directory: Path | None = None,
) -> tuple[list[Sample], dict[str, Any]]:
    """For a run config's `label_exclusions` and `label_exclusions_sha256`: the samples to run and
    the config fields to fill (`harness.fill_config`). With no version, the samples unchanged."""
    if version is None:
        if recorded_sha256 is not None:
            raise LabelExclusionError("label_exclusions_sha256 is set without label_exclusions")
        return list(samples), {}
    # Until the maintainer decides whether published runs may use exclusions (follow-up 188),
    # never on the test split: an automated, image-unchecked list must not curate the test set
    # before ADR 0016's blind audit.
    if any(sample.split == "test" for sample in samples):
        raise LabelExclusionError(
            "label exclusions are refused on the test split until the maintainer decides "
            "(follow-up 188)"
        )
    exclusions = load(version, directory)
    kept, excluded = apply(samples, exclusions)
    note = (
        f"label exclusions {version} (opt-in; from {exclusions.source_run_id}, "
        f"{exclusions.check_version}): {len(excluded)} of {len(samples)} samples excluded"
    )
    if excluded:
        note += f" ({', '.join(excluded)})"
    return kept, {"label_exclusions_sha256": exclusions.sha256(), "notes": note}
