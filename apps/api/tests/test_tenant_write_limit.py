"""The write limits fit one email's charge (follow-up 281; the caller limit since review L2).

An email (IMAP or `POST /emails`) charges up to `email_intake.MAX_ATTACHMENTS` writes at once,
all or nothing. A caller or tenant limit of 1 to 9 would refuse a 10-attachment message every
window (a caller's 429 that no retry clears, an IMAP mailbox's cursor that never passes it), so
the settings refuse such a limit, as `ImapSettings.rate_limit_writes` does for a mailbox's own
counter.
"""

import pytest
from pydantic import ValidationError

from intake_api import email_intake
from intake_api.settings import MAX_EMAIL_ATTACHMENTS, Settings

LIMITS = ("rate_limit_caller_writes", "rate_limit_tenant_writes")


def test_the_settings_bound_is_the_email_attachment_cap() -> None:
    assert email_intake.MAX_ATTACHMENTS == MAX_EMAIL_ATTACHMENTS == 10


@pytest.mark.parametrize("field", LIMITS)
@pytest.mark.parametrize("limit", [1, 5, 9])
def test_a_limit_below_one_email_s_charge_is_refused(field: str, limit: int) -> None:
    with pytest.raises(ValidationError, match="at least 10"):
        Settings(**{field: limit})


@pytest.mark.parametrize("field", LIMITS)
@pytest.mark.parametrize("limit", ["3", "9"])
def test_a_limit_below_one_email_s_charge_is_refused_from_the_environment(
    field: str, limit: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(f"INTAKE_{field.upper()}", limit)
    with pytest.raises(ValidationError, match=field):
        Settings()


@pytest.mark.parametrize("field", LIMITS)
@pytest.mark.parametrize("limit", [0, 10, 300])
def test_a_limit_of_zero_or_one_email_s_charge_is_accepted(field: str, limit: int) -> None:
    assert getattr(Settings(**{field: limit}), field) == limit
