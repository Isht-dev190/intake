"""Validated configuration from INTAKE_* environment variables.

Credentials are never in the environment examples or the repo. Locally they are files under the
gitignored `infra/local/credentials/<service>/` (written by `intake-dev credentials`), read as
pydantic-settings secret files; a deployed service sets the variables from its host's secret store.
"""

import ipaddress
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, Literal, Self
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

from intake_api.devsetup import REPO_ROOT, credentials_dir, sentry_env_file
from intake_api.tenancy import LOCAL_DEV_TENANT_ID, PUBLIC_SAMPLES_TENANT_ID

# Local default: the `api` role on the Compose Postgres (compose.yaml, ADR 0017).
DEFAULT_DATABASE_URL = "postgresql+psycopg://api@127.0.0.1:5432/intake"
# The most attachments one email may hold (`email_intake.MAX_ATTACHMENTS`), and so the most
# writes it charges at once; here so the write limits can be checked against it.
MAX_EMAIL_ATTACHMENTS: Final = 10


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="INTAKE_", extra="ignore")

    # The role's password comes from `database_password` (locally its credentials file) and is
    # put into the URL unless the URL already has one; the URL is kept out of the repr either way.
    database_url: str = Field(default=DEFAULT_DATABASE_URL, repr=False)
    database_password: SecretStr | None = None
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    # The proxies whose `X-Forwarded-For` the API trusts for the client address (follow-up 543;
    # `ratelimit.client_address`): IP addresses or networks, comma-separated. Empty, the default:
    # none, so the client is the TCP peer and no process on the API's loopback can name another
    # address (uvicorn's own default trusts 127.0.0.1 and ::1). Behind a reverse proxy, list that
    # proxy's address only, and make it the only way in. `*` is refused.
    forwarded_allow_ips: str = Field(default="", max_length=4096)
    ready_timeout_s: float = Field(default=2.0, gt=0, le=30)

    # Object store (ADR 0013).
    s3_endpoint_url: str = "http://127.0.0.1:8333"
    s3_region: str = "us-east-1"
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None
    s3_timeout_s: float = Field(default=5.0, gt=0, le=60)

    # The untrusted parser, reached only by the parse driver over the internal network (ADR 0010).
    parser_url: str = "http://127.0.0.1:8080"
    # At most 175 s: with the driver's 120 s ready-wait it stays under the stage's 300 s timeout.
    parser_timeout_s: float = Field(default=150.0, gt=0, le=175)

    # The extract stage (ADR 0014): input mode, thinking, an optional preferred provider (the
    # router still applies the data guard), and the version recorded with every model call.
    # The mode is unset by default: each provider then runs its own default, as ADR 0014 decides
    # (`extract.DEFAULT_INPUT_MODES`: Ollama hybrid, its Eval 0 winner; Gemini text, no winner
    # yet). A mode set here applies to every provider. `rules` is the rules baseline (ADR 0014,
    # option 1): no model, no provider keys loaded.
    extract_mode: Literal["text", "image", "hybrid", "rules"] | None = None
    extract_thinking: bool = False
    extract_provider: str | None = None
    pipeline_version: str = Field(default="dev", min_length=1, max_length=64)

    upload_max_bytes: int = Field(default=20 * 1024 * 1024, gt=0, le=100 * 1024 * 1024)

    # Until API keys land (S5.4), every request acts for this one tenant. Allowed only while the
    # API is configured for a loopback address; each request must also come from a loopback
    # client, name an allowed Host (against DNS rebinding) and, if it carries an Origin, an
    # allowed one (against other web pages posting to 127.0.0.1). Empty turns it off.
    dev_tenant_id: UUID | None = LOCAL_DEV_TENANT_ID
    allowed_hosts: list[str] = ["127.0.0.1", "localhost"]
    allowed_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]

    # Email intake (S6.3, `intake_api.email_intake`): the cap on a whole .eml, checked before the
    # body is read. Base64 makes an attachment a third larger, so the default leaves room for one
    # attachment at the upload cap; each decoded attachment is still held to `upload_max_bytes`.
    email_max_bytes: int = Field(default=30 * 1024 * 1024, gt=0, le=150 * 1024 * 1024)

    # People sign-in (S5.2, `intake_api.sessions`, ADR 0021): a web session's absolute lifetime
    # and its idle timeout (both chosen defaults, not measurements), and whether the session
    # cookie the API sets is `Secure` (off only for plain-http local development).
    session_ttl_s: int = Field(default=12 * 3600, ge=300, le=30 * 24 * 3600)
    session_idle_s: int = Field(default=2 * 3600, ge=60, le=30 * 24 * 3600)
    session_cookie_secure: bool = True

    # Failure containment (S2.3, `intake_api.containment`): whether a single HTTP 429 naming a
    # per-day quota pauses its provider at once for the quota's wait. On by default (maintainer
    # decision A10 of 2026-12-27, ADR 0015 amendment); any other 429 still counts towards the
    # N-consecutive-failures pause. Off: every 429 counts as one failure.
    extract_pause_on_quota: bool = True
    # Free probes (follow-up 118; proposed ADR 0015 amendment of 2026-12-29, awaiting the
    # maintainer): how many failed probes of a paused provider a document may make without
    # using an attempt (`ExtractStage.free_probes`). 0, the default, is ADR 0015 as accepted.
    extract_free_probes: int = Field(default=0, ge=0, le=50)

    # The validate stage (`intake_api.validate`): whether an image upload read in image or hybrid
    # mode is grounded with OCR tolerance (`rules.check(..., ocr_image=True)`, `receipt-rules-v7`,
    # follow-up 353). It widens what D36 counts as a value appearing in the parsed text, so it is
    # off until the maintainer records a D36 amendment (follow-up 500); off, grounding is exact.
    validate_ocr_tolerance: bool = False

    # Structured logs (S7.2, `intake_api.logs`, docs/runbooks/logs.md): one JSON object per line
    # by default; `text` is plain lines for reading in a local terminal.
    log_format: Literal["json", "text"] = "json"

    # Write rate limits (follow-ups 17, 66; `intake_api.ratelimit`): uploads and emails counted
    # per caller (API key, signed-in account or the dev tenant) and per tenant, in fixed windows
    # of `rate_limit_window_s`; over a limit is a 429 with Retry-After. 0 turns a limit off.
    # First values, not measured.
    rate_limit_window_s: int = Field(default=60, ge=1, le=3600)
    # Each is 0 (off) or at least `MAX_EMAIL_ATTACHMENTS`: an email (IMAP or `POST /emails`)
    # charges up to that many writes at once, all or nothing, so a lower limit would refuse such
    # a message every window: a caller's 429 that no retry clears, or an IMAP cursor that never
    # passes it (follow-up 281).
    rate_limit_caller_writes: int = Field(default=60, ge=0, le=100_000)
    rate_limit_tenant_writes: int = Field(default=300, ge=0, le=1_000_000)
    # Reads of stored page data (follow-up 461): each answer of `GET /documents/{id}/layout` or
    # `GET /documents/{id}/pages/{n}/image` that would read the store (not a 304, 404 or 409),
    # counted per caller and per tenant in the same windows, apart from the writes. A review
    # page reads one layout and a page image or two per document. First values, not measured.
    rate_limit_caller_reads: int = Field(default=600, ge=0, le=1_000_000)
    rate_limit_tenant_reads: int = Field(default=3000, ge=0, le=10_000_000)
    # Writes in progress at once per API process (each may hold a file of up to the upload or
    # email cap in memory); one more is a 503 with Retry-After. First value, not measured.
    write_concurrency: int = Field(default=8, ge=1, le=256)

    # The orphan sweep (follow-up 18, `maintenance.sweep_orphans`; review of the e2e slice, H1).
    # The object store is shared by every database on this machine (the dev one, the tests',
    # the drills' scratch ones) and a key's owner is judged by the sweeping database's rows only,
    # so a delete pass runs only while `orphan_sweep` is `on` and the maintenance worker is
    # connected to the one database named here (`current_database()`, checked on every pass).
    # Anything else deletes nothing and logs a warning. Default: on, for the dev database.
    orphan_sweep: Literal["off", "on"] = "on"
    orphan_sweep_database: str = Field(
        default=make_url(DEFAULT_DATABASE_URL).database or "intake", min_length=1, max_length=63
    )

    @field_validator("forwarded_allow_ips")
    @classmethod
    def _proxy_addresses_only(cls, value: str) -> str:
        entries = [e.strip() for e in value.split(",")] if value.strip() else []
        for entry in entries:
            if not entry or entry == "*":
                raise ValueError("list each trusted proxy's address or network; no empty or '*'")
            try:
                # As uvicorn reads them: a network when it has a "/" (strict), else an address.
                if "/" in entry:
                    ipaddress.ip_network(entry)
                else:
                    ipaddress.ip_address(entry)
            except ValueError:
                raise ValueError(f"not an IP address or network: {entry!r}") from None
        return ",".join(entries)

    @property
    def trusted_proxies(self) -> list[str]:
        """`forwarded_allow_ips` as a list; empty means no proxy is trusted."""
        return self.forwarded_allow_ips.split(",") if self.forwarded_allow_ips else []

    @field_validator("rate_limit_caller_writes", "rate_limit_tenant_writes")
    @classmethod
    def _fits_one_email(cls, value: int) -> int:
        if 0 < value < MAX_EMAIL_ATTACHMENTS:
            raise ValueError(
                f"must be 0 (off) or at least {MAX_EMAIL_ATTACHMENTS}, the most writes one email"
                " charges at once"
            )
        return value

    @field_validator("database_url")
    @classmethod
    def _async_psycopg_only(cls, value: str) -> str:
        if not value.startswith("postgresql+psycopg://"):
            raise ValueError("database_url must use the postgresql+psycopg:// driver")
        return value

    @field_validator("dev_tenant_id", mode="before")
    @classmethod
    def _empty_means_off(cls, value: object) -> object:
        return None if value == "" else value

    @model_validator(mode="after")
    def _password_into_url(self) -> Self:
        if self.database_password is not None:
            self.database_url = with_password(self.database_url, self.database_password)
        return self

    @model_validator(mode="after")
    def _dev_tenant_only_on_loopback(self) -> Self:
        if self.dev_tenant_id is not None and not is_loopback(self.host):
            raise ValueError("dev_tenant_id is allowed only when host is a loopback address")
        if self.dev_tenant_id == PUBLIC_SAMPLES_TENANT_ID:
            # Only `importer` may create public samples (ADR 0017); the API never acts for them.
            raise ValueError("dev_tenant_id must not be the public-samples tenant")
        return self


