"""Parse-pages probe (follow-up 362): how long the running parser takes over a long PDF, and how
much memory it uses, now that every PDF gets two extra docling-parse decode-and-render passes
(`child.pdf_glyphs`) inside the parse's time limit and the container's memory limit.

    python scripts/probe_parse_pages.py              # repo root; the dev stack's parser running
    python scripts/probe_parse_pages.py --pages 26 --expect too_many_pages

It makes a synthetic PDF in memory (default 25 pages, `MAX_PAGES` in the parser and the driver):
one plain-text receipt per page, Helvetica, hand-built PDF bytes as the parser's own tests make
them, with made-up shop names and prices from a fixed seed. No real document is ever sent, and
the PDF is never written to disk. It sends the PDF exactly as the parse driver does: from inside
the running `parse-driver` container (the parser's only peer, on the internal `parse` network),
through the driver's own `intake_api.parse.ParserClient` (the ready-wait, the busy retry, the
reply's framing and size bounds, its validation and its error classes), with the worker's
default timeouts. The reply is summarised inside the container; only counts come back.

Recorded (`docs/runs/parse-pages-<ts>-<hex>.json`): the PDF's page count, size and sha256; the
outcome (parsed, or the driver's error class with its HTTP status and content-free detail); the
wall time from the host and the parse time inside the driver (the ready-wait apart); what came
back (pages, lines, text characters, page images and their notes); the parser and driver images
(ID and revision label beside this commit, as the fault drill records them); the parser
container's memory and CPU limits and its time and size settings (an unset one with this
commit's supervisor.py default); and its memory: `memory.peak` of its cgroup read before and
after (a high-water mark since the container started: `peak_raised_during_probe` when it rose)
and the largest of `docker stats` samples taken while the parse ran.

The parse stage's own worker is not paused: a document it is parsing makes the probe wait (the
ready-wait), and an overlapping parse shares the memory readings. Run it on a quiet stack.

Checks: the parse succeeded and every page came back. With `--expect too_many_pages` (a PDF past
`MAX_PAGES`, follow-up 362) instead: the driver's error class is `ParseTooManyPages`, and the
refusal came back inside a quarter of the parser's time limit (`INTAKE_PARSER_TIMEOUT_S`, as
recorded), not at it. Exit codes: 0 pass, 1 fail, 2 refused
(nothing sent), 3 incomplete (the call in the driver failed, timed out or printed no summary; a
record is written), 4 sent but the record could not be written (the run ID is printed first).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import random
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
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

# v2: `input.expect` and the refusal checks (follow-up 362); v1 records have neither.
RECORD_FORMAT: Final = "parse-pages-v2"
RUN_PREFIX: Final = "parse-pages"
# `MAX_PAGES` in the parser child and the driver since follow-up 362 (a test reads both files).
PARSER_MAX_PAGES: Final = 25
DEFAULT_PAGES: Final = PARSER_MAX_PAGES
MAX_PROBE_PAGES: Final = 200  # past the parser's 25, to see how it refuses; never more
EXPECT_PARSED, EXPECT_TOO_MANY = "parsed", "too_many_pages"
REFUSAL_CLASS: Final = "ParseTooManyPages"
# A refusal is fast when it comes back inside this share of the parser's time limit.
FAST_SHARE: Final = 0.25
SEED: Final = 362
PAGE_W, PAGE_H = 300, 500
PASS, FAIL = "pass", "fail"
# The driver's own bounds, worst case: DRIVER_CODE's own ready-wait (`ready_timeout_s`, 120 s),
# then `ParserClient.parse`'s ready deadline (another 120 s, shared by its busy retries) and up to
# five posts of `timeout_s` (150 s) each, plus a minute to start Python and import the driver.
# Above that the host stops waiting and records a timeout; the process in the container then
# runs on to its own bounds.
_READY_S, _PARSE_S, _POSTS = 120.0, 150.0, 5
EXEC_TIMEOUT_S: Final = 2 * _READY_S + _POSTS * _PARSE_S + 60.0
STATS_INTERVAL_S: Final = 1.0
# Parser settings worth recording beside the timing (compose.yaml or the supervisor's defaults).
PARSER_ENV: Final = ("INTAKE_PARSER_TIMEOUT_S", "INTAKE_PARSER_MAX_BYTES", "OMP_NUM_THREADS")

# -- the synthetic PDF ---------------------------------------------------------------------------

SHOPS: Final = ("WARUNG PROBE", "KEDAI CONTOH", "TOKO UJI", "CAFE SINTETIS")
ITEMS: Final = (
    "NASI GORENG",
    "ES TEH MANIS",
    "AYAM BAKAR",
    "MIE AYAM",
    "KOPI SUSU",
    "ROTI BAKAR",
    "SATE AYAM",
    "TEH BOTOL",
    "KERUPUK",
    "PISANG GORENG",
)


def _amount(value: int) -> str:
    return f"{value:,}"


def _text(x: float, y: float, s: str) -> str:
    # Only letters, digits, spaces and `.,:%-` reach here: nothing to escape in a PDF string.
    return f"BT /F1 9 Tf 1 0 0 1 {x} {y} Tm ({s}) Tj ET"


def receipt_page(n: int, total_pages: int, rng: random.Random) -> str:
    """Page `n`'s content stream: a made-up receipt, every number from `rng`."""
    shop = SHOPS[n % len(SHOPS)]
    y = PAGE_H - 30
    body = [
        _text(20, y, f"{shop} {n:02d}"),
        _text(20, y - 14, f"Jl. Contoh No. {n}"),
        _text(20, y - 28, f"2026-12-{1 + n % 28:02d} 12:{n % 60:02d}"),
        _text(150, y - 28, f"RECEIPT {n:04d} OF {total_pages}"),
    ]
    y -= 56
    subtotal = 0
    for name in rng.sample(ITEMS, 8):
        qty = rng.randint(1, 4)
        unit = rng.randint(3, 40) * 500
        subtotal += qty * unit
        body += [_text(20, y, name), _text(170, y, str(qty)), _text(220, y, _amount(qty * unit))]
        y -= 16
    tax = subtotal // 10
    y -= 8
    for label, value in (("SUBTOTAL", subtotal), ("TAX 10%", tax), ("TOTAL", subtotal + tax)):
        body += [_text(20, y, label), _text(220, y, _amount(value))]
        y -= 16
    body.append(_text(20, y - 10, "THANK YOU"))
    return "\n".join(body)


