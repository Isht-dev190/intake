"""Follow-up 101: the stdlib email parser on worst-case shapes inside the email limits. Its
memory and time grow with the line count, so a message of short or empty lines is refused
before parsing; shapes just inside the limits cost about what an ordinary base64 attachment of
the same size costs. Pure CPU work: no database or object store. Every message is synthetic."""

import base64
import time
import tracemalloc
from collections.abc import Callable
from contextlib import suppress

import pytest

from intake_api import email_intake
from intake_api.email_intake import (
    LINE_ALLOWANCE,
    MAX_HEADER_BYTES,
    MIN_BYTES_PER_LINE,
    _Refused,
    line_count,
    max_lines,
    plan_message,
)

MIB = 1024 * 1024
SIZE = 2 * MIB  # big enough that per-line cost dominates, small enough for a test run
UPLOAD_CAP = 20 * MIB
PNG = b"\x89PNG\r\n\x1a\n"
_ATTACHMENT_HEAD = (
    b"Content-Type: image/png\nContent-Disposition: attachment\n"
    b"Content-Transfer-Encoding: base64\n\n"
)


def _multipart(body: bytes, headers: bytes = b"", eol: bytes = b"\n") -> bytes:
    head = (
        b"From: s@example.com\n" + headers + b"MIME-Version: 1.0\n"
        b'Content-Type: multipart/mixed; boundary="b"\n\n--b\n' + _ATTACHMENT_HEAD
    )
    return head.replace(b"\n", eol) + body + (b"\n--b--\n").replace(b"\n", eol)


def _ordinary(size: int = SIZE, eol: bytes = b"\n") -> bytes:
    """A PNG attachment of about `size` bytes once encoded: 77-byte base64 lines."""
    encoded = base64.encodebytes(PNG + bytes(size * 3 // 4 - len(PNG)))
    return _multipart(encoded.replace(b"\n", eol), eol=eol)


def _dense_lines() -> bytes:
    """Lines of exactly the minimum average length: as dense as the limit allows."""
    line = b"A" * (MIN_BYTES_PER_LINE - 1) + b"\n"
    return _multipart(line * (SIZE // len(line)))


def _long_folded_header() -> bytes:
    """A header folded into one-character lines, just inside the header-block limit."""
    folded = b"X-Long: a\n" + b" b\n" * ((MAX_HEADER_BYTES - 1024) // 3)
    return _multipart(base64.encodebytes(PNG + bytes(SIZE * 3 // 4)), headers=folded)


def _defects() -> bytes:
    """A body full of lines the parser records as defects: unterminated boundaries, bad
    base64 padding and stray header-like lines, at a line length within the limit."""
    junk = (b"--not-the-boundary" + b"=" * 20 + b"\n", b"Content-Type: x" + b"\0" * 30 + b"\n")
    return _multipart(b"".join(junk) * (SIZE // sum(len(j) for j in junk)))


def _cost(raw: bytes) -> tuple[int, float]:
    """Peak traced memory and elapsed seconds of planning one message."""
    tracemalloc.start()
    started = time.perf_counter()
    # Skipped attachments and refusals after parsing still did the parsing under test.
    with suppress(_Refused):
        plan_message(raw, UPLOAD_CAP)
    elapsed = time.perf_counter() - started
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    return peak, elapsed


@pytest.mark.parametrize(
    "raw",
    [
        _multipart(b"\n" * SIZE),
        _multipart(b"\r" * SIZE),
        _multipart(b"\r\n" * (SIZE // 2)),
        b"From: s@example.com\nContent-Type: text/plain\n\n" + b"a: b\n" * (SIZE // 5),
    ],
    ids=["lf", "cr", "crlf", "header-like-body"],
)
def test_a_message_of_short_lines_is_refused_before_parsing(
    monkeypatch: pytest.MonkeyPatch, raw: bytes
) -> None:
    def never(*args: object, **kwargs: object) -> None:
        raise AssertionError("the parser ran")

    monkeypatch.setattr(email_intake, "BytesParser", never)
    with pytest.raises(_Refused) as refused:
        plan_message(raw, UPLOAD_CAP)
    assert refused.value.status_code == 422
    assert f"{MIN_BYTES_PER_LINE} bytes" in str(refused.value.detail)


def test_line_counting_matches_the_parsers_line_endings() -> None:
    assert line_count(b"a\nb\rc\r\nd") == 3
    assert max_lines(0) == LINE_ALLOWANCE
    # A small message may have short lines (a body of blank lines), up to the allowance.
    small = b"From: s@example.com\nContent-Type: text/plain\n\n" + b"\n" * (LINE_ALLOWANCE - 10)
    with pytest.raises(_Refused, match="no attachments"):
        plan_message(small, UPLOAD_CAP)


@pytest.mark.parametrize("eol", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_an_ordinary_base64_attachment_passes_the_line_check(eol: bytes) -> None:
    raw = _ordinary(eol=eol)
    assert line_count(raw) <= max_lines(len(raw))
    plan = plan_message(raw, UPLOAD_CAP)
    assert [a.content_type for a in plan.attachments] == ["image/png"]


@pytest.mark.parametrize(
    "shape", [_dense_lines, _long_folded_header, _defects], ids=["dense", "folded", "defects"]
)
def test_worst_shapes_inside_the_limits_cost_about_an_ordinary_message(
    shape: Callable[[], bytes],
) -> None:
    """Relative bounds against an ordinary message of the same size, measured in the same run,
    so the test holds on a slower machine. The factors are test bounds, not measurements."""
    raw = shape()
    assert line_count(raw) <= max_lines(len(raw))  # inside the limits: it is parsed
    ordinary_peak, ordinary_s = _cost(_ordinary(len(raw)))
    peak, elapsed = _cost(raw)
    assert peak <= 1.5 * ordinary_peak, (peak, ordinary_peak)
    assert elapsed <= 5 * ordinary_s + 1.0, (elapsed, ordinary_s)
