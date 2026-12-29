"""Upload CORD v2 receipts of one split to an Intake API, as an ordinary tenant's documents.

    cd apps/api
    $env:INTAKE_UPLOAD_API_KEY = "<an intake-keys key of the target tenant>"
    uv run --no-sync python ../../scripts/upload_dataset.py --split dev \\
        --sample-ids-from ../../docs/runs/<eval run>.json [--limit N] [--api-url URL]

    # Only print the selected files (no key, no network), e.g. to feed `intake-import`:
    uv run --no-sync python ../../scripts/upload_dataset.py --split dev \\
        --sample-ids-from ../../docs/runs/<eval run>.json --list

What it uploads. The files of `<dataset root>/<split>/images/` named as `intake_evals.cord`
names samples (`cord-v2-dev-0002.png`); the root is `--dataset-root`, else
`$INTAKE_EVALS_CORD_DIR`, else the fetched snapshot (`evals/data/cord-v2/raw/<revision>`).
`--sample-ids-from <eval record>` uploads exactly that recorded run's samples (an
`eval-run-v1` record of CORD v2 at the pinned revision and this split; a stopped or adversarial
record is refused), `--limit N` the first N (by id) of the selection. Before anything is sent,
every selected file's bytes must be the committed CORD v2 image of its id
(`evals/data/cord-v2/images-sha256.json`, as the e2e slice and the Gemini adapter check), or the
whole run is refused (exit 2): only public-dataset bytes leave through this script.

Which tenant. The API key is read from `INTAKE_UPLOAD_API_KEY` only (never a flag) and never
printed. It is sent only over https or to a loopback API, and never as a redirect follows
(redirects are not followed). The key's tenant must not be `public-samples` (the API refuses
it anyway, migration 0009) or `local-dev` (it holds whatever was uploaded while developing; a
tenant made with `intake-tenants create` is the place for this). Before any upload it asks the
API `GET /whoami` and refuses unless the API took the key (`credential` `api_key`) and acts for
the key's own tenant.

Re-running uploads nothing new. It lists the tenant's documents first and skips a file whose
bytes a document already holds, and each upload carries an `Idempotency-Key` derived from the
dataset revision, the sample id and the file's sha256, so a retry of a request whose answer was
lost gets the same document back (the key replays for 24 hours, `documents.IDEMPOTENCY_TTL_S`;
the listing covers later re-runs). A 429 or 503 is retried after its `Retry-After` (at most 60
s, 5 attempts); a 401 or 403 stops the run.

These documents are not what the showcase exports: since ADR 0023's update of 2026-12-27 the
export reads `public-samples` only, which `intake-import` fills (`docs/showcase.md`). They are
for working with real receipts in an ordinary tenant (the app's screens, the review queue).

Exit codes: 0 every selected file is uploaded or was there already; 1 some upload failed; 2
refused before any upload (nothing sent).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from intake_api.apikeys import parse_key
from intake_api.settings import is_loopback
from intake_api.tenancy import LOCAL_DEV_TENANT_ID, PUBLIC_SAMPLES_TENANT_ID
from intake_evals.cord import DATA_DIR, DATASET, RAW_DIR, REVISION

ENV_KEY: Final = "INTAKE_UPLOAD_API_KEY"
ENV_CORD_DIR: Final = "INTAKE_EVALS_CORD_DIR"  # as intake_evals.adapters reads it
DEFAULT_API_URL: Final = "http://127.0.0.1:8000"
IMAGE_HASHES_FILE: Final = DATA_DIR / "images-sha256.json"
# The splits the committed hash list covers.
SPLITS: Final = ("dev", "test")
RECORD_FORMAT: Final = "eval-run-v1"
_EVAL_RUN_ID: Final = re.compile(r"eval-[0-9]{8}-[0-9]{6}-[0-9]{3}-[0-9a-f]{4}")
_SAMPLE_FILE: Final = re.compile(r"(cord-v2-(dev|test)-[0-9]{4})\.(png|jpg)")
_CONTENT_TYPES: Final = {"png": "image/png", "jpg": "image/jpeg"}
# The API's page size (documents.py allows 1..200) and how many documents the listing reads
# before it gives up: a first value, not measured.
PAGE: Final = 200
MAX_LISTED: Final = 10_000
MAX_ATTEMPTS: Final = 5
MAX_WAIT_S: Final = 60.0
# Fixed, so a re-run derives the same Idempotency-Key for the same file.
_KEY_NAMESPACE: Final = uuid.uuid5(uuid.NAMESPACE_URL, "intake:scripts/upload_dataset.py")


class UploadRefusedError(Exception):
    """The run would send what it may not, or to where it may not: nothing was sent."""


class UploadStoppedError(Exception):
    """The API refused the key partway through: the uploads so far stand, the rest are not sent."""


@dataclass(frozen=True)
class Selected:
    sample_id: str
    path: Path
    sha256: str


@dataclass(frozen=True)
class Outcome:
    sample: Selected
    verb: str  # "uploaded", "exists" or "failed"
    detail: str  # the document id, or why it failed (a status code or an error class)


# -- what to upload ----------------------------------------------------------------------------


def dataset_root(flag: Path | None, environ: Mapping[str, str]) -> Path:
    if flag is not None:
        return flag
    configured = environ.get(ENV_CORD_DIR)
    return Path(configured) if configured else RAW_DIR / REVISION


def dataset_files(root: Path, split: str) -> dict[str, Path]:
    """Sample id -> file of every sample image of the split under `root`."""
    images = root / split / "images"
    if not images.is_dir():
        raise UploadRefusedError(
            f"refused: no {split} images under the dataset root; fetch CORD v2 first "
            "(scripts/fetch_cord.py) or pass --dataset-root"
        )
    files: dict[str, Path] = {}
    for path in sorted(images.iterdir()):
        match = _SAMPLE_FILE.fullmatch(path.name)
        if not (path.is_file() and match and match.group(2) == split):
            continue
        if match.group(1) in files:
            raise UploadRefusedError(f"refused: two files for {match.group(1)}")
        files[match.group(1)] = path
    if not files:
        raise UploadRefusedError(f"refused: no {split} sample images under the dataset root")
    return files


def sample_ids_from(path: Path, split: str) -> tuple[str, tuple[str, ...]]:
    """The run id and the sample ids (sorted) of a recorded eval run of CORD v2 at the pinned
    revision on this split. Anything else is refused."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UploadRefusedError(
            f"refused: can't read the eval record ({type(exc).__name__})"
        ) from None
    if not isinstance(record, dict) or record.get("record_format") != RECORD_FORMAT:
        raise UploadRefusedError(
            f"refused: not a scored eval record ({RECORD_FORMAT}); a stopped run has no sample"
        )
    run_id = record.get("run_id")
    if not isinstance(run_id, str) or not _EVAL_RUN_ID.fullmatch(run_id):
        raise UploadRefusedError("refused: not an eval run id (an adversarial run is refused)")
    config = record.get("configuration")
    if not isinstance(config, dict):
        raise UploadRefusedError(f"refused: {run_id} has no configuration")
    if config.get("dataset") != "cord-v2" or config.get("dataset_revision") != REVISION:
        raise UploadRefusedError(f"refused: {run_id} is not a run on CORD v2 at {REVISION[:7]}")
    if config.get("split") != split:
        raise UploadRefusedError(f"refused: {run_id} ran on {config.get('split')!r}, not {split}")
    samples = record.get("samples")
    if not isinstance(samples, list) or not samples:
        raise UploadRefusedError(f"refused: {run_id} lists no samples")
    pattern = re.compile(rf"cord-v2-{split}-[0-9]{{4}}")
    ids = [s.get("id") if isinstance(s, dict) else None for s in samples]
    if not all(isinstance(i, str) and pattern.fullmatch(i) for i in ids):
        raise UploadRefusedError(f"refused: {run_id} lists a sample that is not a {split} id")
    if len(set(ids)) != len(ids):
        raise UploadRefusedError(f"refused: {run_id} lists a sample twice")
    return run_id, tuple(sorted(str(i) for i in ids))