def make_pdf(pages: int, seed: int = SEED) -> bytes:
    """A PDF of `pages` pages, one receipt each, standard Helvetica (no embedded font), written
    object by object with a correct xref table, as apps/parser/tests do."""
    if not 1 <= pages <= MAX_PROBE_PAGES:
        raise ValueError(f"pages must be 1 to {MAX_PROBE_PAGES}")
    rng = random.Random(seed)
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",  # the page tree, filled in once the kids are known
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    kids = []
    for n in range(1, pages + 1):
        stream = receipt_page(n, pages, rng).encode("latin-1")
        kids.append(f"{len(objects) + 1} 0 R")
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_W} {PAGE_H}]"
                f" /Resources << /Font << /F1 3 0 R >> >> /Contents {len(objects) + 2} 0 R >>"
            ).encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode()
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(out)


# -- the call, inside parse-driver ---------------------------------------------------------------

# Runs in the parse-driver container (`python -I -c`), the PDF on stdin. The driver's client with
# the worker's defaults (settings.parser_timeout_s 150, ready_timeout_s 120); one JSON line out,
# counts only: the reply's text never leaves the container.
DRIVER_CODE: Final = r"""
import asyncio, collections, json, os, sys, time
import httpx
from intake_api.parse import ParseFailure, ParserClient
data = sys.stdin.buffer.read()
client = ParserClient(os.environ["INTAKE_PARSER_URL"])
async def main():
    out = {"bytes_sent": len(data), "timeout_s": client.timeout_s,
           "ready_timeout_s": client.ready_timeout_s}
    start = time.monotonic()
    try:
        async with httpx.AsyncClient(follow_redirects=False) as http:
            await client.wait_ready(http)
    except Exception as exc:
        out.update(ok=False, stage="ready", error_class=type(exc).__name__)
        out["ready_wait_s"] = round(time.monotonic() - start, 3)
        return out
    out["ready_wait_s"] = round(time.monotonic() - start, 3)
    start = time.monotonic()
    try:
        reply = await client.parse(data, "application/pdf")
    except Exception as exc:
        out.update(ok=False, stage="parse", error_class=type(exc).__name__)
        if isinstance(exc, ParseFailure):
            out.update(status=exc.status, detail=exc.detail)
    else:
        notes = collections.Counter(
            f"{p.image_note.action}:{p.image_note.reason}" for p in reply.pages if p.image_note
        )
        out.update(
            ok=True,
            pages=len(reply.pages),
            lines=sum(len(p.lines) for p in reply.pages),
            text_chars=len(reply.text),
            page_images=sum(p.image_png_b64 is not None for p in reply.pages),
            image_b64_chars=sum(len(p.image_png_b64 or "") for p in reply.pages),
            image_notes=dict(sorted(notes.items())),
            visibility_checked_pages=sum(p.visibility_checked for p in reply.pages),
            parser_version=reply.parser.version,
            parser_ocr=reply.parser.ocr,
        )
    out["parse_s"] = round(time.monotonic() - start, 3)
    return out
print(json.dumps(asyncio.run(main())))
"""

