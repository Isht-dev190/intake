"""CORD orientation probe (follow-up 324): how many CORD v2 dev and test photos are rotated.

Image inputs with no EXIF orientation are read as they are (the parser runs Tesseract on images
without its orientation model, `child.IMAGE_TESSDATA`), so a sideways or upside-down receipt
would read as noise. This probe asks Tesseract's orientation and script detection (`--psm 0`,
with the image's own tessdata, which holds `osd.traineddata`) about every image of the pinned
snapshot, and records per sample id what it found.

    python scripts/probe_cord_orientation.py                  # one-off sandboxed containers
    python scripts/probe_cord_orientation.py --mode exec      # into the running parser instead

The snapshot is `$INTAKE_EVALS_CORD_DIR`, else `evals/data/cord-v2/raw/<pinned revision>` (as
`intake_evals.adapters.snapshot_dir`; the folder must be named after the revision). Each image is
read from `<split>/labels.jsonl`'s path, checked against `evals/data/cord-v2/images-sha256.json`
(an image whose bytes differ is not sent) and piped to Tesseract on stdin: no file is copied
into any container and no volume or network is added.

Two modes, the same command (`tesseract stdin stdout --psm 0`) as the children's uid 10010:
- `run` (default): one `docker run --rm` per image of the `intake-parser:dev` image, started by
  the image ID recorded at the start (`--pull never`, so the tag can't move under the run), with
  no network, a read-only root, a small tmpfs, no capabilities, `no-new-privileges`, no IPC, and
  memory (no swap beyond it), CPU and pids limits. The running parser is not touched.
- `exec` (opt-in): `docker exec -i -u 10010:10010` into the dev stack's running `parser`
  container. Run is preferred because exec runs as the children's uid inside the live parser:
  it competes with real parses for the container's CPU and memory, its answers come from the
  container that reads untrusted documents, and the supervisor kills every other process at the
  cleanup after each parse (a `docker exec` session included). An image whose call was killed is
  tried once more, and recorded as `killed` if it is killed again.

Recorded (`docs/runs/cord-orientation-<ts>-<hex>.json`), per sample id only: the orientation in
degrees, Tesseract's rotate value, its orientation confidence and the script it names, or
`failed` with a fixed reason (`too_few_characters`: Tesseract found too little text to say;
`killed`, `timeout`, `exit_<n>`, `no_answer_fields`; `hash_mismatch`, `not_in_hash_list` and
`missing` are never sent). Then counts per split and overall: first the non-zero detections at or
above `--min-confidence` (the key names the threshold), then the detections by orientation, the
non-zero ones at any confidence, and how many fall below the threshold. No image byte and no
Tesseract text beyond those fields goes in the record.

`overall`: `complete` when every image of the snapshot got an answer from Tesseract (a detection
or its own refusal); `partial` when `--limit` left images out (a smoke run, never the count);
else `incomplete`. Exit codes: 0 complete, 2 refused (nothing sent), 3 partial or incomplete,
4 sent but the record could not be written (the run ID is printed first).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Final

_COMMON: Final = Path(__file__).resolve().with_name("probe_record.py")


def _load_common() -> ModuleType:
    module = sys.modules.get("probe_record")
    if module is None:
        spec = importlib.util.spec_from_file_location("probe_record", _COMMON)
        if spec is None or spec.loader is None:  # pragma: no cover - the file is in the repo
            raise ImportError(f"cannot load {_COMMON.name}")
        module = importlib.util.module_from_spec(spec)
        sys.modules["probe_record"] = module
        spec.loader.exec_module(module)
    return module


common = _load_common()
tree_state = common.tree_state

RECORD_FORMAT: Final = "cord-orientation-v1"
RUN_PREFIX: Final = "cord-orientation"
DATA_DIR: Final = common.REPO_ROOT / "evals" / "data" / "cord-v2"
HASHES_FILE: Final = DATA_DIR / "images-sha256.json"
ENV_CORD_DIR: Final = "INTAKE_EVALS_CORD_DIR"
SPLITS: Final = ("dev", "test")
LABELS_FILE: Final = "labels.jsonl"
IMAGE: Final = "intake-parser:dev"
CHILD_USER: Final = "10010:10010"
TESSERACT: Final = ("tesseract", "stdin", "stdout", "--psm", "0")
# A first value, not calibrated: Tesseract's orientation confidence is in its own units. Every
# detection's confidence is in the record, so any other threshold can be counted from it.
DEFAULT_MIN_CONFIDENCE: Final = 2.0
CALL_TIMEOUT_S: Final = 120.0
MAX_IMAGE_BYTES: Final = 20 * 1024 * 1024
MODES: Final = ("run", "exec")
# One-off container bounds (`--mode run`): never pulled, no network, no IPC, nothing writable
# but a small tmpfs, memory without swap, one CPU.
RUN_SANDBOX: Final = (
    "--rm",
    "-i",
    "--pull",
    "never",
    "--network",
    "none",
    "--ipc",
    "none",
    "--read-only",
    "--tmpfs",
    "/tmp:size=64m",  # noqa: S108 (the container's own tmpfs)
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges:true",
    "--memory",
    "1g",
    "--memory-swap",
    "1g",
    "--cpus",
    "1",
    "--pids-limit",
    "64",
    "--user",
    CHILD_USER,
    "--entrypoint",
    "tesseract",
)
# The answers that are Tesseract's own (a detection, or its refusal); anything else is the
# probe's or Docker's failure and makes the run incomplete.
TESSERACT_ANSWERS: Final = frozenset({"too_few_characters"})

_FIELDS: Final = {
    "degrees": re.compile(r"^Orientation in degrees: (\d{1,3})$", re.M),
    "rotate": re.compile(r"^Rotate: (\d{1,3})$", re.M),
    "confidence": re.compile(r"^Orientation confidence: ([0-9]+(?:\.[0-9]+)?)$", re.M),
    "script": re.compile(r"^Script: ([A-Za-z_]{1,40})$", re.M),
    "script_confidence": re.compile(r"^Script confidence: ([0-9]+(?:\.[0-9]+)?)$", re.M),
}
_KILLED: Final = frozenset({137, -9})


def parse_osd(stdout: str) -> dict[str, Any] | None:
    """Tesseract's `--psm 0` answer as numbers and its script's name, or None if any is missing."""
    found: dict[str, Any] = {}
    for name, pattern in _FIELDS.items():
        match = pattern.search(stdout)
        if match is None:
            return None
        value = match[1]
        found[name] = value if name == "script" else (float(value) if "." in value else int(value))
    if found["degrees"] not in (0, 90, 180, 270) or found["rotate"] not in (0, 90, 180, 270):
        return None
    for name in ("confidence", "script_confidence"):
        found[name] = float(found[name])
    return found


def failure_reason(returncode: int, stderr: str) -> str:
    """A fixed reason for a call that gave no detection; Tesseract's text is never kept."""
    if "Too few characters" in stderr:
        return "too_few_characters"
    if returncode in _KILLED:
        return "killed"
    if returncode == common.TIMEOUT_RETURNCODE:
        return "timeout"
    if returncode == 0:
        return "no_answer_fields"
    return f"exit_{returncode}"


