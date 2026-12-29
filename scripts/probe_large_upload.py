"""Large-upload probe (follow-up 367): a file of about 15 MiB goes through the web server's upload
route whole. Follow-up 289's probe got a 415 from the API, whose type sniff reads only the start
of the body, so it showed the request reached the API, not that all of it did.

    # apps/web, after `pnpm build`:  INTAKE_API_URL=http://127.0.0.1:8000 pnpm start
    python scripts/probe_large_upload.py --web-url http://127.0.0.1:3000 --api-url http://127.0.0.1:8000

It makes a valid PNG in memory (`DEFAULT_MIB` MiB by default): RGB pixels from a seeded random
generator, so the file is incompressible, written with zlib and the PNG chunk layout, no image
library. It is never written to disk. It is posted to the web server's `POST /documents/upload`
the way the inbox's upload does it (`apps/web/src/lib/upload.ts`): one multipart field `file`,
a fresh `Idempotency-Key` (a UUID), `Origin` equal to the web server's own and
`Sec-Fetch-Site: same-origin` (the route's CSRF check). No session cookie: the route falls back
to the API's dev tenant only on a loopback bind with sign-in not required, and the probe refuses
any URL that is not loopback. Then it reads the document back from the API
(`GET /documents/{id}`, no credential: the same dev tenant) and compares the stored `size_bytes`
and `sha256` with the file's.

Recorded (`docs/runs/large-upload-<ts>-<hex>.json`): the two URLs, the file's size and sha256,
each answer's status and time, the web route's JSON (its `ok`, `documentId`, `replayed`, and its
message when it refused), the stored size and hash, the checks and `overall`. Redirects are
never followed: a 3xx is recorded as its status.

What it leaves behind: the document stays in the dev tenant (the probe deletes nothing) and goes
through the pipeline like any upload: parse, then extract if parse succeeds (and an extract
worker runs). Parsing a picture of noise is expected to fail: on 2026-12-29 the parse driver
spent about ten minutes of parser time on one before the document went `dead` at parse. Its
document ID, printed first and recorded, is the cleanup handle. Run this probe last, after any
probe that times the parser or execs into it (`probe_parse_pages.py`,
`probe_cord_orientation.py --mode exec`).

Exit codes: 0 pass, 1 fail, 2 refused (nothing sent), 3 incomplete (a server did not answer),
4 sent but the record could not be written (the run ID and document ID are printed first).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import random
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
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

RECORD_FORMAT: Final = "large-upload-v1"
RUN_PREFIX: Final = "large-upload"
DEFAULT_MIB: Final = 15.0
MAX_MIB: Final = 19.0  # under the API's default 20 MiB cap: a refusal there is another probe
SEED: Final = 367
WIDTH: Final = 2048
FILENAME: Final = "probe-large-upload.png"
UPLOAD_PATH: Final = "/documents/upload"
TIMEOUT_S: Final = 180.0
MAX_BODY_BYTES: Final = 64 * 1024
MAX_MESSAGE_CHARS: Final = 300
PASS, FAIL = "pass", "fail"

# -- the PNG -------------------------------------------------------------------------------------


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def make_png(target_bytes: int, seed: int = SEED, width: int = WIDTH) -> bytes:
    """A valid 8-bit RGB PNG of about `target_bytes`: random pixels (filter 0 on every row), so
    zlib can't shrink them and the file is the raw size plus a little framing."""
    row = 1 + 3 * width
    height = max(1, target_bytes // row)
    rng = random.Random(seed)
    raw = bytearray()
    for _ in range(height):
        raw += b"\x00" + rng.randbytes(3 * width)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(bytes(raw), 1))
        + _chunk(b"IEND", b"")
    )


def multipart(data: bytes, filename: str, content_type: str) -> tuple[bytes, str]:
    """(body, Content-Type) of a form with one file field `file`, as a browser's FormData."""
    boundary = f"----intake-probe-{uuid.uuid4().hex}"
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    return head + data + tail, f"multipart/form-data; boundary={boundary}"


# -- HTTP ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Answer:
    status: int | None  # None: no answer (connection refused, timed out)
    body: bytes
    seconds: float
    error: str | None = None


