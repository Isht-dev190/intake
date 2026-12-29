"""Parse soak run (ADR 0010 acceptance: 20 or more consecutive documents end to end, measured).

Draws N synthetic receipts (no real data), uploads each through the running API, and waits for
each to reach `parsed`, one at a time. Writes a run record to docs/runs/<run id>.json; the run ID
goes in the PROJECT.md results registry before any number from it is quoted.

    cd apps/api
    uv run --with pillow python ../../scripts/parse_soak.py --count 20

Needs the API (`uv run intake-api`) and Compose `parser` and `parse-driver` running.
"""

import argparse
import io
import json
import random
import statistics
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont

from intake_evals import tree_state

REPO = Path(__file__).resolve().parents[1]


def git_snapshot(repo: Path = REPO) -> tuple[str, bool, dict[str, object]]:
    """(short SHA, `working_tree_dirty` with its old meaning: any change, untracked files
    included, dirty when git fails; the `tree_state` block: tracked changes and untracked paths
    apart, follow-up 523)."""
    sha = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
        cwd=repo,
    ).stdout.strip()
    tree = tree_state.working_tree(repo)
    return sha, tree_state.legacy_dirty(tree), tree


ITEMS = ["FLAT WHITE", "LATTE", "CROISSANT", "MUFFIN", "BAGEL", "TEA", "JUICE", "SCONE"]


def receipt(rng: random.Random, n: int) -> bytes:
    font = ImageFont.load_default(size=36)
    lines = [f"SOAK CAFE #{n:03d}"]
    total = 0.0
    for item in rng.sample(ITEMS, rng.randint(2, 5)):
        price = rng.randint(150, 1200) / 100
        total += price
        lines.append(f"{item:<14}{price:>6.2f}")
    lines.append(f"{'TOTAL':<14}{total:>6.2f}")
    image = Image.new("RGB", (800, 120 + 90 * len(lines)), "white")
    draw = ImageDraw.Draw(image)
    for i, line in enumerate(lines):
        draw.text((50, 50 + i * 90), line, fill="black", font=font)
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def _docker(*args: str) -> str:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        check=True,
        cwd=REPO,
    ).stdout.strip()


def parse_attempts(document_ids: list[str]) -> dict[str, int]:
    """Stage runs per document for `parse`: more than one means a retry happened. Read with a
    local psql in the dev database container (a measurement read, nothing is written)."""
    ids = ",".join(f"'{uuid.UUID(i)}'" for i in document_ids)  # parsed, so only hex and dashes
    sql = (
        "select document_id, count(*) from stage_runs where stage = 'parse'"  # noqa: S608 (UUIDs only)
        f" and document_id in ({ids}) group by 1"
    )
    out = _docker(
        "compose",
        "exec",
        "-T",
        "db",
        "psql",
        "-U",
        "intake",
        "-d",
        "intake",
        "-At",
        "-F",
        " ",
        "-c",
        sql,
    )
    return {doc: int(n) for doc, n in (line.split() for line in out.splitlines() if line)}


def parser_info(document_ids: list[str]) -> list[dict[str, str]]:
    """The parser versions the run's own artefacts name (producer and parser metadata): the
    registry's parser version is copied from here, never typed (review 1.4, H-B)."""
    ids = ",".join(f"'{uuid.UUID(i)}'" for i in document_ids)
    sql = (
        "select distinct producer, metadata->'parser'->>'version', metadata->'parser'->>'ocr'"  # noqa: S608 (UUIDs only)
        f" from artefacts where kind = 'parsed_text' and document_id in ({ids})"
    )
    out = _docker(
        "compose",
        "exec",
        "-T",
        "db",
        "psql",
        "-U",
        "intake",
        "-d",
        "intake",
        "-At",
        "-F",
        "\t",
        "-c",
        sql,
    )
    rows = [line.split("\t") for line in out.splitlines() if line]
    return [{"producer": a, "version": b, "ocr": c} for a, b, c in rows]


def images() -> dict[str, str]:
    """The image each sandbox service ran, so a result names the exact parser build."""
    return {
        service: _docker("inspect", "--format", "{{.Image}}", f"intake-{service}-1")
        for service in ("parser", "parse-driver")
    }


def image_revisions() -> dict[str, str | None]:
    """The commit each image says it was built from (`org.opencontainers.image.revision`,
    follow-up 44): "unknown" when built without INTAKE_GIT_REVISION, None with no label."""
    revisions: dict[str, str | None] = {}
    for service in ("parser", "parse-driver"):
        label = _docker(
            "inspect",
            "--format",
            '{{index .Config.Labels "org.opencontainers.image.revision"}}',
            f"intake-{service}-1",
        )
        revisions[service] = label or None
    return revisions


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--seed", type=int, default=20261224)
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--timeout-s", type=float, default=300)
    args = parser.parse_args()

    rng = random.Random(args.seed)
    sha, dirty, tree = git_snapshot()
    started_at = datetime.now(UTC)
    run_id = f"parse-soak-{started_at:%Y%m%d-%H%M%S}"
    docs = []
    with httpx.Client(base_url=args.api, timeout=30) as http:
        for n in range(1, args.count + 1):
            data = receipt(rng, n)
            t0 = time.monotonic()
            r = http.post("/documents", files={"file": (f"soak-{n:03d}.png", data, "image/png")})
            r.raise_for_status()
            doc = r.json()
            while True:
                doc = http.get(f"/documents/{doc['id']}").json()
                if doc["position"] != "received" or doc["stage_status"] == "dead":
                    break
                if time.monotonic() - t0 > args.timeout_s:
                    break
                time.sleep(0.2)
            elapsed = time.monotonic() - t0
            docs.append(
                {
                    "n": n,
                    "document_id": doc["id"],
                    "bytes": len(data),
                    "position": doc["position"],
                    "stage_status": doc["stage_status"],
                    "seconds_upload_to_parsed": round(elapsed, 3),
                }
            )
            print(f"{n:3d} {doc['position']:>9} {doc['stage_status']:>8} {elapsed:6.2f}s")
    attempts = parse_attempts([d["document_id"] for d in docs])
    for d in docs:
        d["parse_attempts"] = attempts.get(d["document_id"], 0)
    ok = [d["seconds_upload_to_parsed"] for d in docs if d["position"] == "parsed"]
    record = {
        "run_id": run_id,
        "date": started_at.isoformat(),
        "purpose": "measurement: parse soak, one document at a time (ADR 0010 acceptance)",
        "pipeline_sha": sha,
        "working_tree_dirty": dirty,
        "working_tree": tree,
        "documents": "synthetic receipts drawn by scripts/parse_soak.py (no real data)",
        "seed": args.seed,
        "count": args.count,
        "parsed": len(ok),
        "failed_or_timed_out": args.count - len(ok),
        "seconds_upload_to_parsed": {
            "median": round(statistics.median(ok), 3) if ok else None,
            "min": min(ok, default=None),
            "max": max(ok, default=None),
        },
        "parse_attempts_total": sum(attempts.values()),
        "documents_retried": sum(1 for n in attempts.values() if n > 1),
        "images": images(),
        "image_revisions": image_revisions(),
        "parser": parser_info([d["document_id"] for d in docs]),
        "machine": "maintainer's dev machine, Docker Desktop (parser: 2 CPUs, 3 GB limit)",
        "docs": docs,
    }
    out = REPO / "docs" / "runs" / f"{run_id}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({k: v for k, v in record.items() if k != "docs"}, indent=2))
    print(f"record: {out.relative_to(REPO)}")


if __name__ == "__main__":
    main()