# -- the snapshot ------------------------------------------------------------------------------


def pinned() -> tuple[str, str, dict[str, str]]:
    """(dataset, revision, sample id -> sha256) from the committed image hash list."""
    doc = json.loads(HASHES_FILE.read_text(encoding="utf-8"))
    images = doc.get("images") if isinstance(doc, dict) else None
    if not isinstance(images, dict) or not images:
        raise common.Refused(f"{HASHES_FILE.name} lists no images")
    dataset, revision = doc.get("dataset"), doc.get("revision")
    if not isinstance(dataset, str) or not isinstance(revision, str) or not revision.isalnum():
        raise common.Refused(f"{HASHES_FILE.name} names no dataset and revision")
    return dataset, revision, {str(k): str(v) for k, v in images.items()}


def snapshot_dir(revision: str, environ: Mapping[str, str] = os.environ) -> tuple[Path, str]:
    """(the snapshot folder, where it came from: the variable's name or `default`)."""
    configured = environ.get(ENV_CORD_DIR)
    path = Path(configured) if configured else DATA_DIR / "raw" / revision
    if path.name != revision:
        raise common.Refused(f"{ENV_CORD_DIR} must name a folder called {revision}")
    return path, ENV_CORD_DIR if configured else "default"


def samples(root: Path) -> Iterator[tuple[str, str, Path]]:
    """(split, sample id, image path) for every row of each split's labels file, in order."""
    for split in SPLITS:
        labels = root / split / LABELS_FILE
        if not labels.is_file():
            raise common.Refused(f"{split}/{LABELS_FILE} is missing: run scripts/fetch_cord.py")
        base = (root / split).resolve()
        with labels.open(encoding="utf-8") as lines:
            for number, line in enumerate(lines, start=1):
                where = f"{split}/{LABELS_FILE} line {number}"
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    raise common.Refused(f"{where} is not JSON") from None
                sid = row.get("id") if isinstance(row, dict) else None
                name = row.get("image") if isinstance(row, dict) else None
                if not isinstance(sid, str) or not sid or not isinstance(name, str) or not name:
                    raise common.Refused(f"{where} has no id and image")
                image = (base / name).resolve()
                if not image.is_relative_to(base):
                    raise common.Refused(f"{where}: image path outside its split")
                yield split, sid, image


