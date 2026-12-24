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
from datetime import UTC, datetime
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont

REPO = Path(__file__).resolve().parents[1]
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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--seed", type=int, default=20261224)
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--timeout-s", type=float, default=300)
    args = parser.parse_args()

    rng = random.Random(args.seed)
    sha = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True, cwd=REPO
    ).stdout.strip()
    dirty = bool(
        subprocess.run(
            ["git", "status", "--porcelain"], capture_output=True, text=True, check=True, cwd=REPO
        ).stdout.strip()
    )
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
    ok = [d["seconds_upload_to_parsed"] for d in docs if d["position"] == "parsed"]
    record = {
        "run_id": run_id,
        "date": started_at.isoformat(),
        "purpose": "measurement: parse soak, one document at a time (ADR 0010 acceptance)",
        "pipeline_sha": sha,
        "working_tree_dirty": dirty,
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