def load_image_hashes(path: Path = IMAGE_HASHES_FILE) -> dict[str, str]:
    """Sample id -> sha256 of the committed CORD v2 image (dev and test)."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UploadRefusedError(
            f"refused: can't read {path.name} ({type(exc).__name__})"
        ) from None
    if not isinstance(doc, dict):
        doc = {}
    images = doc.get("images")
    if (
        doc.get("dataset") != DATASET
        or doc.get("revision") != REVISION
        or not isinstance(images, dict)
        or not images
    ):
        raise UploadRefusedError(f"refused: {path.name} is not the image list for {REVISION[:7]}")
    return {str(k): str(v) for k, v in images.items()}


def select(
    files: Mapping[str, Path],
    hashes: Mapping[str, str],
    ids: Sequence[str] | None = None,
    limit: int | None = None,
) -> list[Selected]:
    """The files to upload, in id order, each checked against the committed hash list. One file
    missing or whose bytes differ refuses the whole run, naming sample ids only."""
    wanted = sorted(files) if ids is None else sorted(ids)
    missing = [i for i in wanted if i not in files]
    if missing:
        raise UploadRefusedError(
            f"refused: {len(missing)} sample(s) of the record are not in the dataset root: "
            + ", ".join(missing[:5])
        )
    if limit is not None:
        wanted = wanted[:limit]
    chosen = [
        Selected(i, files[i], hashlib.sha256(files[i].read_bytes()).hexdigest()) for i in wanted
    ]
    bad = [s.sample_id for s in chosen if hashes.get(s.sample_id) != s.sha256]
    if bad:
        raise UploadRefusedError(
            f"refused: {len(bad)} file(s) are not the committed CORD v2 image of their id: "
            + ", ".join(bad[:5])
            + (f" and {len(bad) - 5} more" if len(bad) > 5 else "")
        )
    return chosen


# -- where to upload -----------------------------------------------------------------------------


def check_api_url(url: str) -> str:
    """The API's base URL: https, or plain http to a loopback host only; no credentials, query
    or fragment in it."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 (raises on a bad port)
    except ValueError:
        raise UploadRefusedError("refused: --api-url is not a URL") from None
    if parts.scheme not in ("https", "http") or not host:
        raise UploadRefusedError("refused: --api-url must be an http(s) URL")
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise UploadRefusedError(
            "refused: --api-url may not carry credentials, a query or a fragment"
        )
    if parts.scheme == "http" and not is_loopback(host):
        raise UploadRefusedError(
            "refused: the API key is sent only over https or to a loopback API"
        )
    return url.rstrip("/")