# What the host keeps of the container's JSON: these keys, these types, strings bounded; any
# other key is dropped and a wrong type makes the run incomplete (the summary is the driver
# container's output, read as data).
_NUMBER: Final = (int, float)
RESULT_FIELDS: Final[Mapping[str, tuple[type, ...]]] = {
    "ok": (bool,),
    "stage": (str,),
    "error_class": (str,),
    "status": (int, type(None)),
    "detail": (str,),
    "bytes_sent": (int,),
    "timeout_s": _NUMBER,
    "ready_timeout_s": _NUMBER,
    "ready_wait_s": _NUMBER,
    "parse_s": _NUMBER,
    "pages": (int,),
    "lines": (int,),
    "text_chars": (int,),
    "page_images": (int,),
    "image_b64_chars": (int,),
    "image_notes": (dict,),
    "visibility_checked_pages": (int,),
    "parser_version": (str,),
    "parser_ocr": (str,),
}
MAX_RESULT_STRING: Final = 300
_NOTE_KEY: Final = re.compile(r"(?:dropped|scaled):(?:unreadable|not_rendered|over_budget)")


def summary_from(stdout: bytes) -> dict[str, Any]:
    """The container's one JSON line, kept by `RESULT_FIELDS`; ValueError if it isn't one."""
    parsed = json.loads(stdout)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("ok"), bool):
        raise ValueError("the call in parse-driver printed no summary")
    kept: dict[str, Any] = {}
    for name, types in RESULT_FIELDS.items():
        if name not in parsed:
            continue
        value = parsed[name]
        if isinstance(value, bool) and bool not in types:
            raise ValueError(f"summary field {name} has the wrong type")
        if not isinstance(value, types):
            raise ValueError(f"summary field {name} has the wrong type")
        if isinstance(value, str):
            value = value[:MAX_RESULT_STRING]
        if name == "image_notes" and not all(
            isinstance(k, str) and _NOTE_KEY.fullmatch(k) and type(v) is int
            for k, v in value.items()
        ):
            raise ValueError("summary field image_notes is malformed")
        kept[name] = value
    return kept


_MEMORY_PEAK: Final = ["cat", "/sys/fs/cgroup/memory.peak"]
_UNITS: Final = {
    "b": 1,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "tb": 1000**4,
}
_SIZE: Final = re.compile(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]+)\s*")


def parse_size(value: str) -> int | None:
    """`docker stats`'s `1.25GiB` (the part before ` / `) in bytes, or None."""
    match = _SIZE.fullmatch(value.split("/", 1)[0])
    if match is None or match[2].lower() not in _UNITS:
        return None
    return int(float(match[1]) * _UNITS[match[2].lower()])