# -- the calls ---------------------------------------------------------------------------------


def program(mode: str, target: str) -> list[str]:
    """The docker argv that starts Tesseract, before Tesseract's own arguments. `target` is the
    parser's container (exec) or the image ID recorded at the start (run)."""
    if mode == "exec":
        return ["exec", "-i", "-u", CHILD_USER, target, TESSERACT[0]]
    return ["run", *RUN_SANDBOX, target]  # the entrypoint is Tesseract


def command(mode: str, target: str) -> list[str]:
    return [*program(mode, target), *TESSERACT[1:]]


def tesseract_version(docker: common.Runner, mode: str, target: str) -> str | None:
    found = docker([*program(mode, target), "--version"], timeout=CALL_TIMEOUT_S)
    lines = (found.stdout + found.stderr).decode("utf-8", "replace").splitlines()
    first = next((line.strip() for line in lines if line.startswith("tesseract ")), None)
    return first[:80] if first else None


def detect(docker: common.Runner, argv: Sequence[str], data: bytes, retries: int) -> dict[str, Any]:
    for attempt in range(retries + 1):
        done = docker(argv, stdin=data, timeout=CALL_TIMEOUT_S)
        osd = parse_osd(done.stdout.decode("utf-8", "replace")) if done.returncode == 0 else None
        if osd is not None:
            return {"status": "detected", **osd, "attempts": attempt + 1}
        reason = failure_reason(done.returncode, done.stderr.decode("utf-8", "replace"))
        if reason != "killed":
            return {"status": "failed", "reason": reason, "attempts": attempt + 1}
    return {"status": "failed", "reason": "killed", "attempts": retries + 1}


# Docker's own exit codes when it could not start the call (125: the daemon or `run` failed;
# 126: the command can't be run; 127: not found).
DOCKER_SETUP_FAILURES: Final = frozenset({"exit_125", "exit_126", "exit_127"})


def threshold_key(min_confidence: float) -> str:
    return f"nonzero_at_confidence_ge_{min_confidence:g}"


