"""The browser check's sign-in mode (`--sign-in`; roadmap 5.2, ADR 0021).

**It writes to the database the API uses**: one tenant, two accounts and their sessions, made
with the operator CLIs as `migrator` (`intake-tenants`, `intake-users`; no hand-written SQL).
The first account is in the first tenant (default the local-dev tenant, whose documents the
cross-tenant and ended-session probes read); the second is in a tenant made for the run. Each
password is generated here, sent on stdin to `intake-users create` and typed into the sign-in
form, and never printed, logged or recorded; session tokens are read from the browser's cookie
jar only to copy them between browser contexts. At the end every account it tried to make is
disabled (which revokes its sessions); the run's tenant stays, as `intake-tenants` has no delete.

Checks, each recorded per case like the app's screens (build `sign-in`). The record's `rows`
block says which follow-up rows a fully passing run closes and which it only narrows:

- signing in through /sign-in (fields, button, landing on /documents, an HttpOnly cookie) and,
  on every app screen read signed in, the header naming the account and its workspace (298);
- a wrong password: the error, no session cookie, an empty password field (narrows 112);
- signed in to the second tenant, the first tenant's document URLs are "Document not found" and
  none is in its inbox (108);
- sign-out from /sign-in, and the token it ended refused afterwards (narrows 132); the page a
  failed sign-out lands on (`/sign-in?signed-out=failed`), opened by its URL with the session
  live (it says so and keeps Sign out) and after sign-out (it claims nothing) (narrows 132);
- with the second account's ended session, Next task on /review shows "Your session ended"
  with a Sign in button (850);
  with `--web-requires-sign-in`, a refused upload offers Sign in, which forgets the cookie and
  opens the form with its note, and signing in again keeps the row (320; narrows 334);
- the first account signed in again, signed out, and its ended token probed on every screen,
  its document pages and their page-image route: no rows, no document, no task (narrows 114);
- with the web server started with `INTAKE_WEB_REQUIRE_SIGN_IN=1` (declared with
  `--web-requires-sign-in`, and checked): no cookie and a junk cookie redirect every screen,
  document page and page image to /sign-in, and a review page whose cookie turned to junk is
  sent to /sign-in by Next task (narrows 114);
- without it: the local-dev tenant served under the `localhost` Host (narrows 132);
- with `--allow-writes` too (follow-up 95), after every case above: the second account signed
  in afresh, and the interaction screen's upload (one CORD dev PNG, through the running workers
  for that tenant) and superseded flow run in the run's own tenant, which has no other
  document, so the upload is its only review task (`facts.write_tenant` names the tenant).

Expiry: the web cookie expires with the session's absolute expiry, so a browser never sends an
absolutely expired token; only an idle timeout or a revocation reaches the API's 401, and both
take the same path (`sessions.verify_session`). A revocation stands in for the idle timeout.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import secrets
import struct
import subprocess
import time
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse
from uuid import UUID

import check_screens as cs
from playwright.sync_api import Browser, BrowserContext, Page
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

# apps/api/src/intake_api/tenancy.py (a test checks they agree).
LOCAL_DEV_TENANT_ID = UUID("00000000-0000-4000-8000-000000000002")
PUBLIC_SAMPLES_TENANT_ID = UUID("00000000-0000-4000-8000-000000000001")
# Its name (`tenants.FIXED_NAMES`), what the header shows for it.
LOCAL_DEV_NAME = "Local development"
API_DIR = cs.REPO_ROOT / "apps" / "api"
SESSION_COOKIE = "intake_session"  # apps/web/src/lib/auth-cookie.ts
JUNK_COOKIE = "not-a-session-token"  # any value without the token's shape
EMAIL_DOMAIN = "example.test"  # a reserved name (RFC 2606): no mail can go anywhere
WITHHELD = "[withheld]"
ADMIN_TIMEOUT_S = 120
FORM_TIMEOUT_MS = 20_000
UPLOAD_NAME = "browser-check-sign-in.png"
# App copy the checks read (tests tie each to apps/web/src).
WRONG_SIGN_IN_TEXT = "Wrong workspace, email or password."
SIGNED_OUT_TEXT = "You\u2019re signed out."
# app/sign-in/page.tsx: where signOutAction sends a sign-out the API couldn't be told of.
SIGN_OUT_FAILED_PATH = "/sign-in?signed-out=failed"
SIGN_OUT_FAILED_TEXT = (
    "Sign-out failed: the Intake API couldn\u2019t be told, so you\u2019re still signed in."
    " Try again."
)
FAILED_PAGE_CHECK = "sign-out failed page (opened by its URL)"
FAILED_PAGE_JS = r"""(text) => ({
  alert: [...document.querySelectorAll('[role=alert]')].some((a) => a.textContent.trim() === text),
  signed_in: !!document.querySelector('section[aria-labelledby=signed-in]'),
  button: [...document.querySelectorAll('section[aria-labelledby=signed-in] button')]
    .some((b) => (b.textContent || '').trim().startsWith('Sign out')),
  form: !!document.getElementById('password'),
})"""
SESSION_ENDED_NOTE = "refused your session"
# review-workbench.tsx: a 401 or 403 on a review call is `signed_out` (lib/review.ts, 850).
REVIEW_ENDED_TITLE = "Your session ended"
NOT_FOUND_TITLE = "Document not found"
# The error pages' headings (app/error.tsx and the segments' error.tsx).
ERROR_TITLES = frozenset(
    {
        "Something went wrong",
        "Can\u2019t reach the Intake API",
        "The review screen failed",
        "Can\u2019t load Google Drive",
        "Can\u2019t load mail intake",
    }
)
BUILD = "sign-in"
UUID_LINE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SECRET_MIN = 8  # shorter strings are never registered (they would redact ordinary words)
# Absolute paths in a CLI's error line (a home folder, the checkout): replaced, never recorded.
_PATHS = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\|/)[^\s'\"]*")

WRITES = (
    "one tenant, two accounts and their sessions in the database the API uses; every account"
    " tried is disabled at the end, the tenant stays (no delete command)"
)
# With --allow-writes too (follow-up 95): the run's writes happen in that tenant.
OWN_TENANT_WRITES = (
    "; with --allow-writes, one CORD dev PNG uploaded into the run's tenant through the running"
    " workers (one model call on the extract worker's provider), its review task claimed and"
    " the document reprocessed once (a second model call on that provider), and the"
    " reprocessed generation's review task claimed"
)
OWN_TENANT_CHECK = "writes: signed in to the run's own tenant"
ENDED_SESSION = (
    "revoked by sign-out. The web cookie expires with the session's absolute expiry, so only an"
    " idle timeout or a revocation reaches the API's 401; a revocation stands in for the idle"
    " timeout (same path, sessions.verify_session)"
)


# --- pure logic ------------------------------------------------------------------------------


class Withheld:
    """Every secret of the run (passwords, session tokens), to keep them out of what it writes:
    the record, the console and the admin commands' output. `scrub` also counts what it found
    (`hits`): any hit is a secret that reached a result, and fails the run."""

    def __init__(self) -> None:
        self._values: set[str] = set()
        self.hits = 0

    def add(self, value: str) -> str:
        if len(value) < SECRET_MIN:
            raise ValueError("a secret this short would redact ordinary text")
        self._values.add(value)
        return value

    def __len__(self) -> int:
        return len(self._values)

    def redact_text(self, text: str) -> str:
        for value in sorted(self._values, key=len, reverse=True):
            text = text.replace(value, WITHHELD)
        return text

    def count_in(self, text: str) -> int:
        return sum(text.count(value) for value in self._values)

    def scrub(self, text: str) -> str:
        """`redact_text`, counting each secret found in `hits`."""
        found = self.count_in(text)
        if not found:
            return text
        self.hits += found
        return self.redact_text(text)

    def redact(self, obj: Any) -> tuple[Any, int]:
        """`obj` (JSON-shaped) with every secret replaced, and how many were found."""
        if isinstance(obj, str):
            return self.redact_text(obj), self.count_in(obj)
        if isinstance(obj, dict):
            out: dict[Any, Any] = {}
            found = 0
            for key, value in obj.items():
                new_key, k = self.redact(key) if isinstance(key, str) else (key, 0)
                out[new_key], v = self.redact(value)
                found += k + v
            return out, found
        if isinstance(obj, list | tuple):
            items = [self.redact(value) for value in obj]
            return [i for i, _ in items], sum(n for _, n in items)
        return obj, 0


def new_password() -> str:
    """32 URL-safe characters (the API takes 12 to 1024; `intake-users` reads one stdin line)."""
    return secrets.token_urlsafe(24)


@dataclass(frozen=True)
class Plan:
    """Who the run makes: names only, no credential."""

    stamp: str
    first_tenant: UUID
    second_tenant_name: str
    second_tenant_slug: str
    first_email: str
    second_email: str


def plan_accounts(run_id: str, first_tenant: UUID) -> Plan:
    """The run's account emails and its second tenant's name and slug, from the run id, so each
    run makes new ones (tenant names and account emails are unique)."""
    stamp = run_id.removeprefix("browser-check-").lower()
    if not re.fullmatch(r"[0-9a-z-]{4,40}", stamp):
        raise ValueError(f"not a run id this tool makes: {run_id!r}")
    return Plan(
        stamp=stamp,
        first_tenant=first_tenant,
        second_tenant_name=f"Browser check {stamp}",
        second_tenant_slug=f"bc-{stamp}",
        first_email=f"browser-check-{stamp}-first@{EMAIL_DOMAIN}",
        second_email=f"browser-check-{stamp}-second@{EMAIL_DOMAIN}",
    )


def check_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """The sign-in flags' rules (`parser.error` exits 2)."""
    if not args.sign_in:
        for flag, given in (
            ("--web-requires-sign-in", args.web_requires_sign_in),
            ("--first-tenant", args.first_tenant is not None),
        ):
            if given:
                parser.error(f"{flag} needs --sign-in")
        return
    if args.showcase_only:
        parser.error("--sign-in checks the app; it can't run with --showcase-only")
    if args.max_documents < 1:
        parser.error("--sign-in needs --max-documents 1 or more (the cross-tenant probes)")
    if args.first_tenant is None:
        args.first_tenant = LOCAL_DEV_TENANT_ID
    if args.first_tenant == PUBLIC_SAMPLES_TENANT_ID:
        parser.error("--first-tenant can't be the public-samples tenant (it has no accounts)")


