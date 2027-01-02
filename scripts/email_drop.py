"""Email drop folder (S6.3, D22 ".eml drop folder first"; follow-up 99): post each `.eml` file in
a folder to `POST /emails` and sort it by the answer. IMAP polling is not built (ADR 0022).

    cd apps/api
    uv run --no-sync python ../../scripts/email_drop.py --folder <dir>            # one pass
    uv run --no-sync python ../../scripts/email_drop.py --folder <dir> --watch 30  # every 30 s

What is sent. Each regular file directly in the folder whose name ends in `.eml` (not in a
subfolder, never a link), as `message/rfc822`, oldest first by modification time. A file larger
than the API's email cap (`Settings.email_max_bytes`) is not read or sent.

Where each file goes:
- `done/`: the API answered 201 (documents created) or 200 (every attachment was already a
  document). Re-dropping a message is safe: the API dedupes by Message-ID and attachment hash.
- `failed/`: refused for what the message is (413 too large, 415, 422 no accepted attachment or
  unparseable, or over the cap here); sending it again can't succeed.
- left in place: anything else (429 over the write limit, 503, another 5xx, a network error).
  The pass stops there, so the rest wait for the next pass in their order. A 401 or 403 is a
  configuration error: the pass stops and the exit code is 2.

The messages are untrusted data: their bytes go to the API unread here. The output names each
file by the first 12 hex characters of its sha256, never by its file name (a drop is often named
after its sender or subject) and never by its contents.

Credentials. `INTAKE_EMAIL_API_KEY` (an `intake-keys` key, read from the environment only, never
a flag, never printed); without it the API serves its loopback dev tenant. A key is sent only
over https or to a loopback API.

Exit codes: 0 when every file was sorted into `done/` or `failed/`, 1 when some are left for a
later pass, 2 on a configuration error.
"""

import argparse
import asyncio
import hashlib
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal
from urllib.parse import urlsplit

import httpx

from intake_api.settings import Settings, is_loopback

KEY_ENV: Final = "INTAKE_EMAIL_API_KEY"
CONTENT_TYPE: Final = "message/rfc822"
DONE: Final = "done"
FAILED: Final = "failed"
# The API's answers that say the message itself can never be taken (`email_intake` docs).
PERMANENT: Final = frozenset({413, 415, 422})
ACCEPTED: Final = frozenset({200, 201})
CONFIG: Final = frozenset({401, 403})
DEFAULT_MAX_BYTES: Final = int(Settings.model_fields["email_max_bytes"].default)
TIMEOUT_S: Final = 60.0

Outcome = Literal["done", "failed", "retry", "config"]


class DropConfigError(Exception):
    """The drop can't run as configured (a key over plain http, the API refusing the caller)."""


@dataclass(frozen=True)
class Sorted:
    digest: str  # the first 12 hex characters of the file's sha256
    outcome: Outcome
    status: int | None  # the API's answer; None when nothing was sent or the request failed

    def line(self) -> str:
        return f"{self.outcome} {self.digest} {self.status if self.status is not None else '-'}"


def headers_for(api_url: str, api_key: str | None) -> dict[str, str]:
    headers = {"content-type": CONTENT_TYPE, "accept": "application/json"}
    if api_key is not None:
        url = urlsplit(api_url)
        if url.scheme != "https" and not is_loopback(url.hostname or ""):
            raise DropConfigError("refused: an API key is only sent over https or to loopback")
        headers["authorization"] = f"Bearer {api_key}"
    return headers


def pending(folder: Path) -> list[Path]:
    """The drops to send: regular `.eml` files directly in `folder`, never links, oldest first."""
    files = [
        p
        for p in folder.iterdir()
        if p.suffix.lower() == ".eml" and not p.is_symlink() and p.is_file()
    ]
    return sorted(files, key=lambda p: (p.stat().st_mtime_ns, p.name))


def _move(path: Path, to: str, digest: str) -> None:
    target_dir = path.parent / to
    target_dir.mkdir(exist_ok=True)
    target = target_dir / path.name
    if target.exists():
        target = target_dir / f"{path.stem}-{digest}{path.suffix}"
    if target.exists():  # the same bytes under the same name were sorted before
        path.unlink()
        return
    path.replace(target)


def _read(path: Path, max_bytes: int) -> tuple[str, bytes | None]:
    """The file's digest, and its bytes unless it is over `max_bytes` (then hashed in chunks,
    never held in memory)."""
    if path.stat().st_size <= max_bytes:
        raw = path.read_bytes()
        if len(raw) <= max_bytes:  # it may have grown since the size check
            return hashlib.sha256(raw).hexdigest()[:12], raw
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()[:12], None


async def send_one(
    client: httpx.AsyncClient, path: Path, headers: Mapping[str, str], max_bytes: int
) -> Sorted:
    digest, raw = await asyncio.to_thread(_read, path, max_bytes)
    if raw is None:
        _move(path, FAILED, digest)
        return Sorted(digest, "failed", None)
    try:
        response = await client.post("/emails", content=raw, headers=dict(headers))
    except httpx.TransportError:
        return Sorted(digest, "retry", None)
    if response.status_code in ACCEPTED:
        _move(path, DONE, digest)
        return Sorted(digest, "done", response.status_code)
    if response.status_code in PERMANENT:
        _move(path, FAILED, digest)
        return Sorted(digest, "failed", response.status_code)
    if response.status_code in CONFIG:
        return Sorted(digest, "config", response.status_code)
    return Sorted(digest, "retry", response.status_code)


async def drain(
    client: httpx.AsyncClient,
    folder: Path,
    headers: Mapping[str, str],
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> list[Sorted]:
    """One pass over the folder. Stops at the first file left in place, so files are taken in
    their order and a pass over the write limit sends nothing more."""
    results: list[Sorted] = []
    for path in pending(folder):
        result = await send_one(client, path, headers, max_bytes)
        results.append(result)
        if result.outcome in ("retry", "config"):
            break
    return results


def exit_code(results: list[Sorted]) -> int:
    if any(r.outcome == "config" for r in results):
        return 2
    return 1 if any(r.outcome == "retry" for r in results) else 0


async def _run(folder: Path, api_url: str, headers: Mapping[str, str], watch: float | None) -> int:
    async with httpx.AsyncClient(base_url=api_url, timeout=TIMEOUT_S) as client:
        while True:
            results = await drain(client, folder, headers)
            for result in results:
                print(result.line())
            code = exit_code(results)
            if watch is None or code == 2:
                return code
            await asyncio.sleep(watch)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--folder", type=Path, required=True, help="the drop folder")
    parser.add_argument("--api-url", default="http://127.0.0.1:8000")
    parser.add_argument(
        "--watch", type=float, default=None, help="seconds between passes; one pass if left out"
    )
    args = parser.parse_args(argv)
    if not args.folder.is_dir():
        print(f"refused: {args.folder} is not a folder", file=sys.stderr)
        return 2
    if args.watch is not None and args.watch <= 0:
        print("refused: --watch must be more than 0 seconds", file=sys.stderr)
        return 2
    try:
        headers = headers_for(args.api_url, os.environ.get(KEY_ENV))
    except DropConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    return asyncio.run(_run(args.folder, args.api_url, headers, args.watch))


if __name__ == "__main__":
    sys.exit(main())