def api_key_from(environ: Mapping[str, str]) -> tuple[str, UUID]:
    """The key from the environment and its tenant. The key itself is never in a message."""
    key = environ.get(ENV_KEY, "").strip()
    if not key:
        raise UploadRefusedError(
            f"refused: set {ENV_KEY} to an intake-keys key of the target tenant "
            "(read from the environment only)"
        )
    parsed = parse_key(key)
    if parsed is None:
        raise UploadRefusedError(f"refused: {ENV_KEY} is not an Intake API key")
    if parsed.tenant_id == PUBLIC_SAMPLES_TENANT_ID:
        raise UploadRefusedError(
            "refused: the key is for public-samples, which only intake-import fills"
        )
    if parsed.tenant_id == LOCAL_DEV_TENANT_ID:
        raise UploadRefusedError(
            "refused: the key is for the local-dev tenant; create a tenant with "
            "`intake-tenants create` and a key for it"
        )
    return key, parsed.tenant_id


def _printable(text: str) -> str:
    return "".join("?" if unicodedata.category(c) in ("Cc", "Cf") else c for c in text)


def check_tenant(client: httpx.Client, headers: Mapping[str, str], key_tenant: UUID) -> str:
    """Refuse unless the API took the key and acts for its tenant. Returns the tenant's name."""
    response = client.get("/whoami", headers=headers)
    if response.status_code != 200:
        raise UploadRefusedError(f"refused: GET /whoami answered {response.status_code}")
    try:
        body = response.json()
        served = UUID(str(body["tenant_id"]))
    except (KeyError, TypeError, ValueError):
        raise UploadRefusedError("refused: GET /whoami named no tenant") from None
    if body.get("credential") != "api_key":
        raise UploadRefusedError("refused: the API did not act on the key")
    if served in (PUBLIC_SAMPLES_TENANT_ID, LOCAL_DEV_TENANT_ID):
        raise UploadRefusedError("refused: the API answers for a fixed tenant")
    if served != key_tenant:
        raise UploadRefusedError("refused: the API answers for another tenant than the key's")
    name = body.get("tenant_name")
    return _printable(name) if isinstance(name, str) else ""