def memory_peak(docker: common.Runner, parser: str) -> int | None:
    """The parser cgroup's `memory.peak` (cgroup v2), read as the children's uid."""
    found = docker(["exec", "-u", "10010:10010", parser, *_MEMORY_PEAK], timeout=30)
    value = common.text(found)
    return int(value) if found.returncode == 0 and value.isdigit() else None


class StatsSampler:
    """`docker stats --no-stream` on the parser, again and again, while the parse runs."""

    def __init__(self, docker: common.Runner, container: str) -> None:
        self.docker = docker
        self.container = container
        self.samples: list[int] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            found = self.docker(
                ["stats", "--no-stream", "--format", "{{.MemUsage}}", self.container], timeout=30
            )
            size = parse_size(common.text(found)) if found.returncode == 0 else None
            if size is not None:
                self.samples.append(size)
            self._stop.wait(STATS_INTERVAL_S)

    def __enter__(self) -> StatsSampler:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join(timeout=60)


_SUPERVISOR: Final = (
    common.REPO_ROOT / "apps" / "parser" / "src" / "intake_parser" / "supervisor.py"
)
_ENV_DEFAULT: Final = r'os\.environ\.get\("{name}", (?:"([0-9.]+)"|str\(([0-9 *]+)\))\)'


def supervisor_default(name: str, source: str | None = None) -> str | None:
    """The default `supervisor.py` (this commit's) gives an unset setting: `"120"` or
    `str(20 * 1024 * 1024)` read as its number; None when the source doesn't say plainly."""
    if source is None:
        try:
            source = _SUPERVISOR.read_text(encoding="utf-8")
        except OSError:
            return None
    match = re.search(_ENV_DEFAULT.format(name=re.escape(name)), source)
    if match is None:
        return None
    if match[1] is not None:
        return match[1]
    product = 1
    for factor in match[2].split("*"):
        product *= int(factor.strip())
    return str(product)


def parser_limits(docker: common.Runner, parser: str) -> dict[str, Any]:
    """The parser container's memory, CPU and pids limits and its parse settings (allowlisted
    names only: the parser has no secrets, but nothing else is copied). An unset setting is
    recorded with the default this commit's `supervisor.py` gives it (L6)."""
    found = docker(["inspect", parser])
    try:
        info = json.loads(found.stdout)[0] if found.returncode == 0 else {}
    except (ValueError, IndexError):
        info = {}
    host = info.get("HostConfig") or {}
    env = dict(e.split("=", 1) for e in (info.get("Config") or {}).get("Env") or [] if "=" in e)
    nano = host.get("NanoCpus")
    settings: dict[str, Any] = {}
    for name in PARSER_ENV:
        if name in env:
            settings[name] = {"value": env[name], "source": "container environment"}
        else:
            settings[name] = {
                "value": supervisor_default(name),
                "source": "default in apps/parser/src/intake_parser/supervisor.py at this commit",
            }
    return {
        "memory_bytes": host.get("Memory") or None,
        "cpus": nano / 1e9 if isinstance(nano, int) and nano else None,
        "pids_limit": host.get("PidsLimit") or None,
        "env": settings,
    }


# -- the record ----------------------------------------------------------------------------------

LIMITS: Final = (
    "One synthetic PDF of plain-text receipts in a standard font: no images, no embedded fonts, "
    "no scanned pages. A real long PDF may take longer or use more memory.",
    "One parse on one Docker host, as found; no repeats, so no spread.",
    "The parse stage's own worker is not paused: a document it picks up may wait for the parser "
    "ahead of the probe (counted in ready_wait_s) or overlap its memory readings.",
    "memory.peak is the parser cgroup's high-water mark since the container started: "
    "`peak_raised_during_probe` says the mark rose while the probe ran, which is this parse's "
    "peak only if no other parse overlapped; otherwise the reading is an upper bound.",
    "docker stats samples about once a second and can miss a short spike.",
    "The parse driver's timeouts are the worker's defaults, not read from a running worker; "
    "unset parser settings are recorded with this commit's supervisor.py defaults, which an "
    "image built from another tree may not share.",
)


