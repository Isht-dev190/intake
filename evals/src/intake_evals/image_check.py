"""The image-use check (ADR 0014, "Model provenance"; follow-up 219): before an Ollama screening
run sends images (image-first, hybrid), a recorded run must show that the pinned weights read
the image at all. An `hf.co` import, or a build without its vision encoder, can load and answer
from the prompt alone; such a model would score as a weak image mode instead of failing.

    cd apps/api
    uv run --no-sync python -m intake_evals.image_check

The check: `TRIALS` synthetic PNGs of `IMAGE_PX` x `IMAGE_PX` pixels, each filled with one flat
colour from `COLOURS`, all different, in a random order. Each goes to the model with the same
prompt (which colour fills the image) and a JSON schema whose one field is an enum of the colour
names, at temperature 0, through the provider layer (`OllamaProvider.complete`, the extract
worker's request shape). A model that ignores the image gets the same prompt every time and
gives one answer at temperature 0, so it can be right on at most one of the distinct colours.

- `pass`: every trial answered with its colour; `fail`: any answered with another (or with an
  output that is not one of the names, recorded as `other`, never as the text); `error`: no
  wrong answer, but a call failed (the error class only).
- The model is pinned as in the eval: its full digest is read from `/api/tags` first, and each
  answer's served digest must equal it, or the trial is an error `ModelDigestChanged`.
- The record (`docs/runs/image-check-<ts>-<hex>.json`, `RECORD_FORMAT`) holds the model tag, the
  digest (64 hex, no prefix), the URL class (`loopback` or `tailnet`, never the address),
  `num_ctx`, the colours offered and asked, each trial's answer and latency, the git SHA and
  whether the tree was dirty. The images are synthetic, so nothing in it is document data.
- `ModelExtractor` (`intake_evals.adapters`) refuses to start an Ollama image-first or hybrid
  run until `find_pass` finds a passing record for the requested tag and pinned digest; the run
  notes cite its run ID. Gemini is not gated (a hosted multimodal API; follow-up 219).

Exit codes: 0 pass, 1 fail or error, 2 refused (nothing sent).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import secrets
import struct
import sys
import time
import zlib
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from intake_api.providers import ModelRequest, OllamaProvider
from intake_evals import tree_state
from intake_evals.harness import RUNS_DIR, git_snapshot, unpack_git

RECORD_FORMAT: Final = "image-check-v1"
RUN_PREFIX: Final = "image-check-"
TRIALS: Final = 3
IMAGE_PX: Final = 64
COLOURS: Final[dict[str, tuple[int, int, int]]] = {
    "red": (220, 30, 30),
    "green": (30, 160, 60),
    "blue": (30, 60, 220),
    "yellow": (240, 210, 30),
    "black": (0, 0, 0),
    "white": (255, 255, 255),
}
PROMPT: Final = (
    "The attached image is filled with one flat colour. Which colour is it? Answer with a JSON"
    ' object {"colour": <name>}, where <name> is one of: ' + ", ".join(COLOURS) + "."
)
SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {"colour": {"type": "string", "enum": list(COLOURS)}},
    "required": ["colour"],
    "additionalProperties": False,
}
_DIGEST: Final = re.compile(r"(?:sha256:)?([0-9a-f]{64})")
_RUN_ID: Final = re.compile(r"image-check-\d{8}-\d{6}-\d{3}-[0-9a-f]{4}")


def normalise_digest(value: object) -> str | None:
    """64 lowercase hex without a `sha256:` prefix (the form `/api/tags` gives), or None."""
    if isinstance(value, str) and (m := _DIGEST.fullmatch(value.strip().lower())):
        return m.group(1)
    return None


def solid_png(rgb: tuple[int, int, int], size: int = IMAGE_PX) -> bytes:
    """A `size` x `size` 8-bit RGB PNG of one colour, built with the standard library."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    row = b"\x00" + bytes(rgb) * size  # filter type 0, then the pixels
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(row * size, 9))
        + chunk(b"IEND", b"")
    )


def _answer(data: object) -> str:
    """The colour named by a reply (untrusted): one of `COLOURS`, else `other`."""
    value = data.get("colour") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value in COLOURS else "other"


def _error_class(exc: BaseException) -> str:
    status = getattr(exc, "status", None)
    return f"{type(exc).__name__} HTTP {status}" if isinstance(status, int) else type(exc).__name__


def run_trials(
    provider: OllamaProvider,
    digest: str,
    colours: Sequence[str],
    *,
    clock: Callable[[], float] = time.perf_counter,
) -> list[dict[str, Any]]:
    """One call per colour; each trial's answer (a colour name or `other`), whether it was
    right, the error class of a failed call and the call's latency."""
    trials: list[dict[str, Any]] = []
    for colour in colours:
        request = ModelRequest(PROMPT, SCHEMA, images=(solid_png(COLOURS[colour]),))
        started = clock()
        trial: dict[str, Any] = {"colour": colour, "answer": None, "correct": False, "error": None}
        try:
            completion = asyncio.run(provider.complete(request))
        except Exception as exc:  # classified by the provider; recorded by class only
            trial["error"] = _error_class(exc)
        else:
            served = normalise_digest(completion.model_digest)
            if served is None:  # the chat used up its deadline: read it once more on its own
                served = normalise_digest(asyncio.run(provider.model_digest()))
            if served != digest:
                trial["error"] = "ModelDigestChanged"
            else:
                trial["answer"] = _answer(completion.data)
                trial["correct"] = trial["answer"] == colour
        trial["latency_s"] = round(clock() - started, 3)
        trials.append(trial)
    return trials