def existing_sha256(client: httpx.Client, headers: Mapping[str, str]) -> set[str]:
    """The sha256 of every document the tenant holds (`GET /documents`, every page)."""
    found: set[str] = set()
    params: dict[str, Any] = {"limit": PAGE}
    listed = 0
    while True:
        response = client.get("/documents", params=params, headers=headers)
        if response.status_code != 200:
            raise UploadRefusedError(f"refused: GET /documents answered {response.status_code}")
        try:
            body = response.json()
            items = body["items"]
            found.update(str(d["sha256"]) for d in items)
            after = body["next_before"]
        except (KeyError, TypeError, ValueError):
            raise UploadRefusedError("refused: GET /documents answered no document list") from None
        listed += len(items)
        if listed > MAX_LISTED:
            raise UploadRefusedError(
                f"refused: the tenant has more than {MAX_LISTED} documents; "
                "can't tell what is there"
            )
        if after is None:
            return found
        params["before"] = after


def idempotency_key(sample: Selected) -> str:
    return str(
        uuid.uuid5(_KEY_NAMESPACE, f"{DATASET}@{REVISION}/{sample.sample_id}/{sample.sha256}")
    )


def _wait_s(response: httpx.Response, attempt: int) -> float:
    try:
        wait = float(response.headers.get("retry-after", ""))
    except ValueError:
        wait = float(2**attempt)
    return min(max(wait, 1.0), MAX_WAIT_S)


def upload_one(
    client: httpx.Client,
    headers: Mapping[str, str],
    sample: Selected,
    sleep: Callable[[float], None],
) -> Outcome:
    data = sample.path.read_bytes()
    content_type = _CONTENT_TYPES[sample.path.suffix.lstrip(".")]
    request_headers = {**headers, "Idempotency-Key": idempotency_key(sample)}
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = client.post(
                "/documents",
                files={"file": (sample.path.name, data, content_type)},
                headers=request_headers,
            )
        except httpx.TransportError as exc:
            if attempt == MAX_ATTEMPTS:
                return Outcome(sample, "failed", type(exc).__name__)
            sleep(float(2**attempt))
            continue
        except httpx.HTTPError as exc:
            # Any other HTTP error (a body that won't decode, say) fails this file only: earlier
            # files were sent, so it must not read as "refused before any upload" (exit 2). The
            # class only: never the request, whose headers hold the key.
            return Outcome(sample, "failed", type(exc).__name__)
        if response.status_code in (401, 403):
            raise UploadStoppedError(
                f"stopped: the API answered {response.status_code} for {sample.path.name}; "
                "the files before it stand, the rest were not sent"
            )
        if response.status_code in (200, 201):
            try:
                document = response.json()
            except ValueError:
                return Outcome(sample, "failed", "the API's answer is not JSON")
            if not isinstance(document, dict) or document.get("sha256") != sample.sha256:
                return Outcome(sample, "failed", "the API reports other bytes")
            verb = "exists" if response.status_code == 200 else "uploaded"
            return Outcome(sample, verb, str(document.get("id")))
        if response.status_code in (429, 503) and attempt < MAX_ATTEMPTS:
            sleep(_wait_s(response, attempt))
            continue
        # The status only: the body may echo request data.
        return Outcome(sample, "failed", f"HTTP {response.status_code}")
    return Outcome(sample, "failed", "no attempt left")  # pragma: no cover (the loop returns)