def counts(results: Mapping[str, Mapping[str, Any]], min_confidence: float) -> dict[str, Any]:
    """The thresholded count first; `nonzero_any_confidence` counts every detection Tesseract
    put at 90, 180 or 270 degrees, however unsure it was."""
    detected = [r for r in results.values() if r["status"] == "detected"]
    nonzero = [r for r in detected if r["degrees"] != 0]
    failed = Counter(r["reason"] for r in results.values() if r["status"] != "detected")
    return {
        threshold_key(min_confidence): sum(r["confidence"] >= min_confidence for r in nonzero),
        "images": len(results),
        "detected": len(detected),
        "failed": dict(sorted(failed.items())),
        "by_degrees": {str(d): sum(r["degrees"] == d for r in detected) for d in (0, 90, 180, 270)},
        "nonzero_any_confidence": len(nonzero),
        "below_min_confidence": sum(r["confidence"] < min_confidence for r in detected),
    }


LIMITS: Final = (
    "Tesseract's orientation guess, not a person's: a detection can be wrong, most of all at low "
    "confidence; no image was looked at by eye for this record.",
    "Low-confidence 180-degree guesses on receipt photos are mostly noise until a sample of them "
    "is checked by eye: `nonzero_any_confidence` is not a count of rotated photos.",
    "`too_few_characters` means Tesseract would not guess, not that the photo is upright.",
    "The confidence threshold is a first value, not calibrated; every detection's confidence is "
    "recorded so another threshold can be counted from this record.",
    "Tesseract's default page segmentation and resolution estimate, as `tesseract stdin stdout "
    "--psm 0` gives them; the parser's own OCR path is not run.",
)


def build_record(
    *,
    run_id: str,
    started: datetime,
    git: common.GitSnapshot,
    dataset: str,
    revision: str,
    root_from: str,
    mode: str,
    image: Mapping[str, Any],
    version: str | None,
    min_confidence: float,
    by_split: Mapping[str, Mapping[str, Mapping[str, Any]]],
    total_images: int,
    setup_error: str | None,
) -> dict[str, Any]:
    everything = {sid: r for split in by_split.values() for sid, r in split.items()}
    answered = all(
        r["status"] == "detected" or r["reason"] in TESSERACT_ANSWERS for r in everything.values()
    )
    if setup_error is not None or not answered:
        overall = "incomplete"
    elif len(everything) < total_images:
        overall = "partial"  # `--limit`: a smoke run, never the count
    else:
        overall = "complete"
    return {
        "record_format": RECORD_FORMAT,
        "run_id": run_id,
        "date": started.isoformat(),
        "git_sha": git[0],
        "working_tree_dirty": git[1],
        "working_tree": dict(git[2]),
        "purpose": "follow-up 324: Tesseract orientation detection (--psm 0) over every CORD v2 "
        "dev and test image",
        "dataset": {"name": dataset, "revision": revision, "snapshot": root_from},
        "mode": mode,
        "command": [*TESSERACT],
        "user": CHILD_USER,
        "sandbox": list(RUN_SANDBOX) if mode == "run" else "the running parser container",
        "image": dict(image),
        "tesseract": version,
        "min_confidence": min_confidence,
        "counts": counts(everything, min_confidence),
        "counts_by_split": {s: counts(r, min_confidence) for s, r in by_split.items()},
        "samples": {s: dict(r) for s, r in by_split.items()},
        "images_in_snapshot": total_images,
        "setup_error": setup_error,
        "overall": overall,
        "limits": list(LIMITS),
    }


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    p.add_argument("--mode", choices=MODES, default="run", help="run (default) or exec")
    p.add_argument("--min-confidence", type=float, default=DEFAULT_MIN_CONFIDENCE)
    p.add_argument("--limit", type=int, default=None, help="first N images only (a smoke run)")
    p.add_argument("--out-dir", type=Path, default=common.RUNS_DIR)
    return p


