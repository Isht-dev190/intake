"""Time the sign-in password check on this machine (ADR 0021, follow-up 111).

Writes one recorded run, `docs/runs/scrypt-timing-<ts>-<hex>.json`: how long
`intake_api.sessions.verify_password` takes with the configured cost (`sessions.SCRYPT`), one
call at a time and as a batch of `sessions.HASH_THREADS` calls on that many threads (what the
sign-in pool runs at once), each repeated at least 5 times, with min, median and max.

    cd apps/api
    uv run --no-sync python ../../scripts/time_scrypt.py

What it is and is not:
- a measurement of this machine (the development laptop unless run elsewhere), not of a
  deployment host: none exists (ADR 0003). Follow-up 111 asks for a run on the deployment host.
- no network, no database, no secret: the password is random, made here and never written.
- the host is described generically (OS, architecture, the processor's family string, logical
  CPU count); no host name, user name or serial is recorded.
- the memory per hash is computed from the parameters (128 * r * N bytes), not measured.

Exit codes: 0 written, 2 refused (fewer than 5 repeats, or the record already exists).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import secrets
import ssl
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from intake_api import sessions
from intake_api.sessions import Scrypt
from intake_evals import tree_state

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
OUT_DIR: Final = REPO_ROOT / "docs" / "runs"
RUN_PREFIX: Final = "scrypt-timing-"
RECORD_FORMAT: Final = "scrypt-timing-v1"
MIN_REPEATS: Final = 5
PASSWORD_CHARS: Final = 24  # a random password of this many characters (token_urlsafe(18))

LIMITS: Final = (
    "Measured on the machine named under `host`, not on a deployment host (none exists).",
    "Wall-clock times with time.perf_counter, other load on the machine included; one warm-up "
    "call before the samples is not counted.",
    "memory_bytes_per_hash is computed from the parameters (128 * r * N), not measured.",
    "The OWASP Password Storage Cheat Sheet figures quoted in ADR 0021 were not checked online "
    "(no network); this record measures time only and says nothing about them.",
)


class RefusedError(Exception):
    pass


def git_snapshot(root: Path = REPO_ROOT) -> tuple[str, bool, dict[str, Any]]:
    """(short SHA, old dirty flag, `tree_state` block): the flag keeps its old meaning (any
    change, untracked files included; dirty when git fails), the block keeps tracked changes and
    untracked paths apart (follow-up 523). 'unknown', dirty and an unverified block if git
    cannot answer."""
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown", True, tree_state.unknown()
    tree = tree_state.working_tree(root)
    return sha or "unknown", tree_state.legacy_dirty(tree), tree


def git_state(root: Path = REPO_ROOT) -> tuple[str, bool]:
    sha, dirty, _ = git_snapshot(root)
    return sha, dirty


def _tree_of(git: Sequence[Any]) -> dict[str, Any]:
    """The block of a `git_snapshot` triple; a pair (no block) claims nothing (follow-up 523)."""
    if len(git) > 2 and isinstance(git[2], Mapping):
        return dict(git[2])
    return tree_state.unknown()


def host_facts() -> dict[str, Any]:
    """Generic facts about the machine: nothing that names it or its owner."""
    return {
        "os": platform.system(),
        "os_release": platform.release(),
        "machine": platform.machine(),
        "processor": platform.processor() or "unknown",
        "logical_cpus": os.cpu_count(),
        "python": platform.python_version(),
        "openssl": ssl.OPENSSL_VERSION,
    }


def new_run_id(started: datetime) -> str:
    stamp = f"{started:%Y%m%d-%H%M%S}-{started.microsecond // 1000:03d}"
    return f"{RUN_PREFIX}{stamp}-{secrets.token_hex(2)}"


def spread(samples_ms: Sequence[float]) -> dict[str, Any]:
    return {
        "samples_ms": [round(s, 3) for s in samples_ms],
        "min_ms": round(min(samples_ms), 3),
        "median_ms": round(statistics.median(samples_ms), 3),
        "max_ms": round(max(samples_ms), 3),
    }


def measure(
    params: Scrypt,
    repeats: int,
    threads: int,
    clock: Callable[[], float] = time.perf_counter,
) -> dict[str, Any]:
    """Time `verify_password` against a hash made with `params`: `repeats` single calls, then
    `repeats` batches of `threads` concurrent calls on `threads` threads."""
    if repeats < MIN_REPEATS:
        raise RefusedError(f"at least {MIN_REPEATS} repeats are needed to report a spread")
    password = secrets.token_urlsafe(18)
    encoded = sessions.hash_password(password, params)

    def one() -> bool:
        return sessions.verify_password(password, encoded)

    if not one():  # the warm-up, and a check that the timed path is the matching one
        raise RuntimeError("verify_password refused its own hash")
    single: list[float] = []
    for _ in range(repeats):
        start = clock()
        ok = one()
        single.append((clock() - start) * 1000)
        if not ok:
            raise RuntimeError("verify_password refused its own hash")
    batches: list[float] = []
    with ThreadPoolExecutor(max_workers=threads) as pool:
        for _ in range(repeats):
            start = clock()
            results = list(pool.map(lambda _i: one(), range(threads)))
            batches.append((clock() - start) * 1000)
            if not all(results):
                raise RuntimeError("verify_password refused its own hash")
    return {
        "verify_single": spread(single),
        "verify_batch": {"threads": threads, "calls_per_batch": threads, **spread(batches)},
    }


def build_record(
    *,
    run_id: str,
    started: datetime,
    git: tuple[str, bool] | tuple[str, bool, Mapping[str, Any]],
    params: Scrypt,
    repeats: int,
    timings: dict[str, Any],
) -> dict[str, Any]:
    return {
        "record_format": RECORD_FORMAT,
        "run_id": run_id,
        "date": started.isoformat(),
        "git_sha": git[0],
        "working_tree_dirty": git[1],
        "working_tree": _tree_of(git),
        "host": host_facts(),
        "function": "intake_api.sessions.verify_password",
        "params": {"n": params.n, "r": params.r, "p": params.p},
        "is_configured_cost": params == sessions.SCRYPT,
        "memory_bytes_per_hash": 128 * params.r * params.n,
        "password_chars": PASSWORD_CHARS,
        "repeats": repeats,
        "warm_up_calls": 1,
        **timings,
        "limits": list(LIMITS),
    }


def write_record(record: dict[str, Any], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{record['run_id']}.json"
    text = json.dumps(record, indent=2, ensure_ascii=True) + "\n"
    try:
        with path.open("x", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
    except FileExistsError:
        raise RefusedError(f"{path.name} already exists; a record is never overwritten") from None
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repeats", type=int, default=7, help=f"at least {MIN_REPEATS}")
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = parser.parse_args(argv)
    started = datetime.now(UTC)
    params = sessions.SCRYPT
    try:
        timings = measure(params, args.repeats, sessions.HASH_THREADS)
        record = build_record(
            run_id=new_run_id(started),
            started=started,
            git=git_snapshot(),
            params=params,
            repeats=args.repeats,
            timings=timings,
        )
        path = write_record(record, args.out_dir)
    except RefusedError as exc:
        print(f"time_scrypt: refused: {exc}", file=sys.stderr)
        return 2
    single, batch = record["verify_single"], record["verify_batch"]
    print(
        f"scrypt timing {record['run_id']}: n={params.n} r={params.r} p={params.p};"
        f" one verify min/median/max {single['min_ms']}/{single['median_ms']}/"
        f"{single['max_ms']} ms; {batch['threads']} at once {batch['min_ms']}/"
        f"{batch['median_ms']}/{batch['max_ms']} ms; record {path.name}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