def with_password(url: str, password: SecretStr | None) -> str:
    """The URL with the password added, unless it has one already or there is none to add."""
    parsed = make_url(url)
    if password is None or parsed.password is not None:
        return url
    return parsed.set(password=password.get_secret_value()).render_as_string(hide_password=False)


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def local_dir(*, module_dir: Path | None = None, repo_root: Path = REPO_ROOT) -> Path | None:
    """`infra/local` of the repo checkout this package runs from, or None when it runs from
    anywhere else (follow-up 19): in an installed copy `devsetup.REPO_ROOT` (`parents[4]` of the
    module) is a folder under the interpreter, never the repo, and nothing is looked for there.
    A deployed service sets `INTAKE_CREDENTIALS_DIR` or its variables instead."""
    here = (module_dir or Path(__file__).resolve().parent).resolve()
    if here != (repo_root / "apps" / "api" / "src" / "intake_api").resolve():
        return None
    return repo_root / "infra" / "local"


def local_credentials_dir(
    service: str, *, module_dir: Path | None = None, repo_root: Path = REPO_ROOT
) -> Path | None:
    """`infra/local/credentials/<service>` of the repo checkout this package runs from, or None
    outside a checkout (`local_dir`)."""
    root = local_dir(module_dir=module_dir, repo_root=repo_root)
    return credentials_dir(service, root) if root is not None else None


