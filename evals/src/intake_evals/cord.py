"""CORD v2 loader: a pinned, locally fetched snapshot into `Sample`s (section 3.1, ADR 0016).

Data flow:

1. `scripts/fetch_cord.py` downloads the pinned revision's parquet files into
   `evals/data/cord-v2/raw/<revision>/parquet/`, checks each against the committed manifest
   (`evals/data/cord-v2/manifest.json`), and unpacks each split with `write_split` into
   `raw/<revision>/<split>/` (`labels.jsonl` plus `images/`). Nothing under `raw/` is committed.
2. `load_split` reads one unpacked split, applies the label overlay (exclusions before mapping,
   corrections after) and maps each label to `Receipt` with `map_gt_parse`.
3. `dev_sample_ids` draws the seeded 30-document selection sample from the dev split.

Mapping rules (also in `docs/evals/dataset.md`; the scorer depends on them):

- Values stay exactly as labelled: "25.000" and "1,500" are kept as strings. Normalisation is the
  scorer's job (ADR 0016), so the label and the model output go through the same function.
- `menu` may be one object or a list; either becomes `line_items` in label order.
- A scalar labelled as a list of strings (one field spread over several boxes) is joined with a
  single space, in label order.
- A section given as a list of objects (`sub_total`, `total`) is merged; the same key twice with
  different values is a `CordFormatError` naming the document, which an overlay exclusion or
  correction resolves.
- Menu entries with none of nm/cnt/unitprice/price are dropped (they carry only labels we drop).
- Every labelled field outside `CORD_V2_FIELDS` and `CORD_V2_ADD_ON_FIELDS` is dropped and
  counted per path in `CordSplit.dropped`, so a report can say what was not scored.
- Nested sub-items (`menu.sub`, one object or a list) become the item's `add_ons` (receipt-v3),
  in label order, never line items of their own: they are add-ons or options of the item above
  them. A sub-item with none of nm/cnt/price is dropped and counted, like an empty menu entry.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from intake_evals.types import Sample
from intake_schemas.receipt import CORD_V2_ADD_ON_FIELDS, CORD_V2_FIELDS, AddOn, LineItem, Receipt

DATASET: Final = "naver-clova-ix/cord-v2"
# The Hugging Face commit every run reads (accessed 2026-12-24; last change on the hub 2022-07-19).
REVISION: Final = "7f0115a4b758a71d6473b8d085751692da2fef98"

DATA_DIR: Final = Path(__file__).resolve().parents[2] / "data" / "cord-v2"
RAW_DIR: Final = DATA_DIR / "raw"
MANIFEST_FILE: Final = DATA_DIR / "manifest.json"
OVERLAY_FILE: Final = DATA_DIR / "overlay-v0.json"

# Our split names (ADR 0016 says "dev") -> the names the hub uses.
HUB_SPLITS: Final[Mapping[str, str]] = {"train": "train", "dev": "validation", "test": "test"}
Split = Literal["train", "dev", "test"]

DEV_SAMPLE_SIZE: Final = 30
# Fixed before any run (ADR 0016: the seed is recorded). Changing it changes the selection sample.
DEV_SAMPLE_SEED: Final = 20261221
DEV_SPLIT_SIZE: Final = 100  # the pinned revision's dev split

LABELS_FILE: Final = "labels.jsonl"

_ITEM_FIELDS: Final[Mapping[str, str]] = {
    k.removeprefix("menu."): v.removeprefix("line_items[].")
    for k, v in CORD_V2_FIELDS.items()
    if k.startswith("menu.")
}
_ADD_ON_FIELDS: Final[Mapping[str, str]] = {
    k.removeprefix("menu.sub."): v.removeprefix("line_items[].add_ons[].")
    for k, v in CORD_V2_ADD_ON_FIELDS.items()
}
_SECTION_FIELDS: Final[Mapping[str, Mapping[str, str]]] = {
    section: {
        k.removeprefix(f"{section}."): v
        for k, v in CORD_V2_FIELDS.items()
        if k.startswith(f"{section}.")
    }
    for section in ("sub_total", "total")
}


class CordFormatError(ValueError):
    """A label that does not fit the documented CORD v2 shape. Names the document, never values."""


@dataclass(frozen=True)
class Mapped:
    receipt: Receipt
    dropped: Counter[str] = field(default_factory=Counter)


def _scalar(value: Any, path: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, int | float) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return " ".join(value)
    raise CordFormatError(f"{path}: expected a string, got {type(value).__name__}")


def _objects(value: Any, path: str) -> list[Mapping[str, Any]]:
    """`menu`, `menu.sub`, `sub_total`, `total` may each be one object or a list of them."""
    items = value if isinstance(value, list) else [value]
    for item in items:
        if not isinstance(item, Mapping):
            raise CordFormatError(f"{path}: expected an object, got {type(item).__name__}")
    return items


def _count_dropped(value: Any, path: str, dropped: Counter[str]) -> None:
    """Count every labelled leaf under `path` (objects and lists of objects recurse)."""
    if isinstance(value, Mapping):
        for key, sub in value.items():
            _count_dropped(sub, f"{path}.{key}", dropped)
    elif isinstance(value, list) and value and all(isinstance(v, Mapping) for v in value):
        for sub in value:
            _count_dropped(sub, path, dropped)
    else:
        dropped[path] += 1


def _add_ons(value: Any, dropped: Counter[str]) -> list[AddOn]:
    """`menu.sub` (one object or a list) as add-ons, in label order (receipt-v3)."""
    add_ons: list[AddOn] = []
    for entry in _objects(value, "menu.sub"):
        fields: dict[str, str | None] = {}
        for key, sub in entry.items():
            if key in _ADD_ON_FIELDS:
                fields[_ADD_ON_FIELDS[key]] = _scalar(sub, f"menu.sub.{key}")
            else:
                _count_dropped(sub, f"menu.sub.{key}", dropped)
        add_on = AddOn(**fields)
        if add_on == AddOn():
            dropped["menu.sub (entry with no mapped field)"] += 1
        else:
            add_ons.append(add_on)
    return add_ons


def map_gt_parse(gt_parse: Mapping[str, Any]) -> Mapped:
    """Map one CORD v2 `gt_parse` object to `Receipt`, counting what is dropped."""
    dropped: Counter[str] = Counter()
    items: list[LineItem] = []
    scalars: dict[str, str | None] = {}

    for section, value in gt_parse.items():
        if section == "menu":
            for entry in _objects(value, "menu"):
                fields: dict[str, str | None] = {}
                add_ons: list[AddOn] = []
                for key, sub in entry.items():
                    if key in _ITEM_FIELDS:
                        fields[_ITEM_FIELDS[key]] = _scalar(sub, f"menu.{key}")
                    elif key == "sub":
                        add_ons = _add_ons(sub, dropped)
                    else:
                        _count_dropped(sub, f"menu.{key}", dropped)
                item = LineItem(**fields, add_ons=add_ons)
                if LineItem(**fields) == LineItem():
                    # No item field: not a purchased item, even with sub-items under it (no
                    # CORD v2 dev or test entry is one, checked 2026-12-31).
                    dropped["menu (entry with no mapped field)"] += 1
                    if add_ons:
                        dropped["menu.sub (under an entry with no mapped field)"] += len(add_ons)
                else:
                    items.append(item)
        elif section in _SECTION_FIELDS:
            wanted = _SECTION_FIELDS[section]
            for group in _objects(value, section):
                for key, sub in group.items():
                    if key not in wanted:
                        _count_dropped(sub, f"{section}.{key}", dropped)
                        continue
                    target, text = wanted[key], _scalar(sub, f"{section}.{key}")
                    if target in scalars and scalars[target] != text:
                        raise CordFormatError(
                            f"{section}.{key} labelled twice with different values"
                        )
                    scalars[target] = text
        else:  # void_menu, void_total and anything else: not scored
            _count_dropped(value, section, dropped)

    return Mapped(Receipt(line_items=items, **scalars), dropped)


# --- label overlay (ADR 0016) -------------------------------------------------------------


class _OverlayModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Exclusion(_OverlayModel):
    id: str
    reason: str = Field(min_length=1)


class Correction(_OverlayModel):
    """Set one value in the mapped `Receipt`.

    `path` is a top-level field (`total`), one line-item field (`line_items[2].price`), or
    `line_items` (the whole list, for missing or extra items). `was` must equal the mapped value
    before correction, so a correction can never silently apply to a label it was not written for.
    """

    id: str
    path: str
    was: JsonValue
    value: JsonValue
    reason: str = Field(min_length=1)


class Overlay(_OverlayModel):
    dataset: str
    revision: str
    version: str
    # Whether the label audit (ADR 0016) has covered this overlay. Required, so every overlay
    # says it; a run copies it into its record and an unaudited one prints "labels unaudited".
    audited: bool
    exclusions: tuple[Exclusion, ...] = ()
    corrections: tuple[Correction, ...] = ()

    def sha256(self) -> str:
        """Content hash recorded next to the version, so an edited file without a bump shows."""
        canon = json.dumps(self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(canon.encode("utf-8")).hexdigest()


_ID: Final = re.compile(r"cord-v2-(train|dev|test)-\d{4,}")


def load_overlay(path: Path = OVERLAY_FILE) -> Overlay:
    overlay = Overlay.model_validate_json(path.read_text(encoding="utf-8"))
    if overlay.dataset != DATASET or overlay.revision != REVISION:
        raise CordFormatError(f"overlay {path.name} is for {overlay.dataset}@{overlay.revision}")
    for entry_id in [e.id for e in overlay.exclusions] + [c.id for c in overlay.corrections]:
        if not _ID.fullmatch(entry_id):
            raise CordFormatError(f"overlay id {entry_id!r} is not a CORD v2 sample id")
    seen: set[str] = set()
    for exclusion in overlay.exclusions:
        if exclusion.id in seen:
            raise CordFormatError(f"overlay excludes {exclusion.id} twice")
        seen.add(exclusion.id)
    return overlay


_ITEM_PATH = re.compile(r"line_items\[(\d+)\]\.(\w+)")


def apply_correction(receipt: Receipt, correction: Correction) -> Receipt:
    data = receipt.model_dump(mode="json")
    if match := _ITEM_PATH.fullmatch(correction.path):
        index, key = int(match[1]), match[2]
        if index >= len(data["line_items"]) or key not in data["line_items"][index]:
            raise CordFormatError(f"{correction.id}: no field at {correction.path}")
        holder = data["line_items"][index]
    elif correction.path in data:
        holder, key = data, correction.path
    else:
        raise CordFormatError(f"{correction.id}: no field at {correction.path}")
    if holder[key] != correction.was:
        raise CordFormatError(f"{correction.id}: {correction.path} no longer matches `was`")
    holder[key] = correction.value
    return Receipt.model_validate(data)


# --- unpacked snapshot ----------------------------------------------------------------------


def sample_id(split: str, image_id: int) -> str:
    return f"cord-v2-{split}-{image_id:04d}"


def _image_suffix(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    raise CordFormatError("image is neither PNG nor JPEG")


def _parse_ground_truth(text: str, where: str) -> dict[str, Any]:
    try:
        gt = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CordFormatError(f"{where}: ground_truth is not JSON") from exc
    if not isinstance(gt, dict) or not isinstance(gt.get("gt_parse"), dict):
        raise CordFormatError(f"{where}: ground_truth has no gt_parse object")
    return gt


def write_split(rows: Iterable[tuple[bytes, str]], split: Split, dest: Path) -> int:
    """Unpack one split's `(image bytes, ground_truth string)` rows into `dest`.

    The id comes from `meta.image_id`, falling back to the row index. `ground_truth` is stored
    verbatim. Returns the number of rows written.
    """
    images = dest / "images"
    images.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    count = 0
    with (dest / LABELS_FILE).open("w", encoding="utf-8", newline="\n") as out:
        for row, (image, ground_truth) in enumerate(rows):
            gt = _parse_ground_truth(ground_truth, f"{split} row {row}")
            image_id = gt.get("meta", {}).get("image_id", row)
            sid = sample_id(split, int(image_id))
            if sid in seen:
                raise CordFormatError(f"{sid}: duplicate image_id in {split}")
            seen.add(sid)
            name = f"{sid}{_image_suffix(image)}"
            (images / name).write_bytes(image)
            record = {
                "id": sid,
                "row": row,
                "image": f"images/{name}",
                "ground_truth": ground_truth,
            }
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
            count += 1
    return count


@dataclass(frozen=True)
class CordSplit:
    """One loaded split plus what a run must record about it (PROJECT.md §6)."""

    split: Split
    revision: str
    overlay_version: str
    overlay_sha256: str
    labels_audited: bool
    all_ids: tuple[str, ...]  # before exclusions, in label-file order
    samples: tuple[Sample, ...]
    excluded: tuple[Exclusion, ...]
    dropped: Counter[str]

    def select(self, ids: Iterable[str]) -> tuple[Sample, ...]:
        wanted = set(ids)
        return tuple(s for s in self.samples if s.id in wanted)


def split_dir(split: Split, root: Path = RAW_DIR, revision: str = REVISION) -> Path:
    return root / revision / split


def load_split(
    split: Split,
    *,
    root: Path = RAW_DIR,
    overlay: Overlay | None = None,
) -> CordSplit:
    """Load one unpacked split, apply the overlay and map every label to `Receipt`."""
    overlay = overlay if overlay is not None else load_overlay()
    base = split_dir(split, root, overlay.revision)
    labels = base / LABELS_FILE
    if not labels.is_file():
        raise FileNotFoundError(f"{labels} is missing: run scripts/fetch_cord.py (see dataset.md)")

    exclusions = {e.id: e for e in overlay.exclusions}
    corrections: dict[str, list[Correction]] = {}
    for correction in overlay.corrections:
        corrections.setdefault(correction.id, []).append(correction)

    all_ids: list[str] = []
    samples: list[Sample] = []
    dropped: Counter[str] = Counter()
    with labels.open(encoding="utf-8") as lines:
        for line in lines:
            record = json.loads(line)
            sid = record["id"]
            all_ids.append(sid)
            if sid in exclusions:
                continue
            gt = _parse_ground_truth(record["ground_truth"], sid)
            try:
                mapped = map_gt_parse(gt["gt_parse"])
            except CordFormatError as exc:
                raise CordFormatError(f"{sid}: {exc}") from exc
            receipt = mapped.receipt
            for correction in corrections.pop(sid, []):
                receipt = apply_correction(receipt, correction)
            dropped.update(mapped.dropped)
            label_sha256 = hashlib.sha256(record["ground_truth"].encode("utf-8")).hexdigest()
            samples.append(Sample(sid, split, base / record["image"], receipt, label_sha256))

    # Ids carry their split. An overlay entry for this split that matched nothing is a typo, and
    # a correction to an excluded document is a contradiction: both fail loudly.
    prefix = f"cord-v2-{split}-"
    known = set(all_ids)
    stale = sorted(
        {i for i in exclusions if i.startswith(prefix) and i not in known}
        | {i for i in corrections if i.startswith(prefix)}
    )
    if stale:
        raise CordFormatError(f"overlay entries match no loaded {split} sample: {', '.join(stale)}")

    return CordSplit(
        split=split,
        revision=overlay.revision,
        overlay_version=overlay.version,
        overlay_sha256=overlay.sha256(),
        labels_audited=overlay.audited,
        all_ids=tuple(all_ids),
        samples=tuple(samples),
        excluded=tuple(exclusions[i] for i in all_ids if i in exclusions),
        dropped=dropped,
    )


def dev_sample_ids(
    all_ids: Sequence[str], n: int = DEV_SAMPLE_SIZE, seed: int = DEV_SAMPLE_SEED
) -> tuple[str, ...]:
    """The seeded selection sample (ADR 0016), sorted by id.

    Drawn from every dev id before overlay exclusions, so a later exclusion shrinks the sample
    (and the run records that) instead of silently swapping a different document in.
    """
    population = sorted(set(all_ids))
    if n > len(population):
        raise ValueError(f"asked for {n} of {len(population)} ids")
    rng = random.Random(seed)  # noqa: S311 (reproducible sampling, not security)
    return tuple(sorted(rng.sample(population, n)))


def dev_holdout_ids(all_ids: Sequence[str]) -> tuple[str, ...]:
    """The dev ids the seeded selection sample left out, sorted (docs/evals/dev-holdout.md).

    Drawn from every dev id before overlay exclusions, as `dev_sample_ids` is, so the two sets
    are disjoint and together are the whole split.
    """
    return tuple(sorted(set(all_ids) - set(dev_sample_ids(all_ids))))