def main(
    argv: Sequence[str] | None = None,
    *,
    docker: common.Runner = common.run_docker,
    git: Callable[[], common.GitSnapshot] = common.git_snapshot,
    full_sha: Callable[[], str | None] = common.full_sha,
    environ: Mapping[str, str] = os.environ,
) -> int:
    args = _parser().parse_args(argv)
    try:
        if not math.isfinite(args.min_confidence) or args.min_confidence < 0:
            raise common.Refused("--min-confidence must be a finite number, 0 or more")
        dataset, revision, hashes = pinned()
        root, root_from = snapshot_dir(revision, environ)
        rows = list(samples(root))
        total_images = len(rows)
        if args.limit is not None:
            rows = rows[: max(0, args.limit)]
        found = common.refuse_unknown_commit(git)
        if args.mode == "exec":
            container = common.running_container(docker, "parser")
            if container is None:
                raise common.Refused("the dev stack's parser is not running")
            image = common.container_image(docker, container)
            target = container
        else:
            labels = common.image_labels(docker, IMAGE)
            if labels is None or not labels["image_id"]:
                raise common.Refused(f"image {IMAGE} is not built (the probe never builds)")
            image = {"image": IMAGE, **labels}
            target = labels["image_id"]  # the image recorded, whatever the tag names later
        version = tesseract_version(docker, args.mode, target)
        if version is None:
            raise common.Refused("Tesseract did not answer --version: nothing was sent")
    except common.Refused as exc:
        print(f"cord orientation probe: refused: {exc}", file=sys.stderr)
        return 2

    image_record = common.image_block(image, full_sha(), "parser")
    started = datetime.now(UTC)
    run_id = common.new_run_id(RUN_PREFIX, started)
    print(f"cord orientation probe {run_id}: {len(rows)} images, mode {args.mode}")
    call = command(args.mode, target)
    retries = 1 if args.mode == "exec" else 0
    by_split: dict[str, dict[str, dict[str, Any]]] = {split: {} for split in SPLITS}
    setup_error: str | None = None
    sent = 0
    for n, (split, sid, path) in enumerate(rows, start=1):
        expected = hashes.get(sid)
        try:
            data = path.read_bytes() if path.stat().st_size <= MAX_IMAGE_BYTES else None
        except OSError:
            by_split[split][sid] = {"status": "failed", "reason": "missing"}
            continue
        if expected is None:
            by_split[split][sid] = {"status": "failed", "reason": "not_in_hash_list"}
            continue
        if data is None or hashlib.sha256(data).hexdigest() != expected:
            by_split[split][sid] = {"status": "failed", "reason": "hash_mismatch"}
            continue
        result = detect(docker, call, data, retries)
        sent += 1
        by_split[split][sid] = result
        if sent == 1 and result.get("reason") in DOCKER_SETUP_FAILURES:
            setup_error = f"docker could not start the first call ({result['reason']}); stopped"
            break
        if n % 25 == 0:
            print(f"  {n} of {len(rows)} images", file=sys.stderr)
    record = build_record(
        run_id=run_id,
        started=started,
        git=found,
        dataset=dataset,
        revision=revision,
        root_from=root_from,
        mode=args.mode,
        image=image_record,
        version=version,
        min_confidence=args.min_confidence,
        by_split={s: r for s, r in by_split.items() if r},
        total_images=total_images,
        setup_error=setup_error,
    )
    try:
        out = common.write_record(record, args.out_dir)
    except OSError as exc:
        print(f"cord orientation probe {run_id}: record not written: {exc}", file=sys.stderr)
        return common.EXIT_NOT_RECORDED
    print(f"  counts: {json.dumps(record['counts'])}")
    if image_record["note"]:
        print(f"  note: {image_record['note']}")
    if setup_error:
        print(f"  setup error: {setup_error}")
    print(f"cord orientation probe {run_id}: {record['overall']}; record {out.name}")
    if note := common.clean_note(record):
        print(f"  {note}")
    return 0 if record["overall"] == "complete" else 3


if __name__ == "__main__":
    sys.exit(main())
