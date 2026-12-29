"""The receiving mail provider's DMARC verdict, from its `Authentication-Results` header (RFC
8601), for the IMAP poller's sender allow-list (follow-up 209).

The header is untrusted text like the rest of a message, except for the one the receiving
provider adds: it is the topmost (a server prepends its trace headers), and it names the
provider's own authserv-id. A sender can write an `Authentication-Results` header that claims
that id too, so only the topmost header is read, and only for a provider that adds one to
every message it receives and removes or out-ranks copies claiming its id (RFC 8601 §5): that
is the maintainer's config (`MailboxConfig.trusted_authserv_id`), to be checked against the
real provider (follow-up 193). Comments and quoted strings are skipped while the header is
split, so `dmarc=fail (dmarc=pass)` or `reason="; dmarc=pass"` never reads as a pass. The
value is read raw (the IMAP poller never decodes it) and one holding an RFC 2047 encoded word
(`=?`) is no verdict, so `=?utf-8?q?=28?=` can't open a comment around the provider's own
`dmarc=fail`, nor `=?utf-8?q?;_dmarc=3Dpass?=` add a pass. Microsoft 365 writes its header with
no authserv-id (`Authentication-Results: spf=pass ...`): there this check never passes.
"""

from collections.abc import Iterator
from typing import Final

# A bound on the header value read (RFC 5322 lines are 998 characters; a provider's header for
# one message is a few lines). A longer one is not read: no verdict.
MAX_HEADER_CHARS: Final = 8192


def _strip_comments(value: str) -> str | None:
    """`value` with RFC 5322 comments (nested, with quoted pairs) replaced by a space, quoted
    strings kept as they are; None if a comment or a quoted string is not closed."""
    out: list[str] = []
    depth = 0
    quoted = False
    chars = iter(value)
    for ch in chars:
        if quoted:
            out.append(ch)
            if ch == "\\":
                out.append(next(chars, ""))
            elif ch == '"':
                quoted = False
        elif depth:
            if ch == "\\":
                next(chars, "")
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if not depth:
                    out.append(" ")
        elif ch == "(":
            depth = 1
        elif ch == '"':
            quoted = True
            out.append(ch)
        else:
            out.append(ch)
    if depth or quoted:
        return None
    return "".join(out)


def _split(value: str, separators: str) -> Iterator[str]:
    """`value` split on any of `separators` outside quoted strings (comments already gone)."""
    part: list[str] = []
    quoted = False
    chars = iter(value)
    for ch in chars:
        if quoted:
            part.append(ch)
            if ch == "\\":
                part.append(next(chars, ""))
            elif ch == '"':
                quoted = False
        elif ch == '"':
            quoted = True
            part.append(ch)
        elif ch in separators:
            yield "".join(part)
            part = []
        else:
            part.append(ch)
    yield "".join(part)


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] == '"':
        inner = value[1:-1]
        out: list[str] = []
        chars = iter(inner)
        for ch in chars:
            out.append(next(chars, "") if ch == "\\" else ch)
        return "".join(out)
    return value


def dmarc_pass_domain(header: str, authserv_id: str) -> str | None:
    """The `header.from` domain of a `dmarc=pass` result in this `Authentication-Results` value
    if its authserv-id is `authserv_id` (compared without case); None for anything else: another
    id or none (Microsoft 365's form), no DMARC result, a result other than pass, two DMARC
    results, an unclosed comment or quote, an RFC 2047 encoded word, a line break, or a value
    over `MAX_HEADER_CHARS`."""
    if len(header) > MAX_HEADER_CHARS or "=?" in header or "\r" in header or "\n" in header:
        # An RFC 2047 encoded word: a decoder would turn it into `;`, `(` or `dmarc=pass`
        # (review of wave 23A); no provider writes one into its own verdict. A line break
        # left in means the value was not unfolded: not read either.
        return None
    clean = _strip_comments(header)
    if clean is None:
        return None
    parts = [p.strip() for p in _split(clean, ";")]
    head = parts[0].split()
    # A first word with `=` is a result, not an id: a header with no authserv-id (Microsoft
    # 365's form) matches no configured id.
    if not head or "=" in head[0] or "=" in authserv_id:
        return None
    if _unquote(head[0]).lower().rstrip(".") != authserv_id.lower().rstrip("."):
        return None
    verdicts: list[str | None] = []
    for resinfo in parts[1:]:
        tokens = [t for t in _split(resinfo, " \t\r\n") if t]
        if not tokens:
            continue
        method, eq, result = tokens[0].partition("=")
        if not eq or method.split("/", 1)[0].strip().lower() != "dmarc":
            continue
        domain = None
        for token in tokens[1:]:
            name, eq, prop = token.partition("=")
            if eq and name.lower() == "header.from":
                domain = _unquote(prop).lower().rstrip(".") or None
        verdicts.append(domain if result.lower() == "pass" else None)
    return verdicts[0] if len(verdicts) == 1 else None