def parse_tenant_id(stdout: str) -> str:
    """The id `intake-tenants create` prints alone on stdout's last line."""
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not lines or not UUID_LINE.fullmatch(lines[-1]):
        raise AdminError("intake-tenants create printed no tenant id")
    return lines[-1]


def stderr_summary(stderr: str) -> str:
    """A CLI's last stderr line with absolute paths replaced (the caller redacts secrets)."""
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    return _PATHS.sub("<path>", lines[-1]) if lines else "no message"


def rows_block(web_requires_sign_in: bool) -> dict[str, dict[str, str]]:
    """Which follow-up rows this run's checks close if every one passes, and which they only
    narrow, with what is left. A run never closes a row by itself: the lead reads the record."""
    close = {
        "108": "signed in to a second tenant, the first tenant's documents are not found",
        "298": "the header shows the account and tenant_name on every app screen",
        "850": "Next task with an ended session shows 'Your session ended' and Sign in",
    }
    narrow = {
        "112": "left: sign-in with the API down (not reachable by this tool)",
        "114": "left: approve, edit and reject on an ended session (not reached)",
        "132": "left: the sign-out-failed state reached through a real failure (needs the API"
        " stopped between page and click); its page is checked by its URL",
        "334": "left: code changes (a warning before sign-out drops unsent rows; the in-flight"
        " count kept across forget)",
    }
    if web_requires_sign_in:
        close["320"] = (
            "a refused upload offers Sign in; it forgets the cookie and shows the form's note"
            " (a revoked session stands in for an expired one)"
        )
        narrow["132"] += "; the localhost Host is checked only without sign-in required"
    else:
        narrow["114"] += "; no-cookie and junk-cookie probes need --web-requires-sign-in"
        narrow["320"] = "left: the refused-upload case runs only with --web-requires-sign-in"
        narrow["334"] += "; the sign-in-again round trip runs only with --web-requires-sign-in"
    return {"can_close_if_all_pass": close, "narrows_only": narrow}


@dataclass
class Account:
    role: str  # "first" | "second"
    tenant_id: str
    tenant_label: str  # "local-dev", "given" or "made for this run"
    tenant_name: str | None  # what the header should show, when known
    email: str
    password: str = field(repr=False)
    attempted: bool = False  # `intake-users create` was started
    created: bool = False
    at_end: str = "not attempted"  # "disabled", "absent", "not disabled"

    def as_dict(self) -> dict[str, Any]:
        """For the record: labels only, never the password."""
        return {
            "role": self.role,
            "tenant_id": self.tenant_id,
            "tenant_label": self.tenant_label,
            "tenant_name": self.tenant_name,
            "email": self.email,
            "created": self.created,
            "at_end": self.at_end,
        }


class AdminError(Exception):
    """An operator CLI failed; its message holds no secret and no path."""


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