def _number(value: Any) -> float | None:
    try:
        found = float(value)
    except (TypeError, ValueError):
        return None
    return found if found > 0 and found != float("inf") else None


def evaluate(
    pages: int,
    result: Mapping[str, Any],
    expect: str = EXPECT_PARSED,
    parser_timeout_s: float | None = None,
) -> list[dict[str, Any]]:
    ok = result.get("ok") is True
    if expect == EXPECT_TOO_MANY:
        refused = not ok and result.get("error_class") == REFUSAL_CLASS
        took = result.get("parse_s")
        bound = parser_timeout_s * FAST_SHARE if parser_timeout_s is not None else None
        fast = (
            refused
            and isinstance(took, int | float)
            and not isinstance(took, bool)
            and bound is not None
            and took < bound
        )
        return [
            {
                "name": "the parser refused it as too many pages",
                "result": PASS if refused else FAIL,
                "detail": "parsed" if ok else result.get("error_class"),
            },
            {
                "name": "the refusal came inside a quarter of the parser's time limit",
                "result": PASS if fast else FAIL,
                "detail": {"parse_s": took, "bound_s": bound},
            },
        ]
    returned = result.get("pages")
    return [
        {
            "name": "the parse succeeded",
            "result": PASS if ok else FAIL,
            "detail": "parsed" if ok else result.get("error_class"),
        },
        {
            "name": "every page came back",
            "result": PASS if ok and returned == pages else FAIL,
            "detail": {"sent": pages, "returned": returned},
        },
    ]


def memory_block(
    before: int | None, after: int | None, stats: Sequence[int], limit: int | None
) -> dict[str, Any]:
    raised = before is not None and after is not None and after > before
    stats_max = max(stats) if stats else None
    peak = after if raised else None
    return {
        "cgroup_peak_before_bytes": before,
        "cgroup_peak_after_bytes": after,
        "peak_raised_during_probe": raised,
        "stats_max_bytes": stats_max,
        "stats_samples": len(stats),
        "limit_bytes": limit,
        "peak_share_of_limit": round(peak / limit, 4) if peak and limit else None,
    }


def build_record(
    *,
    run_id: str,
    started: datetime,
    git: common.GitSnapshot,
    pdf: bytes,
    pages: int,
    images: Mapping[str, Any],
    limits_found: Mapping[str, Any],
    result: Mapping[str, Any] | None,
    wall_s: float | None,
    memory: Mapping[str, Any],
    setup_error: str | None,
    expect: str = EXPECT_PARSED,
) -> dict[str, Any]:
    timeout = ((limits_found.get("env") or {}).get("INTAKE_PARSER_TIMEOUT_S") or {}).get("value")
    checks = evaluate(pages, result, expect, _number(timeout)) if result is not None else []
    if setup_error is not None or result is None:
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
        "purpose": (
            "follow-up 362: wall time and memory of one synthetic long PDF through the "
            "running parser, sent as the parse driver sends it"
            if expect == EXPECT_PARSED
            else "follow-up 362: that the running parser refuses one synthetic PDF past "
            "MAX_PAGES by name (ParseTooManyPages) and fast, sent as the parse driver sends it"
        ),
        "input": {
            "kind": "synthetic plain-text receipts, one per page, hand-built PDF, Helvetica",
            "pages": pages,
            "expect": expect,
            "bytes": len(pdf),
            "sha256": hashlib.sha256(pdf).hexdigest(),
            "seed": SEED,
            "page_size_pt": [PAGE_W, PAGE_H],
        },
        "images": dict(images),
        "parser_limits": dict(limits_found),
        "exec_timeout_s": EXEC_TIMEOUT_S,
        "result": dict(result) if result is not None else None,
        "wall_s": wall_s,
        "memory": dict(memory),
        "checks": checks,
        "setup_error": setup_error,
        "overall": overall,
        "limits": list(LIMITS),
    }


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    p.add_argument("--pages", type=int, default=DEFAULT_PAGES, help=f"1 to {MAX_PROBE_PAGES}")
    p.add_argument(
        "--expect",
        choices=(EXPECT_PARSED, EXPECT_TOO_MANY),
        default=EXPECT_PARSED,
        help="parsed (default), or too_many_pages for a PDF past MAX_PAGES",
    )
    p.add_argument("--out-dir", type=Path, default=common.RUNS_DIR)
    return p