def upload_all(
    client: httpx.Client,
    key: str,
    key_tenant: UUID,
    chosen: Sequence[Selected],
    *,
    sleep: Callable[[float], None] = time.sleep,
    out: Callable[[str], None] = print,
) -> list[Outcome]:
    headers = {"authorization": f"Bearer {key}", "accept": "application/json"}
    name = check_tenant(client, headers, key_tenant)
    out(f"tenant {key_tenant} ({name}): {len(chosen)} file(s) selected")
    present = existing_sha256(client, headers)
    outcomes = []
    for sample in chosen:
        if sample.sha256 in present:
            outcome = Outcome(sample, "exists", "a document holds these bytes")
        else:
            outcome = upload_one(client, headers, sample, sleep)
            if outcome.verb != "failed":
                present.add(sample.sha256)
        out(f"{outcome.verb:<9} {sample.path.name}  {outcome.detail}")
        outcomes.append(outcome)
    return outcomes


# -- CLI -----------------------------------------------------------------------------------------


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
    image_hashes: Path = IMAGE_HASHES_FILE,
) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--split", choices=SPLITS, required=True)
    parser.add_argument(
        "--dataset-root", type=Path, help=f"default: ${ENV_CORD_DIR}, else the fetched snapshot"
    )
    parser.add_argument(
        "--sample-ids-from",
        type=Path,
        metavar="EVAL_RECORD",
        help="upload exactly the samples of this recorded eval run (docs/runs/eval-*.json)",
    )
    parser.add_argument("--limit", type=_positive, help="only the first N of the selection, by id")
    parser.add_argument("--api-url", default=DEFAULT_API_URL)
    parser.add_argument("--timeout-s", type=float, default=60.0)
    parser.add_argument(
        "--list", action="store_true", help="print the selected files' paths and upload nothing"
    )
    args = parser.parse_args(argv)
    env = os.environ if environ is None else environ
    try:
        files = dataset_files(dataset_root(args.dataset_root, env), args.split)
        ids = None
        if args.sample_ids_from is not None:
            run_id, ids = sample_ids_from(args.sample_ids_from, args.split)
            print(f"the {len(ids)} sample(s) of {run_id}", file=sys.stderr)
        chosen = select(files, load_image_hashes(image_hashes), ids, args.limit)
        if args.list:
            for sample in chosen:
                print(sample.path.resolve())
            return 0
        base_url = check_api_url(args.api_url)
        key, key_tenant = api_key_from(env)
        with httpx.Client(
            base_url=base_url,
            transport=transport,
            timeout=args.timeout_s,
            follow_redirects=False,
        ) as client:
            outcomes = upload_all(client, key, key_tenant, chosen, sleep=sleep)
    except UploadRefusedError as exc:
        print(exc, file=sys.stderr)
        return 2
    except UploadStoppedError as exc:
        print(exc, file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        # The class only: never the request, whose headers hold the key.
        print(f"refused: the API could not be reached ({type(exc).__name__})", file=sys.stderr)
        return 2
    counts = {v: sum(1 for o in outcomes if o.verb == v) for v in ("uploaded", "exists", "failed")}
    print(
        f"uploaded {counts['uploaded']}, already there {counts['exists']}, "
        f"failed {counts['failed']}"
    )
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