@dataclass
class Admin:
    """`intake-tenants` and `intake-users`, run with `uv run --no-sync` in apps/api, which reach
    the database as `migrator` by their own settings (`INTAKE_MIGRATOR_DATABASE_URL`, or the
    checkout's local defaults): this tool reads no credential file. Passwords go on stdin only."""

    withheld: Withheld
    api_dir: Path = API_DIR
    runner: Runner = subprocess.run
    commands: list[dict[str, Any]] = field(default_factory=list)

    def run(self, tool: str, args: list[str], stdin: str | None = None) -> str:
        shown = self.withheld.redact_text(" ".join([tool, *args]))
        entry: dict[str, Any] = {"command": shown, "exit_code": None}
        self.commands.append(entry)
        argv = ["uv", "run", "--no-sync", "--directory", str(self.api_dir), tool, *args]
        try:
            result = self.runner(
                argv,
                input=stdin,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=ADMIN_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as err:
            raise AdminError(f"{shown}: {type(err).__name__}") from None
        entry["exit_code"] = result.returncode
        if result.returncode != 0:
            said = cs._clip(self.withheld.scrub(stderr_summary(result.stderr or "")))
            raise AdminError(f"{shown} exited {result.returncode}: {said}")
        return result.stdout or ""


def tiny_png() -> bytes:
    """A valid 1x1 grey PNG made here, for the upload the app must refuse. If it were accepted
    it would be a document of the run's second tenant, going through whatever workers run (the
    check then fails and records the document's id)."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\x00\x80"))
        + chunk(b"IEND", b"")
    )


def localhost_url(base: str) -> str | None:
    """The web URL under the `localhost` Host: itself when given so, the same port when given
    as 127.0.0.1; else None."""
    parts = urlparse(base)
    if parts.hostname == "localhost":
        return base
    if parts.hostname != "127.0.0.1":
        return None
    netloc = "localhost" + (f":{parts.port}" if parts.port else "")
    return urlunparse(parts._replace(netloc=netloc))


def _signed_out_path(path: str) -> bool:
    return path.rstrip("/") == "/sign-in"


def ended_outcome(final_path: str, header: dict[str, Any], rows: int) -> tuple[bool, str]:
    """A screen read with an ended session: refused when it went to /sign-in, or when it shows
    the header's "Your session ended." with a Sign in link and no inbox rows."""
    if _signed_out_path(final_path):
        return True, "redirected to /sign-in"
    noted = bool(header.get("ended")) and bool(header.get("sign_in_link"))
    if noted and rows == 0:
        return True, "header says the session ended; no rows"
    what = "header says the session ended" if noted else "no session-ended note in the header"
    return False, f"{what}; {rows} inbox rows; at {final_path}"


def failed_page_outcome(live: dict[str, bool], gone: dict[str, bool]) -> tuple[bool, str]:
    """Follow-up 132's page, opened by the URL signOutAction redirects to when the API can't be
    told: with the session still live it says so and keeps the session and Sign out; signed out,
    the same URL claims nothing (no alert, the form)."""
    ok = (
        live["alert"]
        and live["signed_in"]
        and live["button"]
        and not gone["alert"]
        and gone["form"]
    )
    return ok, (
        f"with the session: alert={live['alert']}, Signed in={live['signed_in']},"
        f" Sign out={live['button']}; signed out: alert={gone['alert']}, form={gone['form']}"
        " (the redirect target only; the API-down path that leads there is not exercised)"
    )


def document_outcome(final_path: str, h1: str, header: dict[str, Any]) -> tuple[bool, str]:
    """A document page read without a live session of its tenant: /sign-in, "Document not
    found", or an error page with the header's session-ended note; never the result view."""
    if _signed_out_path(final_path):
        return True, "redirected to /sign-in"
    if h1 == NOT_FOUND_TITLE:
        return True, "not found"
    if h1 in ERROR_TITLES and header.get("ended"):
        return True, f"error page {h1!r} with the session-ended note"
    return False, f"h1 {h1!r} at {final_path} (the result view, or no session-ended note)"


def image_outcome(
    status: int, content_type: str, location: str, *, need_redirect: bool
) -> tuple[bool, str]:
    """The page-image route without a live session: no PNG; with sign-in required and no
    usable cookie, a redirect to /sign-in."""
    said = f"HTTP {status} {content_type or '-'}"
    if need_redirect:
        ok = 300 <= status < 400 and _signed_out_path(urlparse(location).path)
        return ok, said + (f" -> {urlparse(location).path}" if location else "")
    return not (status == 200 and content_type.startswith("image/")), said


def review_outcome(
    final_path: str, heading: str, sign_in: bool, images: int, *, need_redirect: bool
) -> tuple[bool, str]:
    """Next task after the session ended: with sign-in required and a junk cookie, only a
    redirect to /sign-in; with an ended token, the alert headed "Your session ended" with its
    Sign in button (850). Any other alert (unreachable, 503, a timeout) is no refusal. No task
    image either way."""
    redirected = _signed_out_path(final_path)
    ended = heading == REVIEW_ENDED_TITLE and sign_in
    ok = redirected if need_redirect else (redirected or ended)
    if redirected:
        said = "redirected to /sign-in"
    elif heading:
        said = f"alert {heading!r}, Sign in offered={sign_in}"
    else:
        said = "no alert"
    return ok and images == 0, f"{said}; task images {images}"


# --- in the browser ---------------------------------------------------------------------------

FORM_JS = r"""
() => {
  const field = (id) => {
    const el = document.getElementById(id);
    if (!el) return {present: false};
    const label = document.querySelector('label[for="' + id + '"]');
    return {present: true, type: el.getAttribute('type') || el.tagName.toLowerCase(),
            labelled: !!(label && label.textContent.trim()), empty: el.value === ''};
  };
  const buttons = [...document.querySelectorAll('main button[type=submit]')]
    .filter((b) => b.textContent.trim() === 'Sign in');
  return {workspace: field('workspace'), email: field('email'), password: field('password'),
          submit: buttons.length};
}
"""

# The header's account area (components/account-header.tsx, account-menu.tsx): the menu button
# with the account and the workspace name, or a Sign in link (with "Your session ended.").
HEADER_JS = r"""
() => {
  const header = document.querySelector('header');
  if (!header) return {header: false};
  const own = (el) => [...el.childNodes].filter((n) => n.nodeType === 3)
    .map((n) => n.textContent).join('').trim();
  const button = [...header.querySelectorAll('button[aria-expanded]')]
    .find((b) => (b.textContent || '').includes('Account:'));
  const parts = button ? [...button.querySelectorAll(':scope > span.truncate')] : [];
  return {
    header: true,
    account: parts[0] ? parts[0].textContent.trim() : null,
    workspace: parts[1] ? own(parts[1]) : null,
    sign_in_link: [...header.querySelectorAll('a[href="/sign-in"]')]
      .some((a) => a.textContent.trim() === 'Sign in'),
    ended: (header.textContent || '').includes('Your session ended.'),
  };
}
"""

# An alert's heading as spoken (the "✗ " mark is aria-hidden), or its text without one.
ALERT_HEADING_JS = r"""
(box) => {
  const h = box.querySelector('h2') || box;
  const clone = h.cloneNode(true);
  clone.querySelectorAll('[aria-hidden="true"]').forEach((n) => n.remove());
  return (clone.textContent || '').replace(/\s+/g, ' ').trim();
}
"""

# Password fields with something in them: cleared before any screenshot.
CLEAR_PASSWORDS_JS = r"""
() => {
  let filled = 0;
  for (const el of document.querySelectorAll('input[type=password]')) {
    if (el.value !== '') { filled += 1; el.value = ''; }
  }
  return filled;
}
"""


def _path(page: Page) -> str:
    return urlparse(page.url).path


def _on(path: str) -> Callable[[str], bool]:
    return lambda url: urlparse(url).path.rstrip("/") == path


def _h1(page: Page) -> str:
    h1 = page.locator("h1").first
    return h1.inner_text().strip() if h1.count() else ""


def safe_screenshot(page: Page, screen: cs.Screen, label: str, shots: Path | None) -> None:
    """A screenshot with every password field empty first (none shows a typed password)."""
    if shots is None:
        return
    filled = page.evaluate(CLEAR_PASSWORDS_JS)
    if filled:
        screen.facts.setdefault("password_fields_cleared_before_screenshot", 0)
        screen.facts["password_fields_cleared_before_screenshot"] += filled
    cs.screenshot(page, screen, label, shots)


def session_cookie(context: BrowserContext, withheld: Withheld) -> dict[str, Any] | None:
    """The session cookie, its value registered as a secret."""
    for cookie in context.cookies():
        if cookie["name"] == SESSION_COOKIE:
            if len(cookie["value"]) >= SECRET_MIN:
                withheld.add(cookie["value"])
            return dict(cookie)
    return None


def probe_web(browser: Browser, base: str) -> str | None:
    """Why the web app can't be used, or None: checked before any account is made."""
    context = cs.new_context(browser, "light")
    try:
        page = context.new_page()
        response = page.goto(
            urljoin(base, "/sign-in"), wait_until="load", timeout=cs.NAV_TIMEOUT_MS
        )
    except PlaywrightError as err:
        return f"the web app is not reachable at {base}: {cs._error_text(err)}"
    finally:
        context.close()
    if response is not None and response.status >= 500:
        return f"the web app answered HTTP {response.status} for /sign-in"
    return None


def document_id(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]


def image_path(doc_path: str) -> str:
    """The review screen's page-image route for a document's first page."""
    return f"/review/page-image/{document_id(doc_path)}/1"


def pages_to_probe() -> list[str]:
    """The app's screens that read the tenant's data (not /sign-in)."""
    return [p for p in cs.APP_SCREENS if p != "/sign-in"]


def junk_cookie(base: str, value: str) -> dict[str, Any]:
    return {"name": SESSION_COOKIE, "value": value, "url": base}


class SignInRun:
    def __init__(
        self,
        run_id: str,
        args: argparse.Namespace,
        admin: Admin,
        withheld: Withheld,
    ) -> None:
        self.args = args
        self.admin = admin
        self.withheld = withheld
        self.plan = plan_accounts(run_id, args.first_tenant)
        self.accounts: dict[str, Account] = {}
        self.second_tenant: str | None = None
        self.require_seen: bool | None = None
        self.first_documents: list[str] = []
        self.notes: list[str] = []
        self.gaps: list[str] = []
        self.uploaded_by_mistake: dict[str, str] | None = None
        self.first_cookies: list[dict[str, Any]] = []
        self._cleaned = False

    # -- accounts ------------------------------------------------------------------------------

    def prepare(self) -> None:
        """The second tenant and both accounts. Each account is marked attempted before its CLI
        call, so `cleanup` disables it even when the call failed part way."""
        plan = self.plan
        out = self.admin.run(
            "intake-tenants",
            ["create", "--name", plan.second_tenant_name, "--slug", plan.second_tenant_slug],
        )
        self.second_tenant = parse_tenant_id(out)
        first = str(plan.first_tenant)
        for account in (
            Account(
                "first",
                first,
                "local-dev" if plan.first_tenant == LOCAL_DEV_TENANT_ID else "given",
                LOCAL_DEV_NAME if plan.first_tenant == LOCAL_DEV_TENANT_ID else None,
                plan.first_email,
                self.withheld.add(new_password()),
            ),
            Account(
                "second",
                self.second_tenant,
                "made for this run",
                plan.second_tenant_name,
                plan.second_email,
                self.withheld.add(new_password()),
            ),
        ):
            self.accounts[account.role] = account
            account.attempted = True
            self.admin.run(
                "intake-users",
                ["create", "--tenant", account.tenant_id, "--email", account.email],
                stdin=account.password + "\n",
            )
            account.created = True

    def cleanup(self) -> None:
        """Disable every account it tried to make (its sessions are revoked with it); "no such
        account" is fine (the create never landed). Runs once."""
        if self._cleaned:
            return
        self._cleaned = True
        for account in self.accounts.values():
            if not account.attempted:
                continue
            try:
                self.admin.run(
                    "intake-users",
                    ["disable", "--tenant", account.tenant_id, "--email", account.email],
                )
                account.at_end = "disabled"
            except AdminError as err:
                if "no such account" in str(err):
                    account.at_end = "absent"
                else:
                    account.at_end = "not disabled"
                    self.notes.append(f"the {account.role} account was not disabled: {err}")
        if self.second_tenant:
            self.notes.append(
                f"tenant {self.second_tenant} ({self.plan.second_tenant_slug}) stays:"
                " intake-tenants has no delete; its account is disabled"
            )

    def block(self) -> dict[str, Any]:
        """The record's `sign_in` block: labels and outcomes, never a credential."""
        return {
            "mode": "accounts",
            "writes": WRITES + (OWN_TENANT_WRITES if self.args.allow_writes else ""),
            "web_requires_sign_in_declared": bool(self.args.web_requires_sign_in),
            "web_requires_sign_in_seen": self.require_seen,
            "ended_session": ENDED_SESSION,
            "rows": rows_block(bool(self.args.web_requires_sign_in)),
            "accounts": [a.as_dict() for a in self.accounts.values()],
            "second_tenant": {
                "id": self.second_tenant,
                "name": self.plan.second_tenant_name,
                "slug": self.plan.second_tenant_slug,
            },
            "first_tenant_documents_tried": len(self.first_documents),
            "uploaded_by_mistake": self.uploaded_by_mistake,
            "gaps_seen": self.gaps,
            "admin_commands": self.admin.commands,
            "credentials": "passwords generated in this process, sent on stdin to intake-users"
            " and typed into the form; tokens only copied between browser contexts; none"
            " printed or recorded",
            "notes": self.notes,
        }

    # -- browser helpers -----------------------------------------------------------------------

    def _context(self, browser: Browser, cookies: Iterable[dict[str, Any]] = ()) -> BrowserContext:
        context = cs.new_context(browser, "light")
        cookies = list(cookies)
        if cookies:
            context.add_cookies(cookies)  # type: ignore[arg-type]
        return context

    def _goto(self, page: Page, base: str, path: str) -> Any:
        response = page.goto(urljoin(base, path), wait_until="load", timeout=cs.NAV_TIMEOUT_MS)
        cs._settle(page)
        return response

    def fill_and_submit(self, page: Page, account: Account, password: str) -> None:
        page.fill("#workspace", account.tenant_id)
        page.fill("#email", account.email)
        page.fill("#password", password)
        page.locator("main button[type=submit]", has_text="Sign in").first.click()

    def sign_in(
        self, page: Page, base: str, screen: cs.Screen, account: Account, *, open_form: bool = True
    ) -> bool:
        """Signs in through the form (opening /sign-in first unless `open_form` is False);
        True when it landed on /documents. The new session's token is registered as a secret."""
        name = f"sign-in form ({account.role} account)"
        if open_form:
            try:
                response = self._goto(page, base, "/sign-in")
            except PlaywrightError as err:
                screen.add(name, False, cs._error_text(err))
                return False
            status = response.status if response else None
            if status is not None and status >= 400:
                screen.add(name, False, f"HTTP {status}")
                return False
        form = page.evaluate(FORM_JS)
        fields_ok = all(
            form[k]["present"] and form[k]["labelled"] for k in ("workspace", "email", "password")
        )
        typed = form["password"].get("type") == "password"
        screen.add(
            name,
            fields_ok and typed and form["submit"] == 1,
            f"workspace, email, password labelled={fields_ok}, password masked={typed},"
            f" Sign in buttons={form['submit']}",
        )
        if not fields_ok or form["submit"] != 1:
            return False
        self.fill_and_submit(page, account, account.password)
        landed = f"signs in and lands on /documents ({account.role} account)"
        try:
            page.wait_for_url(_on("/documents"), timeout=FORM_TIMEOUT_MS)
        except PlaywrightTimeout:
            page.evaluate(CLEAR_PASSWORDS_JS)
            alert = page.locator("#sign-in-error")
            said = alert.inner_text() if alert.count() else "no message"
            screen.add(landed, False, f"still on {_path(page)}: {said}")
            return False
        cs._settle(page)
        session_cookie(page.context, self.withheld)
        screen.add(landed, True, _path(page))
        return True

    def header_check(self, account: Account) -> Callable[[Page, cs.Screen], None]:
        """The header names the account and its workspace (follow-ups 108, 298)."""

        def check(page: Page, screen: cs.Screen) -> None:
            seen = page.evaluate(HEADER_JS)
            want_name = account.tenant_name
            account_ok = seen.get("account") == account.email
            name_ok = bool(seen.get("workspace")) and (
                want_name is None or seen.get("workspace") == want_name
            )
            screen.add(
                "header shows the account and workspace",
                account_ok and name_ok,
                f"account {seen.get('account')!r} (want {account.email!r}), workspace"
                f" {seen.get('workspace')!r}"
                + (f" (want {want_name!r})" if want_name else " (any name)"),
            )

        return check

    def _sign_out_here(self, page: Page, base: str) -> tuple[bool, bool]:
        """Sign out from /sign-in in this page's context: (the signed-out note shown, the
        cookie gone)."""
        self._goto(page, base, "/sign-in")
        page.locator("section[aria-labelledby=signed-in]").get_by_role(
            "button", name="Sign out"
        ).click()
        try:
            page.wait_for_url(_on("/sign-in"), timeout=FORM_TIMEOUT_MS)
            page.get_by_text(SIGNED_OUT_TEXT).wait_for(timeout=FORM_TIMEOUT_MS)
            said = True
        except PlaywrightTimeout:
            said = False
        return said, session_cookie(page.context, self.withheld) is None

    # -- the cases -----------------------------------------------------------------------------

    def first_sign_in(self, browser: Browser, base: str, shots: Path | None) -> cs.Screen:
        """Signs the first account in; on success keeps its cookies for the app's screens and
        the first tenant's document links (up to --max-documents) for the probes."""
        account = self.accounts["first"]
        screen = cs.Screen("/sign-in (first account)", urljoin(base, "/sign-in"), BUILD)
        context = self._context(browser)
        try:
            page = context.new_page()
            cs.Watch(page, screen)
            if not self.sign_in(page, base, screen, account):
                return screen
            cookie = session_cookie(context, self.withheld)
            screen.add(
                "session cookie is HttpOnly",
                bool(cookie and cookie.get("httpOnly")),
                "set, HttpOnly" if cookie and cookie.get("httpOnly") else f"cookie={bool(cookie)}",
            )
            cs.guarded(screen, "header", self.header_check(account), page, screen)
            # The form lands on /documents by a client navigation that is still streaming the
            # inbox: open it as a page load, as the app pass does, before reading its links.
            self._goto(page, base, "/documents")
            self.first_documents = cs.document_links(page, self.args.max_documents)
            self._goto(page, base, "/sign-in")
            details = page.locator("section[aria-labelledby=signed-in]")
            text = details.inner_text() if details.count() else ""
            screen.add(
                "/sign-in shows the session",
                account.email in text and account.tenant_id in text,
                "email and workspace ID shown" if text else "no Signed in section",
            )
            safe_screenshot(page, screen, "signed-in", shots)
            if cookie:
                self.first_cookies = context.cookies()  # type: ignore[assignment]
        except PlaywrightError as err:
            screen.add("checks completed", False, cs._error_text(err))
        finally:
            context.close()
        return screen

    def wrong_password(self, browser: Browser, base: str, shots: Path | None) -> cs.Screen:
        account = self.accounts["first"]
        screen = cs.Screen("/sign-in (wrong password)", urljoin(base, "/sign-in"), BUILD)
        context = self._context(browser)
        try:
            page = context.new_page()
            cs.Watch(page, screen)
            if not cs.open_screen(page, screen):
                return screen
            wrong = self.withheld.add(new_password())
            self.fill_and_submit(page, account, wrong)
            alert = page.locator("#sign-in-error")
            try:
                alert.wait_for(state="visible", timeout=FORM_TIMEOUT_MS)
                said = alert.inner_text().strip()
            except PlaywrightTimeout:
                said = ""
            screen.add(
                "a wrong password shows the error",
                said == WRONG_SIGN_IN_TEXT and _signed_out_path(_path(page)),
                f"{said or 'no error shown'} (at {_path(page)})",
            )
            cookie = session_cookie(context, self.withheld)
            screen.add(
                "no session after a wrong password", cookie is None, f"cookie={bool(cookie)}"
            )
            emptied = page.evaluate(
                "() => [...document.querySelectorAll('input[type=password]')]"
                ".every((el) => el.value === '')"
            )
            screen.add("the password field is emptied", bool(emptied), f"empty={emptied}")
            safe_screenshot(page, screen, "wrong-password", shots)
        except PlaywrightError as err:
            screen.add("checks completed", False, cs._error_text(err))
        finally:
            context.close()
        return screen

    def second_tenant_cases(
        self, browser: Browser, base: str, shots: Path | None, setting: cs.Screen
    ) -> list[cs.Screen]:
        """Cross-tenant reads, sign-out, and what the second account's ended session can do."""
        account = self.accounts["second"]
        second = cs.Screen("/documents (second account)", urljoin(base, "/sign-in"), BUILD)
        cross = cs.Screen("/documents/<first tenant's> (cross-tenant)", base, BUILD)
        screens = [second, cross]
        main = self._context(browser)
        try:
            page = main.new_page()
            cs.Watch(page, second)
            if not self.sign_in(page, base, second, account):
                cross.add("cross-tenant", None, "the second account did not sign in")
                return screens
            cs.guarded(second, "header", self.header_check(account), page, second)
            cs.guarded(cross, "cross-tenant", self._cross_tenant, main, base, page, cross)
            cookie = session_cookie(main, self.withheld)
            if cookie is None:
                second.add("session cookie", False, "no session cookie after signing in")
                return screens
            # Pages opened with the live session, used once it has ended.
            review = main.new_page()
            self._goto(review, base, "/review")
            inbox = main.new_page()
            self._goto(inbox, base, "/documents")

            screens.append(self._sign_out(browser, base, cookie, main, shots))
            refused = cs.Screen("/review (ended session)", urljoin(base, "/review"), BUILD)
            screens.append(refused)
            cs.guarded(
                refused,
                "a review action refuses (ended session)",
                self._review_refuses,
                review,
                refused,
                "ended session",
                False,
            )
            if self.args.web_requires_sign_in:
                again = cs.Screen("/documents (sign in again)", urljoin(base, "/documents"), BUILD)
                screens.append(again)
                cs.guarded(
                    again, "sign in again", self._sign_in_again, main, inbox, again, account, shots
                )
            else:
                setting.add(
                    "a refused upload offers Sign in",
                    None,
                    "run only with --web-requires-sign-in (an upload the app wrongly accepted"
                    " would go through the running workers)",
                )
        except PlaywrightError as err:
            second.add("checks completed", False, cs._error_text(err))
        finally:
            main.close()
        return screens

    def _cross_tenant(
        self, context: BrowserContext, base: str, page: Page, screen: cs.Screen
    ) -> None:
        """Signed in to the second tenant: the first tenant's documents are not in its inbox and
        their pages are "Document not found". With none to try, the screen is not checked
        (exit 3), never a pass."""
        theirs = self.first_documents
        if not theirs:
            screen.add(
                "first tenant's documents not found",
                None,
                "the first tenant's inbox had no documents on its first page: upload one, or"
                " pass --first-tenant",
            )
            return
        listed = set(cs.document_links(page, 200))
        shown = [p for p in theirs if p in listed]
        screen.add(
            "first tenant's documents not in this inbox",
            not shown,
            f"{len(shown)} of {len(theirs)} listed",
        )
        probe = context.new_page()  # no Watch: a 404 page is the expected answer here
        try:
            seen: list[str] = []
            ok = True
            for path in theirs:
                response = self._goto(probe, base, path)
                title = _h1(probe)
                status = response.status if response else None
                ok = ok and title == NOT_FOUND_TITLE
                seen.append(f"HTTP {status} {title or 'no h1'}")
            screen.add(
                "first tenant's documents not found", ok, f"{len(theirs)} pages: " + cs._list(seen)
            )
        finally:
            probe.close()

    def _sign_out(
        self,
        browser: Browser,
        base: str,
        cookie: dict[str, Any],
        holder: BrowserContext,
        shots: Path | None,
    ) -> cs.Screen:
        """Sign-out in a copy of the session (so `holder` keeps the ended token), then the
        token refused (narrows 132)."""
        account = self.accounts["second"]
        screen = cs.Screen("/sign-in (sign out)", urljoin(base, "/sign-in"), BUILD)
        context = self._context(browser, [cookie])
        try:
            page = context.new_page()
            cs.Watch(page, screen)
            if not cs.open_screen(page, screen):
                return screen
            details = page.locator("section[aria-labelledby=signed-in]")
            text = details.inner_text() if details.count() else ""
            screen.add("/sign-in shows the session", account.email in text, "Signed in section")
            failed_live, why_live = self._failed_page(page, base)  # an error here skips nothing
            said, gone = self._sign_out_here(page, base)
            screen.add(
                "sign out forgets the cookie",
                said and gone,
                f"'{SIGNED_OUT_TEXT}' shown={said}, cookie gone={gone}",
            )
            safe_screenshot(page, screen, "signed-out", shots)
            check = holder.new_page()
            try:
                self._goto(check, base, "/sign-in")
                form = check.locator("#password").count() == 1
                still = check.locator("section[aria-labelledby=signed-in]").count() > 0
                header = check.evaluate(HEADER_JS)
                screen.add(
                    "the signed-out token is refused",
                    form and not still and bool(header.get("ended")),
                    f"form shown={form}, Signed in shown={still},"
                    f" header says ended={header.get('ended')}",
                )
            finally:
                check.close()
            failed_gone, why_gone = self._failed_page(page, base)
            if failed_live is None or failed_gone is None:
                screen.add(FAILED_PAGE_CHECK, False, f"not read: {why_live or why_gone}")
            else:
                screen.add(FAILED_PAGE_CHECK, *failed_page_outcome(failed_live, failed_gone))
            screen.add(
                "sign-out failed state",
                None,
                "a real failure needs the API stopped between page and click; not reachable by"
                f" this tool (its page is checked by its URL: {FAILED_PAGE_CHECK!r})",
            )
        except PlaywrightError as err:
            screen.add("checks completed", False, cs._error_text(err))
        finally:
            context.close()
        return screen

    def _failed_page(self, page: Page, base: str) -> tuple[dict[str, bool] | None, str]:
        """`/sign-in?signed-out=failed` opened directly (a GET: no sign-out is sent). An error
        is returned, not raised, so it can't keep the sign-out checks around it from running."""
        try:
            self._goto(page, base, SIGN_OUT_FAILED_PATH)
            return page.evaluate(FAILED_PAGE_JS, SIGN_OUT_FAILED_TEXT), ""
        except (PlaywrightError, *cs.SHAPE_ERRORS) as err:
            return None, cs._error_text(err)

    def _review_refuses(self, page: Page, screen: cs.Screen, why: str, need_redirect: bool) -> None:
        """Next task on a page loaded signed in, after the session ended or its cookie turned
        to junk (`review_outcome`)."""
        name = f"a review action refuses ({why})"
        button = page.locator("main").get_by_role("button", name=re.compile(r"^Next task"))
        if button.count() == 0:
            screen.add(name, False, f"no Next task button at {_path(page)}")
            return
        button.first.click()
        deadline = time.monotonic() + 15
        heading = ""
        sign_in = False
        while time.monotonic() < deadline:
            if _signed_out_path(_path(page)):
                break
            box = page.locator("main [role=alert]")
            if box.count() > 0:
                heading = box.first.evaluate(ALERT_HEADING_JS)
                sign_in = box.first.get_by_role("button", name=re.compile(r"^Sign in")).count() > 0
                break
            page.wait_for_timeout(250)
        redirected = _signed_out_path(_path(page))
        images = 0 if redirected else page.locator("main img").count()
        ok, said = review_outcome(
            _path(page), heading, sign_in, images, need_redirect=need_redirect
        )
        screen.add(name, ok, said)

    def _sign_in_again(
        self,
        context: BrowserContext,
        page: Page,
        screen: cs.Screen,
        account: Account,
        shots: Path | None,
    ) -> None:
        """A refused upload offers Sign in, which forgets the cookie and opens the form with
        its note; signing in again keeps the row, retryable (320, 334). An upload the app
        accepts by mistake fails the check, with its document id and tenant recorded."""
        page.locator("input[type=file]").first.set_input_files(
            {"name": UPLOAD_NAME, "mimeType": "image/png", "buffer": tiny_png()}
        )
        row = page.locator("table:has(caption:text('Uploads from this page')) tbody tr").filter(
            has_text=UPLOAD_NAME
        )
        button = row.get_by_role("button", name=re.compile(r"^Sign in"))
        opened = row.locator("a[href^='/documents/']")
        offered = False
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if button.count() and button.first.is_visible():
                offered = True
                break
            if opened.count():
                href = opened.first.get_attribute("href") or ""
                self.uploaded_by_mistake = {
                    "document_id": document_id(href),
                    "tenant_id": account.tenant_id,
                    "tenant": "the run's second tenant",
                }
                screen.add(
                    "a refused upload offers Sign in",
                    False,
                    f"the upload was accepted: document {document_id(href)} in tenant"
                    f" {account.tenant_id}",
                )
                return
            page.wait_for_timeout(250)
        screen.add(
            "a refused upload offers Sign in",
            offered,
            "Sign in button in the upload row" if offered else "no Sign in button within 30 s",
        )
        if not offered:
            return
        button.first.click()
        try:
            page.wait_for_url(_on("/sign-in"), timeout=FORM_TIMEOUT_MS)
            page.get_by_text(re.compile(SESSION_ENDED_NOTE)).wait_for(timeout=FORM_TIMEOUT_MS)
            noted = True
        except PlaywrightTimeout:
            noted = False
        gone = session_cookie(context, self.withheld) is None
        screen.add(
            "Sign in forgets the refused cookie and says why",
            noted and gone,
            f"note shown={noted}, cookie gone={gone}, at {_path(page)}",
        )
        safe_screenshot(page, screen, "session-ended", shots)
        if not noted:
            return
        if not self.sign_in(page, "", screen, account, open_form=False):
            return
        kept = row.count() > 0
        retry = False
        if kept:
            # The inbox claims the row for the signed-in account in an effect after the page
            # renders (`uploadStore.claim`), so the Retry button comes a moment after landing.
            try:
                row.first.get_by_role("button", name=re.compile(r"^Retry")).wait_for(
                    timeout=FORM_TIMEOUT_MS
                )
                retry = True
            except PlaywrightTimeout:
                retry = False
        screen.add(
            "the upload row is kept for the same account",
            kept and retry,
            f"row kept={kept}, Retry offered={retry} (not pressed)",
        )

    def ended_first_session(self, browser: Browser, base: str) -> cs.Screen:
        """The first account (whose tenant holds documents) signed in again in a fresh context
        and signed out; its ended token then probed on every screen, the first tenant's
        document pages and their page images (narrows 114)."""
        account = self.accounts["first"]
        screen = cs.Screen("every page (first account, ended session)", base, BUILD)
        signer = self._context(browser)
        try:
            page = signer.new_page()
            if not self.sign_in(page, base, screen, account):
                return screen
            cookie = session_cookie(signer, self.withheld)
            if cookie is None:
                screen.add("session cookie", False, "no session cookie after signing in")
                return screen
            said, gone = self._sign_out_here(page, base)
            screen.add(
                "sign out forgets the cookie (first account)",
                said and gone,
                f"'{SIGNED_OUT_TEXT}' shown={said}, cookie gone={gone}",
            )
        except PlaywrightError as err:
            screen.add("checks completed", False, cs._error_text(err))
            return screen
        finally:
            signer.close()
        probe = self._context(browser, [cookie])
        try:
            self._probe_ended(probe, base, screen)
        except PlaywrightError as err:
            screen.add("checks completed", False, cs._error_text(err))
        finally:
            probe.close()
        return screen

    def _probe_ended(self, context: BrowserContext, base: str, screen: cs.Screen) -> None:
        page = context.new_page()  # no Watch: the error pages are the expected answer
        results: list[str] = []
        ok = True
        for path in pages_to_probe():
            self._goto(page, base, path)
            header = {} if _signed_out_path(_path(page)) else page.evaluate(HEADER_JS)
            passed, said = ended_outcome(_path(page), header, page.locator(cs.INBOX_ROWS).count())
            if path == "/review" and not _signed_out_path(_path(page)):
                task = (
                    page.locator("main img").count()
                    + page.get_by_role("button", name=re.compile(r"^Approve")).count()
                )
                passed = passed and task == 0
                said += f"; task shown={task > 0}"
            ok = ok and passed
            results.append(f"{path}: {said}")
        screen.add("no screen shows data with an ended session", ok, cs._list(results, 10))
        if not self.first_documents:
            screen.add(
                "no document with an ended session",
                False,
                "the first tenant has no documents to probe: upload one, or pass --first-tenant",
            )
            return
        docs: list[str] = []
        docs_ok = True
        for path in self.first_documents:
            self._goto(page, base, path)
            header = {} if _signed_out_path(_path(page)) else page.evaluate(HEADER_JS)
            passed, said = document_outcome(_path(page), _h1(page), header)
            docs_ok = docs_ok and passed
            docs.append(said)
            if "Can\u2019t reach the Intake API" in said:
                gap = "an ended session's document page says 'Can\u2019t reach the Intake API'"
                if gap not in self.gaps:
                    self.gaps.append(gap)
        screen.add("no document with an ended session", docs_ok, cs._list(docs))
        self._probe_images(context, base, screen, need_redirect=False)

    def _probe_images(
        self, context: BrowserContext, base: str, screen: cs.Screen, *, need_redirect: bool
    ) -> None:
        seen: list[str] = []
        ok = True
        for path in self.first_documents:
            response = context.request.get(urljoin(base, image_path(path)), max_redirects=0)
            try:
                passed, said = image_outcome(
                    response.status,
                    response.headers.get("content-type", ""),
                    response.headers.get("location", ""),
                    need_redirect=need_redirect,
                )
            finally:
                response.dispose()
            ok = ok and passed
            seen.append(said)
        if seen:
            label = "redirects to /sign-in" if need_redirect else "serves no page image"
            screen.add(f"the page-image route {label}", ok, cs._list(seen))

    def required_mode(self, browser: Browser, base: str, screen: cs.Screen) -> None:
        """The setting checked against the flag; with sign-in required, no cookie and a junk
        cookie on every screen, the first tenant's document pages and their page images
        (narrows 114)."""
        declared = bool(self.args.web_requires_sign_in)
        bare = self._context(browser)
        try:
            page = bare.new_page()
            self._goto(page, base, "/documents")
            self.require_seen = _signed_out_path(_path(page))
        finally:
            bare.close()
        screen.add(
            "web server's sign-in setting matches the flag",
            self.require_seen == declared,
            f"declared {'on' if declared else 'off'}, seen"
            f" {'on' if self.require_seen else 'off'} (/documents without a cookie)",
        )
        if not declared:
            screen.add(
                "no cookie and a junk cookie redirect every page",
                None,
                "needs the web server started with INTAKE_WEB_REQUIRE_SIGN_IN=1 and"
                " --web-requires-sign-in",
            )
            return
        targets = pages_to_probe() + self.first_documents
        for label, value in (("no cookie", None), ("a junk cookie", JUNK_COOKIE)):
            context = self._context(browser, [] if value is None else [junk_cookie(base, value)])
            try:
                page = context.new_page()
                stayed: list[str] = []
                for path in targets:
                    page.goto(urljoin(base, path), wait_until="load", timeout=cs.NAV_TIMEOUT_MS)
                    if not _signed_out_path(_path(page)):
                        stayed.append(f"{path} -> {_path(page)}")
                screen.add(
                    f"{label} redirects every page to /sign-in",
                    not stayed,
                    cs._list(stayed) if stayed else f"{len(targets)} pages",
                )
                self._probe_images(context, base, screen, need_redirect=True)
            finally:
                context.close()

    def junk_review_action(self, browser: Browser, base: str) -> cs.Screen:
        """A review page loaded signed in whose cookie turns to junk: Next task must end on
        /sign-in (only with sign-in required: otherwise a junk cookie falls back to the dev
        tenant by design)."""
        screen = cs.Screen("/review (junk cookie)", urljoin(base, "/review"), BUILD)
        account = self.accounts["second"]
        context = self._context(browser)
        try:
            page = context.new_page()
            if not self.sign_in(page, base, screen, account):
                return screen
            self._goto(page, base, "/review")
            cookie = session_cookie(context, self.withheld)
            if cookie is None:
                screen.add("session cookie", False, "no session cookie after signing in")
                return screen
            context.add_cookies([{**cookie, "value": JUNK_COOKIE}])  # type: ignore[list-item]
            self._review_refuses(page, screen, "junk cookie", True)
        except PlaywrightError as err:
            screen.add("checks completed", False, cs._error_text(err))
        finally:
            context.close()
        return screen

    def localhost_host(self, browser: Browser, base: str, screen: cs.Screen) -> None:
        """Without sign-in required and with no cookie, the local-dev tenant is served under
        the `localhost` Host (narrows 132): /documents renders, signed out, and holds the first
        tenant's documents when that tenant is local-dev."""
        target = localhost_url(base)
        name = "dev tenant served under the localhost Host"
        if target is None:
            screen.add(name, None, "--web-url is neither 127.0.0.1 nor localhost")
            return
        context = self._context(browser)
        try:
            page = context.new_page()
            try:
                response = self._goto(page, target, "/documents")
            except PlaywrightError as err:
                screen.add(name, False, f"localhost not reachable: {cs._error_text(err)}")
                return
            status = response.status if response else None
            header = page.evaluate(HEADER_JS)
            title = _h1(page)
            rendered = (
                status is not None
                and status < 400
                and _path(page).rstrip("/") == "/documents"
                and title not in ERROR_TITLES
                and bool(header.get("sign_in_link"))
            )
            said = f"HTTP {status} at {_path(page)}, h1 {title!r}, signed out"
            first = self.accounts.get("first")
            if first is not None and first.tenant_label == "local-dev" and self.first_documents:
                listed = set(cs.document_links(page, 200))
                held = all(p in listed for p in self.first_documents)
                said += f", the dev tenant's documents listed={held}"
                rendered = rendered and held
            screen.add(name, rendered, f"{said} ({target})")
        finally:
            context.close()

    def own_tenant_writes(
        self,
        browser: Browser,
        base: str,
        screen: cs.Screen,
        write_timeout: float,
        shots: Path | None = None,
    ) -> None:
        """--allow-writes with --sign-in (follow-up 95): the upload and the superseded flow on
        `screen` (the interaction screen), in the tenant made for this run, signed in afresh as
        its account (the second-tenant cases ended its first session). The tenant has no other
        document, so the run's upload is its only review task and /review/next can hand out
        only that one; the flow's own-document guard is unchanged. The upload goes through the
        running workers for that tenant, and so does its reprocessed generation, whose review
        task is then claimed for the outlines check (follow-up 299). Recorded: the tenant's slug
        (`facts.write_tenant`)."""
        screen.facts["write_tenant"] = self.plan.second_tenant_slug
        account = self.accounts.get("second")
        if account is None or not account.created:
            screen.add(OWN_TENANT_CHECK, False, "the run's own account was not made")
            for name in cs.WRITE_CHECKS:
                cs._ensure(screen, name, "not signed in to the run's own tenant")
            return
        context = self._context(browser)
        try:
            scratch = cs.Screen("/sign-in (own tenant)", urljoin(base, "/sign-in"), BUILD)
            page = context.new_page()
            cs.Watch(page, scratch)
            try:
                signed_in = self.sign_in(page, base, scratch, account)
            except PlaywrightError as err:
                signed_in = False
                scratch.add("sign-in", False, cs._error_text(err))
            finally:
                with contextlib.suppress(PlaywrightError):
                    page.close()
            cs._copy_errors(scratch, screen)
            failed = [f"{c.name}: {c.detail}" for c in scratch.checks if c.status == "fail"]
            screen.add(
                OWN_TENANT_CHECK,
                signed_in,
                f"the second account, tenant {self.plan.second_tenant_slug}"
                if signed_in
                else "; ".join(failed) or "did not land on /documents",
            )
            if not signed_in:
                for name in cs.WRITE_CHECKS:
                    cs._ensure(screen, name, "not signed in to the run's own tenant")
                return
            cs.run_write_checks(
                context, base, screen, True, write_timeout, own_tenant=True, shots=shots
            )
        finally:
            context.close()

    def run(self, browser: Browser, base: str, shots: Path | None) -> list[cs.Screen]:
        """Every case after the first sign-in (whose screens the caller already holds). A case
        this run can't reach is a skip inside a screen with real checks, so it never makes the
        run "not checked" (exit 3) by itself."""
        wrong = self.wrong_password(browser, base, shots)
        wrong.add(
            "sign-in with the API down",
            None,
            "needs the API stopped while the web app runs; not reachable by this tool",
        )
        setting = cs.Screen("every page (web sign-in setting)", base, BUILD)
        screens = [wrong, *self.second_tenant_cases(browser, base, shots, setting)]
        screens.append(self.ended_first_session(browser, base))
        cs.guarded(setting, "web sign-in setting", self.required_mode, browser, base, setting)
        screens.append(setting)
        if self.args.web_requires_sign_in:
            screens.append(self.junk_review_action(browser, base))
            setting.add(
                "dev tenant served under the localhost Host",
                None,
                "sign-in is required on this web server",
            )
        else:
            setting.add(
                "a review action refuses (junk cookie)",
                None,
                "without INTAKE_WEB_REQUIRE_SIGN_IN=1 a junk cookie falls back to the dev"
                " tenant by design",
            )
            cs.guarded(
                setting,
                "dev tenant served under the localhost Host",
                self.localhost_host,
                browser,
                base,
                setting,
            )
        return screens


def leak_screen(withheld: Withheld, screens: list[cs.Screen]) -> cs.Screen | None:
    """A failing screen when any secret reached a result: one scrubbed on its way in (`hits`),
    or one still in a screen's results. The record must never need the redaction."""
    found = withheld.hits + withheld.count_in(
        json.dumps([s.as_dict() for s in screens], ensure_ascii=False)
    )
    if not found:
        return None
    screen = cs.Screen("record (no secret)", "", BUILD)
    screen.add("no secret in the results", False, f"{found} withheld before writing")
    return screen