def main(
    argv: Sequence[str] | None = None,
    *,
    docker: common.Runner = common.run_docker,
    git: Callable[[], common.GitSnapshot] = common.git_snapshot,
    full_sha: Callable[[], str | None] = common.full_sha,
) -> int:
    args = _parser().parse_args(argv)
    try:
        if not 1 <= args.pages <= MAX_PROBE_PAGES:
            raise common.Refused(f"--pages must be 1 to {MAX_PROBE_PAGES}")
        if args.expect == EXPECT_TOO_MANY and args.pages <= PARSER_MAX_PAGES:
            raise common.Refused(
                f"--expect {EXPECT_TOO_MANY} needs --pages over MAX_PAGES ({PARSER_MAX_PAGES})"
            )
        found = common.refuse_unknown_commit(git)
        parser = common.running_container(docker, "parser")
        driver = common.running_container(docker, "parse-driver")
        if parser is None or driver is None:
            raise common.Refused("the dev stack's parser and parse-driver must both be running")
    except common.Refused as exc:
        print(f"parse pages probe: refused: {exc}", file=sys.stderr)
        return 2

    pdf = make_pdf(args.pages)
    started = datetime.now(UTC)
    run_id = common.new_run_id(RUN_PREFIX, started)
    print(f"parse pages probe {run_id}: {args.pages} pages, {len(pdf)} bytes")
    sha = full_sha()
    images = {
        service: common.image_block(common.container_image(docker, container), sha, service)
        for service, container in (("parser", parser), ("parse-driver", driver))
    }
    limits_found = parser_limits(docker, parser)
    before = memory_peak(docker, parser)
    result: dict[str, Any] | None = None
    setup_error: str | None = None
    with StatsSampler(docker, parser) as sampler:
        start = time.monotonic()
        done = docker(
            ["exec", "-i", driver, "python", "-I", "-c", DRIVER_CODE],
            stdin=pdf,
            timeout=EXEC_TIMEOUT_S,
        )
        wall_s = round(time.monotonic() - start, 3)
    after = memory_peak(docker, parser)
    if common.timed_out(done):
        setup_error = f"timeout: the call in parse-driver ran past {EXEC_TIMEOUT_S:g} s"
    elif done.returncode != 0:
        setup_error = f"the call in parse-driver exited {done.returncode}"
    else:
        try:
            result = summary_from(done.stdout)
        except ValueError as exc:  # json.JSONDecodeError is a ValueError
            setup_error = f"{type(exc).__name__}: {exc}"[:400]
    record = build_record(
        run_id=run_id,
        started=started,
        git=found,
        pdf=pdf,
        pages=args.pages,
        images=images,
        limits_found=limits_found,
        result=result,
        wall_s=wall_s,
        memory=memory_block(before, after, sampler.samples, limits_found["memory_bytes"]),
        setup_error=setup_error,
        expect=args.expect,
    )
    try:
        path = common.write_record(record, args.out_dir)
    except OSError as exc:
        print(f"parse pages probe {run_id}: record not written: {exc}", file=sys.stderr)
        return common.EXIT_NOT_RECORDED
    for check in record["checks"]:
        print(f"  {check['result']:<5} {check['name']}: {json.dumps(check['detail'])}")
    if result is not None:
        shown = {k: result.get(k) for k in ("ready_wait_s", "parse_s", "pages", "error_class")}
        print(f"  result: {json.dumps(shown)}; wall {wall_s} s")
    print(f"  memory: {json.dumps(record['memory'])}")
    for service, image in images.items():
        if image["note"]:
            print(f"  note ({service}): {image['note']}")
    if setup_error:
        print(f"  setup error: {setup_error}")
    print(f"parse pages probe {run_id}: {record['overall']}; record {path.name}")
    if note := common.clean_note(record):
        print(f"  {note}")
    return {PASS: 0, FAIL: 1}.get(record["overall"], 3)


if __name__ == "__main__":
    sys.exit(main())