def result_of(trials: Sequence[dict[str, Any]]) -> str:
    if any(t["error"] is None and not t["correct"] for t in trials):
        return "fail"
    if any(t["error"] is not None for t in trials):
        return "error"
    return "pass" if trials else "error"


def new_run_id(started: datetime) -> str:
    return (
        f"{RUN_PREFIX}{started:%Y%m%d-%H%M%S}-{started.microsecond // 1000:03d}"
        f"-{secrets.token_hex(2)}"
    )


def build_record(
    *,
    run_id: str,
    started: datetime,
    finished: datetime,
    git: tuple[str, bool] | tuple[str, bool, Mapping[str, Any]],
    provider: OllamaProvider,
    digest: str,
    host_class: str,
    trials: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    cfg = provider.config
    return {
        "record_format": RECORD_FORMAT,
        "run_id": run_id,
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
        "git_sha": git[0],
        "working_tree_dirty": git[1],
        "working_tree": unpack_git(git)[2],  # follow-up 523; a pair claims nothing about the tree
        "provider": cfg.name,
        "model_requested": cfg.model,
        "model_digest": digest,
        "host_class": host_class,
        "num_ctx": cfg.context_tokens,
        "image_px": IMAGE_PX,
        "colours_offered": list(COLOURS),
        "trials": list(trials),
        "result": result_of(trials),
        "notes": (
            "image-use check (ADR 0014): synthetic one-colour PNGs, one call each with the same"
            " prompt at temperature 0; a model that ignores the image gives one answer to the"
            " same prompt, so it can be right on at most one of the distinct colours; replies"
            " are recorded as a colour name or 'other', never as text; no document data"
        ),
    }


def write_record(record: dict[str, Any], out_dir: Path = RUNS_DIR) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{record['run_id']}.json"
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(record, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return path


def find_pass(model: str, digest: str, runs_dir: Path = RUNS_DIR) -> str | None:
    """The newest passing image-check run ID for `model` at `digest` in `runs_dir`, or None.
    A record of another format, provider, tag or digest, or one that does not read, is not a
    pass for this model."""
    want = normalise_digest(digest)
    if want is None or not runs_dir.is_dir():
        return None
    found: list[str] = []
    for path in runs_dir.glob(f"{RUN_PREFIX}*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        run_id = record.get("run_id")
        if (
            record.get("record_format") == RECORD_FORMAT
            and isinstance(run_id, str)
            and _RUN_ID.fullmatch(run_id)
            and path.stem == run_id
            and record.get("provider") == "ollama"
            and record.get("model_requested") == model
            and normalise_digest(record.get("model_digest")) == want
            and record.get("result") == result_of(record.get("trials") or []) == "pass"
            and len(record.get("trials") or []) >= TRIALS
        ):
            found.append(run_id)
    return max(found) if found else None


def main(argv: Sequence[str] | None = None) -> int:
    from intake_api.providers import load_provider_settings, load_providers
    from intake_evals.adapters import OllamaUrlRefused, check_ollama_url, host_class

    parser = argparse.ArgumentParser(prog="python -m intake_evals.image_check")
    parser.add_argument("--out-dir", type=Path, default=RUNS_DIR)
    args = parser.parse_args(argv)
    settings = load_provider_settings("extract")
    try:
        check_ollama_url(settings.ollama_url)
        providers = [p for p in load_providers(settings) if isinstance(p, OllamaProvider)]
    except (OllamaUrlRefused, ValueError) as exc:  # names settings only, never their values
        print(f"image check: refused: {exc}", file=sys.stderr)
        return 2
    if not providers:
        print("image check: refused: no Ollama provider configured", file=sys.stderr)
        return 2
    (provider,) = providers
    digest = normalise_digest(asyncio.run(provider.model_digest()))
    if digest is None:
        print(
            f"image check: refused: no full digest for {provider.config.model} in /api/tags"
            " (not pulled, or Ollama unreachable)",
            file=sys.stderr,
        )
        return 2
    started = datetime.now(UTC)
    colours = secrets.SystemRandom().sample(list(COLOURS), TRIALS)
    trials = run_trials(provider, digest, colours)
    record = build_record(
        run_id=new_run_id(started),
        started=started,
        finished=datetime.now(UTC),
        git=git_snapshot(),
        provider=provider,
        digest=digest,
        host_class=host_class(provider.config.base_url),
        trials=trials,
    )
    path = write_record(record, args.out_dir)
    print(f"image check {record['run_id']}: {record['result']}; record {path.name}")
    # Untracked records under docs/runs/ or docs/incidents/ alone don't count (follow-up 523).
    if not tree_state.is_clean(record["working_tree"]):
        print("  note: the working tree is dirty; re-run on a clean commit before citing it")
    return 0 if record["result"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