def local_sentry_env_file(
    *, module_dir: Path | None = None, repo_root: Path = REPO_ROOT
) -> Path | None:
    """`infra/local/sentry.env` of the repo checkout this package runs from, or None outside a
    checkout (`local_dir`); whether the file exists is the caller's check."""
    root = local_dir(module_dir=module_dir, repo_root=repo_root)
    return sentry_env_file(root) if root is not None else None


def secrets_dir_for(service: str) -> Path | None:
    """`INTAKE_CREDENTIALS_DIR` if set, else the repo's local credentials for `service`; None
    when there is neither or the folder doesn't exist."""
    named = os.environ.get("INTAKE_CREDENTIALS_DIR")
    path = Path(named) if named else local_credentials_dir(service)
    return path if path is not None and path.is_dir() else None


# The name pydantic-settings reads `database_url` from, as a variable or a secrets file (case
# ignored: `Settings` is not case sensitive).
DATABASE_URL_SOURCE = "intake_database_url"


def _source_sets_database_url(secrets_dir: Path | None) -> bool:
    if any(name.lower() == DATABASE_URL_SOURCE for name in os.environ):
        return True
    if secrets_dir is None:
        return False
    return any(p.name.lower() == DATABASE_URL_SOURCE and p.is_file() for p in secrets_dir.iterdir())


def load_settings(service: str = "api") -> Settings:
    """Settings for one service: its local credential files if they exist, and, unless the
    environment or a credential file (`intake_database_url`) names a database URL, the local
    database as the service's own role (ADR 0017). The role default is passed as an init value,
    which pydantic-settings ranks above every source, so it is only passed when no source sets
    the URL (follow-up 23)."""
    secrets_dir = secrets_dir_for(service)
    overrides: dict[str, Any] = {}
    if not _source_sets_database_url(secrets_dir):
        default = Settings.model_fields["database_url"].default
        overrides["database_url"] = (
            make_url(default).set(username=service).render_as_string(hide_password=False)
        )
    if secrets_dir is not None:
        return Settings(_secrets_dir=secrets_dir, **overrides)
    return Settings(**overrides)


@lru_cache
def get_settings() -> Settings:
    return load_settings("api")
