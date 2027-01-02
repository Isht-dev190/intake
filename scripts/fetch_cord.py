"""Fetch the pinned CORD v2 snapshot and unpack it for the eval harness (section 3.1, ADR 0016).

Downloads the parquet files of the chosen splits at the pinned Hugging Face revision into the
gitignored `evals/data/cord-v2/raw/<revision>/parquet/`, checks each file's size and sha256
against `evals/data/cord-v2/manifest.json` (the hub's own LFS metadata), then unpacks each split
into `raw/<revision>/<split>/` (`labels.jsonl` plus `images/`) for `intake_evals.cord`.

No token: the dataset is public and ungated. The default is dev and test only (about 476 MB, per
the manifest); train (about 1.83 GB) is not used by ADR 0016 and needs `--splits train`.

    cd apps/api                       # intake-evals is a dev dependency of this environment
    uv run --with pyarrow python ../../scripts/fetch_cord.py   # download, verify, unpack
    uv run python ../../scripts/fetch_cord.py --no-unpack     # download and verify only

pyarrow is needed only for unpacking (parquet); see docs/evals/dataset.md for the dependency
proposal. Writes `raw/<revision>/fetch.json` recording what was fetched and when.
"""

import argparse
import hashlib
import json
import sys
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from intake_evals.cord import MANIFEST_FILE, RAW_DIR, Split, split_dir, write_split

HUB = "https://huggingface.co/datasets"
CHUNK = 1 << 20


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def fetch(url: str, dest: Path, size: int, sha256: str) -> str:
    """Download `url` to `dest` unless a verified copy is there. Returns 'kept' or 'fetched'."""
    if dest.is_file() and dest.stat().st_size == size and sha256_of(dest) == sha256:
        return "kept"
    part = dest.with_name(dest.name + ".part")
    digest, written = hashlib.sha256(), 0
    request = urllib.request.Request(url, headers={"User-Agent": "intake-evals-fetch"})  # noqa: S310 (fixed https URL)
    with urllib.request.urlopen(request, timeout=60) as response, part.open("wb") as out:  # noqa: S310
        while chunk := response.read(CHUNK):
            digest.update(chunk)
            out.write(chunk)
            written += len(chunk)
            print(f"\r  {dest.name}: {written / 1e6:,.0f} / {size / 1e6:,.0f} MB", end="")
    print()
    if written != size or digest.hexdigest() != sha256:
        part.unlink()
        raise SystemExit(f"{dest.name}: size or sha256 does not match the manifest; deleted")
    part.replace(dest)
    return "fetched"


def parquet_rows(files: list[Path]) -> Iterator[tuple[bytes, str]]:
    try:
        import pyarrow.parquet as pq  # type: ignore[import-not-found,unused-ignore]  # optional
    except ImportError:
        raise SystemExit("unpacking needs pyarrow: uv run --with pyarrow python ...") from None
    for path in files:
        table = pq.read_table(path, columns=["image", "ground_truth"])
        for image, ground_truth in zip(
            table.column("image").to_pylist(), table.column("ground_truth").to_pylist(), strict=True
        ):
            yield image["bytes"], ground_truth


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--splits", nargs="+", choices=["dev", "test", "train"], default=["dev", "test"]
    )
    parser.add_argument("--root", type=Path, default=RAW_DIR)
    parser.add_argument("--no-unpack", action="store_true")
    args = parser.parse_args()

    manifest: dict[str, Any] = json.loads(MANIFEST_FILE.read_text(encoding="utf-8"))
    revision = manifest["revision"]
    store = args.root / revision / "parquet"
    store.mkdir(parents=True, exist_ok=True)

    record: dict[str, Any] = {
        "dataset": manifest["dataset"],
        "revision": revision,
        "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "files": [],
        "rows": {},
    }
    by_split: dict[Split, list[Path]] = {}
    for entry in manifest["files"]:
        if entry["split"] not in args.splits:
            continue
        dest = store / Path(entry["path"]).name
        url = f"{HUB}/{manifest['dataset']}/resolve/{revision}/{entry['path']}"
        status = fetch(url, dest, entry["size"], entry["sha256"])
        print(f"{status}: {entry['path']} (sha256 ok)")
        record["files"].append({**entry, "status": status})
        by_split.setdefault(entry["split"], []).append(dest)

    mismatched: list[str] = []
    if not args.no_unpack:
        for split, files in by_split.items():
            count = write_split(parquet_rows(files), split, split_dir(split, args.root, revision))
            record["rows"][split] = count
            expected = manifest["rows"][split]
            print(f"unpacked {split}: {count} rows (source states {expected})")
            if count != expected:
                mismatched.append(f"{split}: {count} rows, the source states {expected}")

    (args.root / revision / "fetch.json").write_text(
        json.dumps(record, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    if mismatched:
        print("row counts differ from the source:", *mismatched, sep="\n  ", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