Http = Callable[[str, str, Mapping[str, str], bytes | None], Answer]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx is the answer, never followed: urllib then raises it as an HTTPError."""

    def redirect_request(self, *_: Any, **__: Any) -> None:
        return None


# No proxy, whatever the environment says (the URLs are loopback), and no redirects.
_OPENER: Final = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def http(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> Answer:
    # `url` is http(s) to loopback only (`main` refuses anything else via `loopback_url`).
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)  # noqa: S310
    start = time.monotonic()
    try:
        with _OPENER.open(request, timeout=TIMEOUT_S) as response:
            data = response.read(MAX_BODY_BYTES + 1)
            return Answer(response.status, data, round(time.monotonic() - start, 3))
    except urllib.error.HTTPError as exc:
        data = exc.read(MAX_BODY_BYTES + 1)
        return Answer(exc.code, data, round(time.monotonic() - start, 3))
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return Answer(None, b"", round(time.monotonic() - start, 3), type(reason).__name__)


def _json(body: bytes) -> dict[str, Any] | None:
    if len(body) > MAX_BODY_BYTES:
        return None
    try:
        value = json.loads(body)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def upload(web_url: str, png: bytes, key: str, send: Http) -> tuple[Answer, dict[str, Any] | None]:
    body, content_type = multipart(png, FILENAME, "image/png")
    origin = urllib.parse.urlsplit(web_url)
    headers = {
        "Content-Type": content_type,
        "Origin": f"{origin.scheme}://{origin.netloc}",
        "Sec-Fetch-Site": "same-origin",
        "Idempotency-Key": key,
        "Accept": "application/json",
    }
    answer = send("POST", web_url + UPLOAD_PATH, headers, body)
    return answer, _json(answer.body)


def document_id(reply: Mapping[str, Any] | None) -> str | None:
    """The web route's `documentId` as a canonical UUID, or None: nothing else goes in a URL."""
    value = reply.get("documentId") if reply else None
    if not isinstance(value, str):
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


# What the record keeps of the API's document: these fields, these types.
STORED_FIELDS: Final[Mapping[str, type]] = {
    "size_bytes": int,
    "sha256": str,
    "content_type": str,
    "position": str,
    "stage_status": str,
}


def web_block(answer: Answer, reply: Mapping[str, Any] | None) -> dict[str, Any]:
    """What the record keeps of the web route's answer: its own fields, the message bounded."""
    kept: dict[str, Any] = {"status": answer.status, "seconds": answer.seconds}
    if answer.error:
        kept["error"] = answer.error
    if reply is not None:
        for name in ("ok", "replayed", "retryable"):
            if isinstance(reply.get(name), bool):
                kept[name] = reply[name]
        if "documentId" in reply:
            kept["documentId"] = document_id(reply) or "not a UUID"
        for name in ("statusLabel", "message"):
            if isinstance(reply.get(name), str):
                kept[name] = reply[name][:MAX_MESSAGE_CHARS]
    elif answer.status is not None:
        kept["body"] = "not JSON"
    return kept


def evaluate(
    png: bytes, web: Mapping[str, Any], api: Mapping[str, Any] | None
) -> list[dict[str, Any]]:
    digest = hashlib.sha256(png).hexdigest()
    stored = api or {}
    return [
        {
            "name": "the web route answered 201 Created",
            "result": PASS if web.get("status") == 201 and web.get("ok") is True else FAIL,
            "detail": {"status": web.get("status"), "replayed": web.get("replayed")},
        },
        {
            "name": "the API read the document back",
            "result": PASS if stored.get("status") == 200 else FAIL,
            "detail": stored.get("status"),
        },
        {
            "name": "the stored size_bytes equals the file's size",
            "result": PASS if stored.get("size_bytes") == len(png) else FAIL,
            "detail": {"file": len(png), "stored": stored.get("size_bytes")},
        },
        {
            "name": "the stored sha256 equals the file's",
            "result": PASS if stored.get("sha256") == digest else FAIL,
            "detail": "equal" if stored.get("sha256") == digest else "differs or missing",
        },
    ]


LIMITS: Final = (
    "One upload of one synthetic PNG to the dev tenant, through a loopback web server and API as "
    "found; the probe cannot tell `next start` from `next dev`: whoever runs it starts the server.",
    "No session: the signed-in path (a session cookie forwarded) is not exercised.",
    "Sizes near the cap (20 MiB) and over it are not tried here.",
    "The document stays in the dev tenant and goes through the pipeline like any upload (parse, "
    "then extract if parse succeeds); a noise PNG most likely ends dead at parse after the "
    "parser's time limit and retries. Its documentId here is the cleanup handle.",
)


