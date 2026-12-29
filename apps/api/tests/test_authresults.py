"""The receiving provider's DMARC verdict from `Authentication-Results` (RFC 8601), for the IMAP
sender allow-list (follow-up 209). Every header here is synthetic."""

import pytest

from intake_api.authresults import MAX_HEADER_CHARS, dmarc_pass_domain

MX = "mx.provider.test"


@pytest.mark.parametrize(
    ("header", "domain"),
    [
        (f"{MX}; dmarc=pass (p=REJECT) header.from=example.com", "example.com"),
        (
            f"{MX.upper()} 1; spf=pass smtp.mailfrom=example.com;\t"
            " dmarc=pass header.from=Example.COM.",
            "example.com",
        ),
        (
            f'"{MX}"; dkim=pass header.d=example.com; dmarc/1=pass header.from="example.com"',
            "example.com",
        ),
        (
            f"{MX}; arc=pass; dmarc=pass action=none header.from=example.com policy.dmarc=reject",
            "example.com",
        ),
    ],
)
def test_a_dmarc_pass_from_the_trusted_id_names_its_domain(header: str, domain: str) -> None:
    assert dmarc_pass_domain(header, MX) == domain


@pytest.mark.parametrize(
    "header",
    [
        "",
        MX,
        f"{MX}; none",
        "other.test; dmarc=pass header.from=example.com",  # another provider's id
        f"{MX}.evil.test; dmarc=pass header.from=example.com",
        f"{MX}; dmarc=fail header.from=example.com",
        f"{MX}; dmarc=bestguesspass header.from=example.com",
        f"{MX}; dmarc=pass",  # no domain
        # A pass that is only a comment, or only inside a quoted reason.
        f"{MX}; dmarc=fail (dmarc=pass header.from=example.com) header.from=example.com",
        f'{MX}; dmarc=fail reason="; dmarc=pass header.from=example.com" header.from=example.com',
        f"({MX}; dmarc=pass header.from=example.com) other.test; dmarc=pass",
        # Two DMARC verdicts: neither is trusted.
        f"{MX}; dmarc=pass header.from=example.com; dmarc=fail header.from=example.com",
        # Unclosed comment or quote.
        f"{MX}; dmarc=pass header.from=example.com (unclosed",
        f'{MX}; dmarc=pass header.from="example.com',
        f"{MX}; dmarc=pass header.from=example.com " + "x" * MAX_HEADER_CHARS,
        # RFC 2047 encoded words (review of wave 23A): never decoded, never a verdict.
        f"{MX}; dkim=pass header.s==?utf-8?q?x;_dmarc=3Dpass_header.from=3Dexample.com?=",
        f"{MX}; dmarc=pass header.from==?utf-8?q?example.com?=",
        # Microsoft 365's form: no authserv-id, so no verdict for any configured id.
        "spf=pass (sender IP is 192.0.2.1) smtp.mailfrom=example.com; dmarc=pass action=none"
        " header.from=example.com",
        # Not unfolded.
        f"{MX}; spf=pass smtp.mailfrom=example.com;\r\n dmarc=pass header.from=example.com",
    ],
)
def test_anything_else_is_no_verdict(header: str) -> None:
    assert dmarc_pass_domain(header, MX) is None


def test_microsoft_365s_form_never_passes_for_its_own_name() -> None:
    header = "spf=pass smtp.mailfrom=example.com; dmarc=pass header.from=example.com"
    for authserv_id in ("spf=pass", "spf", "protection.outlook.com"):
        assert dmarc_pass_domain(header, authserv_id) is None