def build_record(
    *,
    run_id: str,
    started: datetime,
    git: common.GitSnapshot,
    web_url: str,
    api_url: str,
    png: bytes,
    key: str,
    web: Mapping[str, Any],
    api: Mapping[str, Any] | None,
    setup_error: str | None,
) -> dict[str, Any]:
    checks = evaluate(png, web, api)
    if setup_error is not None:
        overall = "incomplete"
    else:
        overall = PASS if all(c["result"] == PASS for c in checks) else FAIL
    return {
        "record_format": RECORD_FORMAT,
        "run_id": run_id,
        "date": started.isoformat(),
        "git_sha": git[0],
        "working_tree_dirty": git[1],
        "working_tree": dict(git[2]),
        "purpose": "follow-up 367: a ~15 MiB PNG through the web server's upload route whole, "
        "its stored size read back from the API",
        "web_url": web_url,
        "api_url": api_url,
        "file": {
            "kind": "synthetic RGB noise PNG, made in memory",
            "filename": FILENAME,
            "bytes": len(png),
            "sha256": hashlib.sha256(png).hexdigest(),
            "seed": SEED,
        },
        "idempotency_key": key,
        "web": dict(web),
        "api": dict(api) if api is not None else None,
        "checks": checks,
        "setup_error": setup_error,
        "overall": overall,
        "limits": list(LIMITS),
    }


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    p.add_argument("--web-url", default="http://127.0.0.1:3000", help="loopback only")
    p.add_argument("--api-url", default="http://127.0.0.1:8000", help="loopback only")
    p.add_argument("--mib", type=float, default=DEFAULT_MIB, help=f"file size, 1 to {MAX_MIB}")
    p.add_argument("--out-dir", type=Path, default=common.RUNS_DIR)
    return p


def main(
    argv: Sequence[str] | None = None,
    *,
    send: Http = http,
    git: Callable[[], common.GitSnapshot] = common.git_snapshot,
) -> int:
    args = _parser().parse_args(argv)
    try:
        web_url = common.loopback_url(args.web_url)
        api_url = common.loopback_url(args.api_url)
        if not 1 <= args.mib <= MAX_MIB:
            raise common.Refused(f"--mib must be 1 to {MAX_MIB}")
        found = common.refuse_unknown_commit(git)
    except common.Refused as exc:
        print(f"large upload probe: refused: {exc}", file=sys.stderr)
        return 2

    png = make_png(int(args.mib * 1024 * 1024))
    started = datetime.now(UTC)
    run_id = common.new_run_id(RUN_PREFIX, started)
    key = str(uuid.uuid4())
    print(f"large upload probe {run_id}: {len(png)} bytes to {web_url}{UPLOAD_PATH}")
    answer, reply = upload(web_url, png, key, send)
    web = web_block(answer, reply)
    api: dict[str, Any] | None = None
    setup_error: str | None = None
    created = document_id(reply)
    if created is not None:
        # Printed before anything else can fail: the document is in the dev tenant now.
        print(f"  document {created} left in the dev tenant (the cleanup handle)")
    if answer.status is None:
        setup_error = f"the web server did not answer ({answer.error})"
    elif created is not None:
        read = send("GET", f"{api_url}/documents/{created}", {"Accept": "application/json"}, None)
        stored = _json(read.body) or {}
        api = {"status": read.status, "seconds": read.seconds}
        for name, kind in STORED_FIELDS.items():
            value = stored.get(name)
            if isinstance(value, kind) and not isinstance(value, bool):
                api[name] = value[:MAX_MESSAGE_CHARS] if isinstance(value, str) else value
        if read.status is None:
            setup_error = f"the API did not answer ({read.error})"
    record = build_record(
        run_id=run_id,
        started=started,
        git=found,
        web_url=web_url,
        api_url=api_url,
        png=png,
        key=key,
        web=web,
        api=api,
        setup_error=setup_error,
    )
    try:
        out = common.write_record(record, args.out_dir)
    except OSError as exc:
        print(f"large upload probe {run_id}: record not written: {exc}", file=sys.stderr)
        return common.EXIT_NOT_RECORDED
    for check in record["checks"]:
        print(f"  {check['result']:<5} {check['name']}: {json.dumps(check['detail'])}")
    if setup_error:
        print(f"  setup error: {setup_error}")
    print(f"large upload probe {run_id}: {record['overall']}; record {out.name}")
    if note := common.clean_note(record):
        print(f"  {note}")
    return {PASS: 0, FAIL: 1}.get(record["overall"], 3)


if __name__ == "__main__":
    sys.exit(main())
