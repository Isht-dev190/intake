"""Browser smoke of every screen of apps/web, in the locally installed Chrome (headless).

Not an accessibility audit: the checks are cheap heuristics (README.md lists them and what they
miss). For each screen it records the HTTP status, console errors, page errors, failed requests
and 4xx/5xx responses, takes a full-page screenshot in light and dark mode, and runs keyboard and
markup checks, and on the app's screens those of a11y_checks.py (Tab past the header, ARIA,
reflow at 375 px and at 200% zoom, text contrast); then it runs the interactions the follow-ups
ask for (inbox j/k, Enter and /, Ctrl+K with its focus return and one navigation command, g u,
g r, ?, the theme switch, the upload zone, the home page's review queue line, the provider pause
line against the API's /healthz/ready, the accuracy panel against its GET /runs/evals (only with
--api-url), a hidden tab's polling (simulated), the review image and its outlines, and a
superseded review task; on the showcase its keys). It writes one record,
`docs/runs/browser-check-*.json`.

It never starts the API or the web app, never downloads a browser (Playwright drives Chrome
through `channel="chrome"`), and writes nothing to the app unless `--allow-writes` is given
(then: one CORD v2 dev PNG upload whose bytes match the committed sha256 list, one
review-task claim as the reviewer name `browser-check`, and, only if that upload reached review,
one reprocess of the run's own upload, never any other document, which closes its task as
superseded; the Approve pressed after it is refused by the API. With workers running the
reprocess re-extracts the upload, one model call, and a clean result can be accepted and
delivered to the tenant's webhooks or Sheets; with --sign-in too, the run waits for that
reprocessed generation to reach review and claims its task for the outlines check, follow-up
299). It types no credential unless
`--sign-in` is given: then it writes one tenant, two accounts and their sessions to the database
the API uses (with the operator CLIs; passwords generated in-process, never printed or
recorded; the accounts disabled at the end, the tenant left), reads the app's screens signed in
and runs the sign-in checks (`sign_in.py`).

Exit code: 0 when every screen was checked and passed; 1 when any screen has a console error, a
page error, a 5xx response or a failed check; 2 on a setup error (Chrome missing, bad arguments,
the web app not reachable at the first navigation: no record) or when the run itself broke (a
partial record with `error`); 3 when nothing failed but a screen was not checked (a sign-in
redirect, or only skipped checks).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import importlib.util
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urljoin, urlparse
from uuid import UUID

import a11y_checks as a11y
from playwright.sync_api import Browser, BrowserContext, Page, Request, sync_playwright
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

# `sign_in.py` imports this module by name; run as a script, this module is `__main__`, so it is
# registered under its own name too (one copy of its classes, not two).
sys.modules.setdefault("check_screens", sys.modules[__name__])

TOOL_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOL_DIR.parents[1]
DEFAULT_RECORD_DIR = REPO_ROOT / "docs" / "runs"
DEFAULT_SCREENSHOT_DIR = TOOL_DIR / "screenshots"  # gitignored (root .gitignore)
CORD_HASHES = REPO_ROOT / "evals" / "data" / "cord-v2" / "images-sha256.json"
CORD_RAW = REPO_ROOT / "evals" / "data" / "cord-v2" / "raw"

LABEL = "browser smoke, not an accessibility audit"
# 2: dirty split into dirty_tracked and untracked counts (follow-up 523). 3: the shared
# `intake_evals.tree_state` rule (a record is a recorder-named file directly in docs/runs/ or
# docs/incidents/), `untracked_run_records` renamed `untracked_records` (follow-up 612).
# 4: the sign-in mode (`--sign-in`): a `sign_in` block (null when off) and screens of build
# `sign-in`, which a version 3 reader would count as app screens; version 3's fields unchanged.
# 5: a screen of build `showcase-interaction` (the showcase's keys, follow-up 561) and `api_url`
# (the API whose /healthz/ready the provider check reads); version 4's fields unchanged.
# 6: `web_build` (`next dev`, a production build, mixed or unknown, from the app screens' script
# paths; follow-up 382), each screen's `facts.web_build`, and `tool_fault: true` on a check that
# failed on an unexpected page shape or a fault in this tool (absent otherwise); version 5's
# fields unchanged.
# 7: follow-up 115's checks on each app screen (a11y_checks.py: Tab past the header with
# `facts.tab_walk`, ARIA with `facts.live_regions` and `facts.named_controls`, reflow with
# `facts.reflow`, text contrast with `facts.contrast`), the accuracy panel check on the
# interaction screen (`facts.accuracy_panel`), and `api_url_given`; version 6's fields unchanged.
# 8: `facts.focus_indicators`, the indicator kind per stop of the 8-stop check (beside
# `facts.focus_order`), which now judges by the Tab walk's rule; with --sign-in and
# --allow-writes, the interaction screen's write checks come from the run's own tenant, named
# in `facts.write_tenant` (its slug), after a check "writes: signed in to the run's own
# tenant"; version 7's fields unchanged.
# 9: a check "review outlines drawn (run's own CORD upload)" on the interaction screen (a named
# skip unless --sign-in --allow-writes) and, when it got as far as the reprocessed generation,
# `facts.own_outlines` (the upload's document path, the generation, the status words seen while
# waiting, and counts: fields tried, outlines, lines named, outside the image; the screenshot's
# path); version 8's fields unchanged.
# 10: the review form's add-ons (follow-ups 974, 995): checks "review form: add-ons added and
# removed, nothing saved" (`facts.add_on_form`: how many lines and add-ons the receipt had) and
# "review form: add-ons saved (run's own CORD upload)", a named skip unless --sign-in
# --allow-writes (`facts.add_on_save`: the upload's document path, the check's own rows
# with the columns marked as edited, after the add-on's and after the line's removal, and the
# screenshot's path); version 9's fields unchanged.
RECORD_VERSION = 10
VIEWPORT = {"width": 1280, "height": 800}
DEFAULT_API_URL = "http://127.0.0.1:8000"
NAV_TIMEOUT_MS = 30_000
IDLE_TIMEOUT_MS = 6_000
TAB_STEPS = 8
MAX_TEXT = 300
REVIEWER_NAME = "browser-check"  # a reviewer name the app records, not a credential

# The app's screens (apps/web/src/app). /documents/<id> pages are added from the inbox's links.
APP_SCREENS = [
    "/",
    "/documents",
    "/review",
    "/runs",
    "/design",
    "/sign-in",
    "/integrations/drive",
    "/integrations/imap",
]
# The static showcase build (`*.showcase.tsx`, trailingSlash); document pages come from its inbox.
SHOWCASE_SCREENS = ["/", "/documents/", "/runs/", "/review/", "/sign-in/"]

SETTLED_WORDS = {"Delivered", "Rejected", "Needs review", "Accepted", "Failed"}
STATUS_WORDS = SETTLED_WORDS | {"Received", "Processing", "Retrying", "Waiting"}
UPLOAD_FINAL = {"Uploaded", "Already uploaded", "Refused", "Not uploaded"}
CORD_NAME = re.compile(r"^cord-v2-(dev|test)-\d{4}\.(png|jpe?g)$")

# Without transitions the focused and unfocused styles are read in their end states, and the
# screenshots don't catch a half-run animation.
NO_MOTION_CSS = (
    "*,*::before,*::after{transition:none!important;animation:none!important;"
    "caret-color:transparent!important}"
)


def theme_script(theme: str) -> str:
    """Sets the app's saved theme (lib/theme.ts, localStorage `intake-theme`) before any page
    script runs. Playwright's context is a fresh profile, so nothing reaches the user's Chrome."""
    return f'try{{localStorage.setItem("intake-theme",{json.dumps(theme)})}}catch(e){{}}'


# --- checks run in the page -------------------------------------------------------------------

STATIC_CHECKS_JS = r"""
() => {
  const rendered = (el) => {
    if (el.closest('[hidden]')) return false;
    if (typeof el.checkVisibility === 'function') {
      return el.checkVisibility({visibilityProperty: true});
    }
    const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && el.getClientRects().length > 0;
  };
  const exposed = (el) => rendered(el) && !el.closest('[aria-hidden="true"]');
  const describe = (el) => {
    let d = el.tagName.toLowerCase();
    if (el.id) d += '#' + el.id;
    if (el.getAttribute('type')) d += '[type=' + el.getAttribute('type') + ']';
    if (el.getAttribute('name')) d += '[name=' + el.getAttribute('name') + ']';
    return d;
  };
  // Text a screen reader gets: aria-hidden parts left out.
  const spokenText = (el) => {
    const clone = el.cloneNode(true);
    clone.querySelectorAll('[aria-hidden="true"]').forEach((n) => n.remove());
    return (clone.textContent || '').replace(/\s+/g, ' ').trim();
  };
  const nameOf = (el) => {
    const by = el.getAttribute('aria-labelledby');
    if (by) {
      const text = by.split(/\s+/).map((id) => document.getElementById(id))
        .filter(Boolean).map((n) => (n.textContent || '').trim()).join(' ').trim();
      if (text) return text;
    }
    const aria = (el.getAttribute('aria-label') || '').trim();
    if (aria) return aria;
    for (const label of el.labels || []) {
      const t = (label.textContent || '').trim();
      if (t) return t;
    }
    const title = (el.getAttribute('title') || '').trim();
    if (title) return title;
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (['button', 'submit', 'reset'].includes(type) && (el.value || '').trim()) {
      return el.value.trim();
    }
    if (type === 'image' && (el.getAttribute('alt') || '').trim()) {
      return el.getAttribute('alt').trim();
    }
    return '';  // a placeholder alone is not counted as a label
  };

  const h1 = [...document.querySelectorAll('h1')].filter(rendered).length;
  const main = [...document.querySelectorAll('main, [role="main"]')].filter(rendered).length;

  const unlabeled = [...document.querySelectorAll('input, select, textarea')]
    .filter((el) => (el.getAttribute('type') || '').toLowerCase() !== 'hidden')
    .filter(exposed)
    .filter((el) => nameOf(el) === '')
    .map(describe);

  const imgs = [...document.querySelectorAll('img')];
  const noAlt = imgs.filter((img) => !img.hasAttribute('alt'))
    .map((img) => 'img[src=' + (img.getAttribute('src') || '').slice(0, 80) + ']');
  const broken = imgs.filter(rendered)
    .filter((img) => img.complete && img.naturalWidth === 0
      && (img.getAttribute('src') || '') !== '')
    .map((img) => 'img[src=' + (img.getAttribute('src') || '').slice(0, 80) + ']');
  const pendingImgs = imgs.filter(rendered).filter((img) => !img.complete).length;

  // Status shown by colour alone: an element carrying one of the app's tone classes
  // (components/status-mark.tsx) with no text or label, and empty cells in a "Status" column.
  const colourOnly = [];
  for (const el of document.querySelectorAll('.text-ok, .text-warn, .text-danger')) {
    if (!exposed(el)) continue;
    const label = (el.getAttribute('aria-label') || '').trim()
      || (el.getAttribute('title') || '').trim();
    if (spokenText(el) || label) continue;
    const tones = [...el.classList].filter((c) => /^text-(ok|warn|danger)$/.test(c));
    colourOnly.push(describe(el) + '.' + tones.join('.'));
  }
  const emptyStatusCells = [];
  for (const table of document.querySelectorAll('table')) {
    if (!rendered(table)) continue;
    const head = table.tHead ? table.tHead.rows[0] : null;
    if (!head) continue;
    const index = [...head.cells].findIndex((c) => spokenText(c).toLowerCase() === 'status');
    if (index < 0) continue;
    for (const body of table.tBodies) {
      for (const row of body.rows) {
        const cell = row.cells[index];
        if (cell && !spokenText(cell) && !(cell.getAttribute('aria-label') || '').trim()) {
          emptyStatusCells.push('row ' + (row.sectionRowIndex + 1));
        }
      }
    }
  }

  // Table layout at this viewport (follow-ups 522, 332): a table wider than its scroll box (its
  // right columns clipped or behind a scrollbar), a cell whose content overflows it, and a word
  // of up to LONGEST_WORD characters broken across lines inside a cell (an identifier or a
  // file name split mid-word because its column is too narrow). A word here ends at a space or
  // just after a separator (- _ . / : @), so a break at a model name's own hyphen is allowed.
  // Places are named by table, row and column header (app copy), never by cell text.
  const LONGEST_WORD = 40;
  const brokenWord = (cell) => {
    const walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const parent = node.parentElement;
      // Visually hidden text (sr-only, 1px wide) wraps by design.
      if (!parent || !rendered(parent) || parent.getBoundingClientRect().width <= 1) continue;
      for (const m of node.data.matchAll(/[^\s\-_./:@]+[\-_./:@]*/g)) {
        if (m[0].length < 2 || m[0].length > LONGEST_WORD) continue;
        const range = document.createRange();
        range.setStart(node, m.index);
        range.setEnd(node, m.index + m[0].length);
        const lines = new Set([...range.getClientRects()].filter((r) => r.width > 0)
          .map((r) => Math.round(r.top)));
        if (lines.size > 1) return true;
      }
    }
    return false;
  };
  // A key hint (<kbd>) with a background of its own whose text colour is too close to it: a
  // hint inside a primary button took the button's text colour on its own surface background,
  // an empty box (follow-up 520). Below 3:1 counts; colours Chrome gives in another notation
  // than rgb() are skipped.
  const rgb = (value) => {
    const m = /^rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)(?:[,\s/]+([\d.]+))?\s*\)$/
      .exec(value);
    return m ? {c: [m[1], m[2], m[3]].map(Number), a: m[4] === undefined ? 1 : Number(m[4])} : null;
  };
  const luminance = (c) => {
    const [r, g, b] = c.map((v) => {
      const s = v / 255;
      return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const unreadableKbd = [];
  for (const kbd of document.querySelectorAll('kbd')) {
    if (!exposed(kbd)) continue;
    const s = getComputedStyle(kbd);
    const fg = rgb(s.color);
    const bg = rgb(s.backgroundColor);
    if (!fg || !bg || bg.a === 0) continue;
    const [hi, lo] = [luminance(fg.c), luminance(bg.c)].sort((x, y) => y - x);
    const ratio = (hi + 0.05) / (lo + 0.05);
    if (ratio < 3) {
      const host = kbd.closest('button, a, label');
      const where = host ? ' in ' + describe(host) : '';
      unreadableKbd.push('kbd' + where + ' ' + ratio.toFixed(2) + ':1');
    }
  }
  const tablesClipped = [];
  const cellsOverflowing = [];
  const brokenWords = [];
  [...document.querySelectorAll('table')].filter(rendered).forEach((table, t) => {
    const name = 'table ' + (t + 1);
    for (let box = table.parentElement; box && box !== document.body; box = box.parentElement) {
      if (getComputedStyle(box).overflowX === 'visible') continue;
      if (box.scrollWidth > box.clientWidth + 1) {
        tablesClipped.push(
          name + ' (' + box.scrollWidth + 'px in a ' + box.clientWidth + 'px box)');
      }
      break;
    }
    const head = table.tHead && table.tHead.rows[0]
      ? [...table.tHead.rows[0].cells].map((c) => spokenText(c)) : [];
    for (const body of table.tBodies) {
      for (const row of body.rows) {
        [...row.cells].forEach((cell, c) => {
          const where = name + ' row ' + (row.sectionRowIndex + 1) + ' column '
            + JSON.stringify(head[c] || String(c + 1));
          if (cell.scrollWidth > cell.clientWidth + 1) cellsOverflowing.push(where);
          if (brokenWord(cell)) brokenWords.push(where);
        });
      }
    }
  });

  return {
    title: document.title,
    tables_clipped: tablesClipped,
    cells_overflowing: cellsOverflowing,
    broken_words: brokenWords,
    unreadable_kbd: unreadableKbd,
    h1_count: h1,
    main_count: main,
    unlabeled_inputs: unlabeled,
    images: imgs.length,
    images_without_alt: noAlt,
    images_broken: broken,
    images_pending: pendingImgs,
    colour_only_status: colourOnly,
    empty_status_cells: emptyStatusCells,
    theme_attr: document.documentElement.getAttribute('data-theme'),
    body_background: getComputedStyle(document.body).backgroundColor,
    html_background: getComputedStyle(document.documentElement).backgroundColor,
  };
}
"""

# The focused element by tag, id, role and type only: no text or label, which could be a dev
# document's filename (review L5).
ACTIVE_JS = r"""
() => {
  const el = document.activeElement;
  if (!el || el === document.body || el === document.documentElement) return null;
  let d = el.tagName.toLowerCase();
  if (el.id) d += '#' + el.id;
  if (el.getAttribute('role')) d += '[role=' + el.getAttribute('role') + ']';
  if (el.getAttribute('type')) d += '[type=' + el.getAttribute('type') + ']';
  return d;
}
"""


# --- results ----------------------------------------------------------------------------------


@dataclass
class Check:
    name: str
    status: str  # "pass" | "fail" | "skip"
    detail: str = ""
    # A failure from one of SHAPE_ERRORS: an unexpected page shape or a fault in this tool, not
    # necessarily the app's (follow-up 382). In the record only when true (record version 6).
    tool_fault: bool = False

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "status": self.status, "detail": self.detail}
        if self.tool_fault:
            out["tool_fault"] = True
        return out


@dataclass
class Screen:
    path: str
    url: str
    build: str  # "app" | "showcase" | "interaction"
    final_url: str = ""
    http_status: int | None = None
    sign_in_required: bool = False
    navigation_error: str = ""
    console_errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    failed_requests: list[dict[str, str]] = field(default_factory=list)
    error_responses: list[dict[str, Any]] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)
    screenshots: dict[str, str] = field(default_factory=dict)
    facts: dict[str, Any] = field(default_factory=dict)

    def add(self, name: str, ok: bool | None, detail: str = "") -> Check:
        status = "skip" if ok is None else "pass" if ok else "fail"
        check = Check(name, status, _scrub(detail)[: MAX_TEXT * 2])
        self.checks.append(check)
        return check

    def failures(self) -> list[str]:
        out: list[str] = []
        if self.navigation_error:
            out.append(f"navigation: {self.navigation_error}")
        out += [f"console error: {m}" for m in self.console_errors]
        out += [f"page error: {m}" for m in self.page_errors]
        out += [f"{r['status']} {r['url']}" for r in self.error_responses if r["status"] >= 500]
        out += [f"check {c.name}: {c.detail}" for c in self.checks if c.status == "fail"]
        return out

    @property
    def ok(self) -> bool:
        return not self.failures()

    @property
    def not_checked(self) -> bool:
        """Nothing on it was really checked: a sign-in redirect, or every check a skip (M2)."""
        return self.sign_in_required or not any(c.status != "skip" for c in self.checks)

    def skipped(self) -> list[str]:
        return [f"{c.name}: {c.detail}" for c in self.checks if c.status == "skip"]

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "url": self.url,
            "build": self.build,
            "final_url": self.final_url,
            "http_status": self.http_status,
            "sign_in_required": self.sign_in_required,
            "navigation_error": self.navigation_error,
            "console_errors": self.console_errors,
            "page_errors": self.page_errors,
            "failed_requests": self.failed_requests,
            "error_responses": self.error_responses,
            "checks": [c.as_dict() for c in self.checks],
            "screenshots": self.screenshots,
            "facts": self.facts,
            "ok": self.ok,
            "not_checked": self.not_checked,
            "failures": self.failures(),
        }


# Applied to every result text before it is clipped (sign-in mode registers its secrets'
# scrubber here), so a secret is never cut into a piece no redaction would match (L2).
SCRUBBERS: list[Any] = []


def _scrub(text: str) -> str:
    for scrub in SCRUBBERS:
        text = scrub(text)
    return text


def _clip(text: str) -> str:
    text = " ".join(_scrub(text).split())
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1] + "…"


def _list(items: list[str], most: int = 6) -> str:
    """The first few places, then how many more: a 50-row table can fail every row."""
    shown = "; ".join(items[:most])
    return shown + (f"; and {len(items) - most} more" if len(items) > most else "")


def _error_text(err: BaseException) -> str:
    lines = str(err).splitlines()
    return _clip(f"{type(err).__name__}: {lines[0] if lines else ''}")


# Errors a check's own reading can raise when a page answers in an unexpected shape (an
# evaluate returning null or another type, a missing key: follow-up 382). Caught per check like
# Playwright's own, and named as such, so one odd page fails one check instead of the run.
SHAPE_ERRORS = (KeyError, TypeError, ValueError, IndexError, AttributeError)


def guarded(screen: Screen, name: str, check: Any, *args: Any) -> None:
    """Runs one check; a Playwright error in it (a click that times out, a page closed under
    it) becomes that check's failure, and the next check still runs (review M3). So does one
    of SHAPE_ERRORS, marked as an unexpected page shape or a fault in this tool."""
    try:
        check(*args)
    except PlaywrightError as err:
        screen.add(name, False, _error_text(err))
    except SHAPE_ERRORS as err:
        screen.add(
            name, False, _error_text(err) + " (an unexpected page shape, or a fault in this tool)"
        ).tool_fault = True


class SetupError(Exception):
    """The run can't start: nothing checked, no record (exit 2)."""


# Chrome's errors for a server that isn't there (a web app not started, a wrong port or host).
_CONNECTION_ERROR = re.compile(
    r"net::ERR_(CONNECTION_(REFUSED|RESET|CLOSED|FAILED|TIMED_OUT)|ADDRESS_UNREACHABLE"
    r"|NAME_NOT_RESOLVED|EMPTY_RESPONSE)"
)


class Watch:
    """Collects a page's console errors, page errors, failed requests and 4xx/5xx responses."""

    def __init__(self, page: Page, screen: Screen) -> None:
        self.screen = screen
        page.on("console", self._console)
        page.on("pageerror", lambda err: screen.page_errors.append(_clip(str(err))))
        page.on("requestfailed", self._failed)
        page.on("response", self._response)

    def _console(self, message: Any) -> None:
        if message.type == "error":
            where = message.location.get("url", "") if message.location else ""
            self.screen.console_errors.append(
                _clip(message.text + (f" ({where})" if where else ""))
            )

    def _failed(self, request: Any) -> None:
        failure = request.failure or ""
        self.screen.failed_requests.append(
            {"url": _clip(request.url), "failure": _clip(str(failure))}
        )

    def _response(self, response: Any) -> None:
        if response.status >= 400:
            self.screen.error_responses.append(
                {"url": _clip(response.url), "status": response.status}
            )


def _settle(page: Page) -> None:
    # A page that polls quickly may never go idle; the load event has fired.
    with contextlib.suppress(PlaywrightTimeout):
        page.wait_for_load_state("networkidle", timeout=IDLE_TIMEOUT_MS)
    with contextlib.suppress(PlaywrightError):
        page.add_style_tag(content=NO_MOTION_CSS)


def _is_sign_in(url: str) -> bool:
    return urlparse(url).path.rstrip("/") == "/sign-in"


def open_screen(page: Page, screen: Screen) -> bool:
    """Navigates; False when there is nothing to check (navigation failed or sign-in demanded)."""
    try:
        response = page.goto(screen.url, wait_until="load", timeout=NAV_TIMEOUT_MS)
    except PlaywrightError as err:
        screen.navigation_error = _clip(str(err).splitlines()[0])
        return False
    screen.http_status = response.status if response else None
    screen.final_url = page.url
    _settle(page)
    if _is_sign_in(page.url) and not _is_sign_in(screen.url):
        # U12: the local-dev tenant needs no sign-in; a redirect here is recorded, not followed.
        screen.sign_in_required = True
        screen.add("reachable without sign-in", None, "redirected to /sign-in; not checked")
        return False
    if screen.http_status is not None:
        screen.add("http status", screen.http_status < 400, f"HTTP {screen.http_status}")
    return True


def static_checks(page: Page, screen: Screen) -> dict[str, Any]:
    facts = page.evaluate(STATIC_CHECKS_JS)
    screen.add("one h1", facts["h1_count"] == 1, f"{facts['h1_count']} rendered h1")
    screen.add("main landmark", facts["main_count"] == 1, f"{facts['main_count']} main landmarks")
    unlabeled = facts["unlabeled_inputs"]
    screen.add("inputs have an accessible name", not unlabeled, ", ".join(unlabeled) or "all named")
    no_alt = facts["images_without_alt"]
    screen.add("images have alt", not no_alt, ", ".join(no_alt) or f"{facts['images']} images")
    broken = facts["images_broken"]
    screen.add("images load", not broken, ", ".join(broken) or "no broken image")
    colour = facts["colour_only_status"] + [
        f"empty status cell {c}" for c in facts["empty_status_cells"]
    ]
    screen.add("status not colour-only", not colour, ", ".join(colour) or "every status has text")
    clipped = facts["tables_clipped"] + [f"cell overflows: {c}" for c in facts["cells_overflowing"]]
    screen.add("tables fit their box", not clipped, _list(clipped) or "every table fits")
    kbd_check(screen, facts, "light")
    split = facts["broken_words"]
    screen.add(
        "no word broken inside a table cell",
        not split,
        ("broken across lines: " + _list(split)) if split else "no short word broken",
    )
    screen.facts.update(
        title=facts["title"], images=facts["images"], images_pending=facts["images_pending"]
    )
    return facts


def kbd_check(screen: Screen, facts: dict[str, Any], theme: str) -> None:
    """Key hints readable on their own background, in each theme (follow-up 520)."""
    bad = facts["unreadable_kbd"]
    screen.add(
        f"key hints readable ({theme})",
        not bad,
        ("below 3:1: " + _list(bad)) if bad else "every key hint at 3:1 or more",
    )


def focus_checks(page: Page, screen: Screen, steps: int = TAB_STEPS) -> None:
    """Tab moves focus, and each focused element shows an indicator: its focused style against
    the same element's once focus moves on, by the Tab walk's rule (a11y_checks.INDICATOR_JS:
    an outline or box-shadow drawn, or a border or background change at 3:1, on the element or
    up to 3 ancestors; a text colour or underline change alone is not one). The kind is
    recorded per stop; a stop the page removed once focus moved on is "element removed after
    focus" (as in the Tab walk) and fails."""
    page.mouse.move(0, 0)  # no hover style on a stop from an earlier check's pointer
    page.evaluate("() => { if (document.activeElement) document.activeElement.blur(); }")
    seen: list[dict[str, Any]] = []
    previous: Any = None
    previous_style: list[dict[str, Any]] | None = None
    previous_desc = ""

    def judge(desc: str, focused: list[dict[str, Any]] | None, handle: Any, same: bool) -> None:
        if focused is None:
            return
        if same:  # focus came back to it (its only stop): no unfocused style to compare
            kind = page.evaluate(a11y.INDICATOR_KIND_JS, [focused, None])
        else:
            unfocused = handle.evaluate(a11y.STYLE_CHAIN_JS)
            kind = (
                "element removed after focus"
                if unfocused is None
                else page.evaluate(a11y.INDICATOR_KIND_JS, [focused, unfocused])
            )
        seen.append({"element": desc, "indicator": kind})

    for _ in range(steps + 1):
        page.keyboard.press("Tab")
        if previous is not None:
            same = previous.evaluate("(el) => el === document.activeElement")
            judge(previous_desc, previous_style, previous, same)
            previous.dispose()
            previous = None
        if len(seen) >= steps:
            break
        desc = page.evaluate(ACTIVE_JS)
        if desc is None:
            break
        previous = page.evaluate_handle("() => document.activeElement")
        previous_style = previous.evaluate(a11y.STYLE_CHAIN_JS)
        previous_desc = desc
    if previous is not None:
        previous.dispose()

    screen.add(
        "Tab moves focus",
        bool(seen),
        f"{len(seen)} elements reached" if seen else "focus stayed on the page",
    )
    missing = [
        f"{s['element']} ({s['indicator']})" for s in seen if not a11y.visible_kind(s["indicator"])
    ]
    if seen:
        tally: dict[str, int] = {}
        for s in seen:
            tally[s["indicator"]] = tally.get(s["indicator"], 0) + 1
        kinds_text = ", ".join(f"{k} {n}" for k, n in sorted(tally.items()))
        screen.add(
            "visible focus indicator",
            not missing,
            ("no indicator: " + "; ".join(missing))
            if missing
            else f"{len(seen)} of {len(seen)} show one; {kinds_text}",
        )
    screen.facts["focus_order"] = [s["element"] for s in seen]
    screen.facts["focus_indicators"] = [s["indicator"] for s in seen]


def screenshot(page: Page, screen: Screen, theme: str, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", f"{screen.build}{screen.path}".lower()).strip("-") or "home"
    target = folder / f"{slug}-{theme}.png"
    try:
        page.screenshot(path=str(target), full_page=True)
        screen.screenshots[theme] = _shown(target)
    except PlaywrightError as err:
        screen.add(f"screenshot {theme}", False, _clip(str(err)))


def _shown(path: Path) -> str:
    """A repo-relative path where it can be (records carry no home-folder paths)."""
    return path.relative_to(REPO_ROOT).as_posix() if path.is_relative_to(REPO_ROOT) else str(path)


HeaderCheck = Any  # Callable[[Page, Screen], None]: a check of the header (sign-in mode)


# The extracted receipt's field states (follow-up 49): every header field and line-item cell of
# a result page shows exactly one state mark in words (components/document-result.tsx
# `FieldValue`, lib/status.ts `FIELD_MARK`), and it agrees with the value: "Absent" only for a
# value not printed, "Trusted" and "Check" only for a printed one. Places are named by field
# label, or line number and column header, never by value.
FIELD_STATES_JS = r"""
() => {
  const h = document.getElementById('receipt-heading');
  if (!h) return null;
  const section = h.closest('section');
  const places = [];
  for (const div of section.querySelectorAll('dl > div')) {
    const dt = div.querySelector('dt'), dd = div.querySelector('dd');
    if (dt && dd) places.push([dt.textContent.trim(), dd]);
  }
  const table = section.querySelector('table');
  if (table) {
    const heads = [...table.querySelectorAll('thead th')].map((th) => th.textContent.trim());
    table.querySelectorAll('tbody tr').forEach((tr, r) => {
      tr.querySelectorAll('td').forEach((td, c) => {
        places.push(['line ' + (r + 1) + ' ' + (heads[c + 1] || 'column ' + (c + 2)), td]);
      });
    });
  }
  return places.map(([where, cell]) => {
    const fields = [...cell.querySelectorAll('[data-field-state]')];
    const one = fields.length === 1 ? fields[0] : null;
    return {
      where,
      count: fields.length,
      state: one ? one.dataset.fieldState : null,
      // The mark's words: the text that isn't aria-hidden inside its whitespace-nowrap mark.
      words: one
        ? [...one.querySelectorAll('span.whitespace-nowrap > span:not([aria-hidden])')]
            .map((s) => s.textContent.trim())
        : [],
      printed: one ? one.dataset.printed === 'true' : null,
    };
  });
}
"""

# lib/status.ts FIELD_MARK and NOT_VALIDATED_MARK: each state's words.
FIELD_STATE_WORDS = {
    "trusted": "Trusted",
    "untrusted": "Check",
    "absent": "Absent",
    "not_validated": "Not validated",
}


def field_state_problems(cells: list[dict[str, Any]]) -> list[str]:
    """What is wrong with the read cells (empty: nothing)."""
    problems = []
    for cell in cells:
        if cell["count"] != 1:
            problems.append(f"{cell['where']}: {cell['count']} field states")
            continue
        state, words = cell["state"], FIELD_STATE_WORDS.get(cell["state"])
        if words is None:
            problems.append(f"{cell['where']}: unknown state {state!r}")
            continue
        if cell["words"] != [words]:
            problems.append(f"{cell['where']}: {state} not shown as {words!r}")
            continue
        if state == "absent" and cell["printed"]:
            problems.append(f"{cell['where']}: Absent with a printed value")
        if state in ("trusted", "untrusted") and not cell["printed"]:
            problems.append(f"{cell['where']}: {words} with no value printed")
    return problems


def field_state_check(page: Page, screen: Screen) -> None:
    if not urlparse(page.url).path.startswith("/documents/"):
        return  # the review screen has its own editable receipt panel
    cells = page.evaluate(FIELD_STATES_JS)
    if cells is None:
        return  # not a result page with an extraction
    name = "field states shown in words"
    if not cells:
        screen.add(name, False, "the extracted receipt section has no fields")
        return
    problems = field_state_problems(cells)
    counts: dict[str, int] = {}
    for cell in cells:
        for words in cell["words"]:
            counts[words] = counts.get(words, 0) + 1
    summary = ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
    screen.add(
        name, not problems, _list(problems) if problems else f"{len(cells)} cells: {summary}"
    )


# Which Next.js server answered (follow-up 382: a record didn't say whether the app ran under
# `next start`). Both markers come from the author's own look at Next 16.5.3 with Turbopack on
# 2026-12-30, an unrecorded observation (no run record), not from Next's documentation:
# `next dev` named its HMR client, its devtools and React's development build in its chunk paths;
# `next build` wrote chunks whose names are a hash of 13 characters (`0_2outj5pif5x.js`, one
# `turbopack-<hash>.js`). So: any dev marker is "next dev"; every script's file name hashed is
# "next build"; anything else is "unknown" (a webpack build's `framework-<hash>.js`, a future
# naming). A page with no /_next/static script is "not Next.js". It reads the scripts, not the
# process.
WEB_BUILD_JS = r"""() => {
  const paths = [...document.scripts].map((s) => s.src || '')
    .filter((s) => s.includes('/_next/static/'))
    .map((s) => { try { return new URL(s).pathname; } catch { return s; } });
  if (paths.length === 0) return 'not Next.js';
  const dev = /hmr-client|next-devtools|react-refresh|_development[._]|\/development\//;
  if (paths.some((p) => dev.test(p))) return 'next dev';
  const hashed = /^(?:turbopack-)?[0-9a-z_-]{8,20}\.js$/;
  return paths.every((p) => hashed.test(p.split('/').pop())) ? 'next build' : 'unknown';
}"""
WEB_BUILDS = {"next dev": "next dev", "next build": "a production build (next start)"}


def web_build(screens: list[Screen]) -> dict[str, Any]:
    """The record's summary of the app screens' `web_build` facts."""
    seen: dict[str, int] = {}
    for s in screens:
        if s.build == "app" and isinstance(s.facts.get("web_build"), str):
            seen[s.facts["web_build"]] = seen.get(s.facts["web_build"], 0) + 1
    if not seen:
        verdict = "unknown: no app screen read"
    elif len(seen) == 1:
        only = next(iter(seen))
        verdict = WEB_BUILDS.get(only, only)
    else:
        verdict = "mixed"
    return {"verdict": verdict, "screens": seen}


def check_screen(
    light: BrowserContext,
    dark: BrowserContext | None,
    screen: Screen,
    shots: Path | None,
    header_check: HeaderCheck | None = None,
) -> Page | None:
    """Every per-screen check. Returns the light page (open) for the caller to read links from,
    or None when it couldn't be checked."""
    page = light.new_page()
    Watch(page, screen)
    if not open_screen(page, screen):
        page.close()
        return None
    with contextlib.suppress(PlaywrightError):
        screen.facts["web_build"] = page.evaluate(WEB_BUILD_JS)
    try:
        if shots is not None:
            screenshot(page, screen, "light", shots)
        light_facts = static_checks(page, screen)
        if header_check is not None:
            guarded(screen, "header", header_check, page, screen)
        focus_checks(page, screen)
        guarded(screen, "field states shown in words", field_state_check, page, screen)
        if screen.build == "app":
            a11y_screen_checks(page, screen)
    except PlaywrightError as err:  # one screen breaking never loses the others (M3)
        screen.add("screen checks completed", False, _error_text(err))
        return page
    if dark is not None:
        dpage = dark.new_page()
        Watch(dpage, screen)  # console and page errors in dark mode count too
        try:
            dpage.goto(screen.url, wait_until="load", timeout=NAV_TIMEOUT_MS)
            _settle(dpage)
            if shots is not None:
                screenshot(dpage, screen, "dark", shots)
            dark_facts = dpage.evaluate(STATIC_CHECKS_JS)
            differs = (dark_facts["body_background"], dark_facts["html_background"]) != (
                light_facts["body_background"],
                light_facts["html_background"],
            )
            screen.add(
                "dark mode applies",
                differs,
                f"data-theme={dark_facts['theme_attr']!r},"
                f" background {dark_facts['body_background']}"
                f" (light {light_facts['body_background']})",
            )
            kbd_check(screen, dark_facts, "dark")
            if screen.build == "app":
                name = a11y.contrast_check_name("dark")
                guarded(screen, name, a11y.contrast_check, dpage, screen, "dark")
        except PlaywrightError as err:
            screen.add("dark mode applies", False, _clip(str(err).splitlines()[0]))
        finally:
            dpage.close()
    return page


def a11y_screen_checks(page: Page, screen: Screen) -> None:
    """Follow-up 115 (record version 7), each guarded: Tab past the header, ARIA, text contrast
    in light mode, then the narrow and zoomed viewports (last: they resize the page, which is
    put back to VIEWPORT)."""
    guarded(screen, a11y.TAB_INDICATOR_CHECK, a11y.tab_walk, page, screen)
    for name in (a11y.TAB_START_CHECK, a11y.TAB_HIDDEN_CHECK, a11y.TAB_ORDER_CHECK):
        _ensure(screen, name, "the Tab walk failed")
    guarded(screen, a11y.ROLES_CHECK, a11y.aria_checks, page, screen)
    _ensure(screen, a11y.REFS_CHECK, "the ARIA read failed")
    guarded(screen, a11y.NAMES_CHECK, a11y.name_check, page, screen)
    name = a11y.contrast_check_name("light")
    guarded(screen, name, a11y.contrast_check, page, screen, "light")
    try:
        for label, size, name in a11y.REFLOW_VIEWPORTS:
            guarded(screen, name, a11y.reflow_check, page, screen, label, size, name)
    finally:
        page.set_viewport_size(VIEWPORT)


# --- interactions (the app only) --------------------------------------------------------------

INBOX_ROWS = "main table tbody tr:has(th[scope=row] a[href^='/documents/'])"


def _blur(page: Page) -> None:
    page.evaluate("() => { if (document.activeElement) document.activeElement.blur(); }")


def _fresh(context: BrowserContext, screen: Screen) -> Page | None:
    page = context.new_page()
    Watch(page, screen)
    if not open_screen(page, screen):
        page.close()
        return None
    _blur(page)
    return page


def _active_row(page: Page) -> dict[str, Any]:
    return page.evaluate(
        """(sel) => {
          const rows = [...document.querySelectorAll(sel)];
          const active = rows.findIndex((r) => r.hasAttribute('data-active'));
          const focus = rows.findIndex((r) => r.contains(document.activeElement));
          return {rows: rows.length, active, focus};
        }""",
        INBOX_ROWS,
    )


def check_inbox_jk(page: Page, screen: Screen) -> None:
    start = _active_row(page)
    if start["rows"] == 0:
        screen.add("inbox j/k", None, "no inbox rows to move through")
        return
    steps: list[tuple[str, int]] = [("j", 0)]
    if start["rows"] >= 2:
        steps += [("j", 1), ("k", 0)]
    trail = []
    for key, want in steps:
        page.keyboard.press(key)
        page.wait_for_timeout(100)
        now = _active_row(page)
        trail.append(f"{key}->{now['active']}")
        if now["active"] != want or now["focus"] != want:
            screen.add(
                "inbox j/k",
                False,
                f"after {key}: active row {now['active']}, focus in row"
                f" {now['focus']}, expected {want} ({', '.join(trail)})",
            )
            return
    screen.add("inbox j/k", True, f"{start['rows']} rows: {', '.join(trail)}")


# The active row's place in the window: outside it, or under a sticky or fixed element that is
# not the row's own (the inbox's peek panel sits at the window's bottom; follow-up 521).
ROW_IN_VIEW_JS = r"""
(sel) => {
  const rows = [...document.querySelectorAll(sel)];
  const i = rows.findIndex((r) => r.hasAttribute('data-active'));
  if (i < 0) return {rows: rows.length, active: -1, outside: false, covered: []};
  const row = rows[i];
  const r = row.getBoundingClientRect();
  const covered = [];
  for (const el of document.querySelectorAll('body *')) {
    const pos = getComputedStyle(el).position;
    if (pos !== 'sticky' && pos !== 'fixed') continue;
    if (el.contains(row) || row.contains(el)) continue;
    if (typeof el.checkVisibility === 'function' && !el.checkVisibility()) continue;
    const b = el.getBoundingClientRect();
    if (b.width === 0 || b.height === 0) continue;
    if (b.left < r.right && b.right > r.left && b.top < r.bottom && b.bottom > r.top) {
      covered.push(el.tagName.toLowerCase() + ' (' + pos + ')');
    }
  }
  return {rows: rows.length, active: i, outside: r.top < 0 || r.bottom > window.innerHeight,
          covered};
}
"""

MAX_WALK = 60


def check_inbox_row_in_view(page: Page, screen: Screen) -> None:
    """`j` held down a long page: after each press the active row is inside the window and not
    under a sticky or fixed element (the j/k check above only reads the active row and focus)."""
    name = "inbox j keeps the row in view"
    _blur(page)
    page.evaluate("() => window.scrollTo(0, 0)")
    first = page.evaluate(ROW_IN_VIEW_JS, INBOX_ROWS)
    if first["rows"] == 0:
        screen.add(name, None, "no inbox rows to move through")
        return
    last = -1
    for presses in range(1, MAX_WALK + 1):
        page.keyboard.press("j")
        page.wait_for_timeout(50)
        now = page.evaluate(ROW_IN_VIEW_JS, INBOX_ROWS)
        if now["active"] < 0:
            screen.add(name, False, f"after {presses} presses of j no row is active")
            return
        if now["outside"] or now["covered"]:
            where = "outside the window" if now["outside"] else "under " + ", ".join(now["covered"])
            screen.add(name, False, f"row {now['active'] + 1} of {now['rows']} is {where}")
            return
        if now["active"] == last or now["active"] == now["rows"] - 1:
            last = now["active"]
            break
        last = now["active"]
    screen.add(name, True, f"rows 1 to {last + 1} of {first['rows']} each in view")


def _dialog_state(page: Page, selector: str) -> dict[str, Any]:
    return page.evaluate(
        """(sel) => {
          const d = document.querySelector(sel);
          if (!d) return {present: false};
          return {present: true, open: d.open, focusInside: d.contains(document.activeElement)};
        }""",
        selector,
    )


def check_palette(page: Page, screen: Screen) -> None:
    sel = 'dialog[aria-label="Command palette"]'
    if not _dialog_state(page, sel)["present"]:
        screen.add("Ctrl+K palette", False, "no command palette dialog on the page")
        return
    page.keyboard.press("Control+k")
    page.wait_for_timeout(150)
    opened = _dialog_state(page, sel)
    page.keyboard.press("Escape")
    page.wait_for_timeout(150)
    closed = _dialog_state(page, sel)
    ok = opened["open"] and opened["focusInside"] and not closed["open"]
    screen.add(
        "Ctrl+K palette",
        ok,
        f"opened={opened['open']}, focus inside={opened['focusInside']},"
        f" open after Escape={closed['open']}",
    )


def check_help(page: Page, screen: Screen) -> None:
    sel = 'dialog:not([aria-label="Command palette"])'
    if not _dialog_state(page, sel)["present"]:
        screen.add("? opens help", None, "no help dialog on the page")
        return
    _blur(page)
    page.keyboard.press("?")
    page.wait_for_timeout(150)
    opened = page.evaluate(
        "() => !!document.querySelector('dialog[open]:not([aria-label=\"Command palette\"])')"
    )
    page.keyboard.press("Escape")
    page.wait_for_timeout(150)
    closed = not page.evaluate("() => !!document.querySelector('dialog[open]')")
    screen.add(
        "? opens help", bool(opened and closed), f"opened={opened}, closed by Escape={closed}"
    )


GO_WAIT_MS = 8_000  # how long a `g` sequence or a palette command may take to land


def _go_keys(page: Page, screen: Screen, key: str, path: str, name: str) -> None:
    """`g` then `key` (lib/shortcuts.ts GO_TO) lands on `path`: a read, never a write."""
    _blur(page)
    page.keyboard.press("g")
    page.keyboard.press(key)
    try:
        page.wait_for_url(re.compile(rf"{re.escape(path)}/?(\?.*)?$"), timeout=GO_WAIT_MS)
        screen.add(name, True, urlparse(page.url).path)
    except PlaywrightTimeout:
        screen.add(name, False, f"still on {urlparse(page.url).path}")


def check_go_runs(page: Page, screen: Screen) -> None:
    _go_keys(page, screen, "u", "/runs", "g u goes to /runs")


GO_REVIEW_CHECK = "g r goes to /review"


def check_go_review(page: Page, screen: Screen) -> None:
    """Follow-up 92: `g` `r` opens the review queue. Opening /review claims nothing (only its
    Next task does), so this is a read."""
    _go_keys(page, screen, "r", "/review", GO_REVIEW_CHECK)


# --- the command palette: focus return and one navigation command (follow-up 92) ---------------

PALETTE = 'dialog[aria-label="Command palette"]'
PALETTE_RETURN_CHECK = "Ctrl+K palette returns focus after Escape"
PALETTE_RUN_CHECK = "Ctrl+K palette runs a navigation command"
COMMANDS_BUTTON = re.compile(r"^Commands")  # components/command-palette.tsx's header button
# The only command this tool runs from the palette: a navigation (a read). The palette holds no
# command that writes, but the label is still checked against the one option shown before Enter.
PALETTE_COMMAND = ("Go to runs", "/runs")

MARK_FOCUS_JS = """() => {
  const el = document.activeElement;
  window.__browserCheckFocus = el;
  return el && el !== document.body ? el.tagName.toLowerCase() : null;
}"""
FOCUS_BACK_JS = """() => {
  const el = document.activeElement;
  return {back: !!window.__browserCheckFocus && el === window.__browserCheckFocus,
          now: el && el !== document.body ? el.tagName.toLowerCase() : 'the page body'};
}"""
# The options the palette shows, and whether the chosen one has a span whose text is exactly the
# label (the option also holds its marker, group name and shortcut: labels only, no data).
PALETTE_OPTIONS_JS = """([sel, label]) => {
  const d = document.querySelector(sel);
  const options = d ? [...d.querySelectorAll('[role=option]')] : [];
  const chosen = options.find((o) => o.getAttribute('aria-selected') === 'true');
  const exact = !!chosen && [...chosen.querySelectorAll('span')]
    .some((s) => (s.textContent || '').trim() === label);
  return {shown: options.length, chosen: !!chosen, exact};
}"""


def _palette_round(page: Page, open_with: Any) -> tuple[bool, str]:
    """Opens the palette with `open_with()` from the element focused now, closes it with Escape,
    and says whether focus came back to that element."""
    page.evaluate(MARK_FOCUS_JS)
    open_with()
    page.wait_for_timeout(150)
    opened = _dialog_state(page, PALETTE)
    page.keyboard.press("Escape")
    page.wait_for_timeout(150)
    closed = _dialog_state(page, PALETTE)
    back = page.evaluate(FOCUS_BACK_JS)
    if not (opened.get("open") and opened.get("focusInside")):
        return False, f"did not open with focus inside (open={opened.get('open')})"
    if closed.get("open"):
        return False, "still open after Escape"
    if not back["back"]:
        return False, f"focus went to {back['now']}, not back"
    return True, "focus back"


def check_palette_focus_return(page: Page, screen: Screen) -> None:
    """Ctrl+K from an inbox row's link (chosen with `j`) and a click on the header's Commands
    button: after Escape, focus is back on the element it left."""
    name = PALETTE_RETURN_CHECK
    if not _dialog_state(page, PALETTE)["present"]:
        screen.add(name, False, "no command palette dialog on the page")
        return
    rounds: list[tuple[str, bool, str]] = []
    _blur(page)
    if _active_row(page)["rows"] > 0:
        page.keyboard.press("j")
        page.wait_for_timeout(100)
        if _active_row(page)["focus"] == 0:
            ok, why = _palette_round(page, lambda: page.keyboard.press("Control+k"))
            rounds.append(("Ctrl+K from a row's link", ok, why))
        else:
            rounds.append(("Ctrl+K from a row's link", False, "j put no focus in row 1"))
    button = page.get_by_role("button", name=COMMANDS_BUTTON)
    if button.count() == 1 and button.is_visible():
        button.focus()  # where a click puts focus, so the round starts from the button
        ok, why = _palette_round(page, button.click)
        rounds.append(("the Commands button clicked", ok, why))
    _blur(page)
    if not rounds:
        screen.add(name, None, "no inbox row and no Commands button to start from")
        return
    screen.add(
        name, all(ok for _, ok, _ in rounds), "; ".join(f"{how}: {why}" for how, _, why in rounds)
    )


def check_palette_command(page: Page, screen: Screen) -> None:
    """Ctrl+K, the command's label typed, Enter: the page moves to its path and the palette is
    closed. Enter is pressed only when the one option shown is that navigation command."""
    name = PALETTE_RUN_CHECK
    label, path = PALETTE_COMMAND
    if not _dialog_state(page, PALETTE)["present"]:
        screen.add(name, False, "no command palette dialog on the page")
        return
    _blur(page)
    page.keyboard.press("Control+k")
    page.wait_for_timeout(150)
    opened = _dialog_state(page, PALETTE)
    if not (opened.get("open") and opened.get("focusInside")):
        screen.add(name, False, "the palette did not open with focus inside")
        return
    page.keyboard.type(label)
    page.wait_for_timeout(150)
    options = page.evaluate(PALETTE_OPTIONS_JS, [PALETTE, label])
    if options["shown"] != 1 or not options["exact"]:
        page.keyboard.press("Escape")
        chosen = "none chosen" if not options["chosen"] else "the chosen one's label is not it"
        screen.add(
            name,
            False,
            f"typing {label!r} left {options['shown']} options, {chosen}; Enter not pressed",
        )
        return
    page.keyboard.press("Enter")
    try:
        page.wait_for_url(re.compile(rf"{re.escape(path)}/?(\?.*)?$"), timeout=GO_WAIT_MS)
    except PlaywrightTimeout:
        screen.add(name, False, f"Enter on {label!r}: still on {urlparse(page.url).path}")
        return
    after = _dialog_state(page, PALETTE)
    closed = not after.get("open")
    screen.add(
        name,
        closed,
        f"typed {label!r}, one option, Enter -> {urlparse(page.url).path}; palette"
        f" {'closed' if closed else 'still open'}",
    )


def run_palette_checks(context: BrowserContext, screen: Screen) -> None:
    """Follow-up 92's last three: the palette's focus return and one navigation command, then
    `g r`, each on a fresh inbox. Reads only."""
    names = (PALETTE_RETURN_CHECK, PALETTE_RUN_CHECK, GO_REVIEW_CHECK)
    palette = (
        (PALETTE_RETURN_CHECK, check_palette_focus_return),
        (PALETTE_RUN_CHECK, check_palette_command),
    )
    for checks in (palette, ((GO_REVIEW_CHECK, check_go_review),)):
        page = _fresh(context, screen)
        if page is None:
            break
        try:
            for name, check in checks:
                guarded(screen, name, check, page, screen)
        finally:
            with contextlib.suppress(PlaywrightError):
                page.close()
    for name in names:
        _ensure(screen, name, "the inbox did not open")


def check_upload_zone(page: Page, screen: Screen) -> None:
    button = page.get_by_role("button", name=re.compile(r"^Choose files"))
    count = button.count()
    if count != 1:
        screen.add("upload: Choose files button", False, f"{count} buttons named 'Choose files'")
        return
    button.focus()
    focused = page.evaluate("() => (document.activeElement?.textContent || '').trim()")
    reachable = focused.startswith("Choose files") and button.is_enabled() and button.is_visible()
    screen.add(
        "upload: Choose files button",
        reachable,
        f"focusable={focused.startswith('Choose files')},"
        f" enabled={button.is_enabled()}, visible={button.is_visible()}",
    )
    zone_text = button.evaluate("(b) => (b.parentElement?.textContent || '').toLowerCase()")
    inputs = page.locator("input[type=file]").count()
    screen.add(
        "upload: drop zone",
        "drop" in zone_text and inputs >= 1,
        f"zone mentions drop={'drop' in zone_text}, file inputs={inputs}",
    )
    _blur(page)


def check_review_image(
    page: Page, screen: Screen, allow_writes: bool, shots: Path | None = None
) -> None:
    if not allow_writes:
        screen.add(
            "review image loads", None, "claiming a review task is a write; run with --allow-writes"
        )
        return
    name = page.locator("#reviewer")
    if name.count() == 1 and name.is_visible() and name.input_value() == "":
        name.fill(REVIEWER_NAME)
    page.get_by_role("button", name=re.compile(r"^Next task")).first.click()
    deadline = time.monotonic() + 20
    outcome = ""
    while time.monotonic() < deadline:
        if page.locator("main img").count() > 0:
            outcome = "image"
            break
        if page.get_by_text("No documents need review").count() > 0:
            outcome = "empty"
            break
        page.wait_for_timeout(250)
    if outcome == "empty":
        screen.add("review image loads", None, "the review queue is empty")
        return
    if outcome != "image":
        screen.add(
            "review image loads", False, "neither a task image nor the empty state within 20 s"
        )
        return
    with contextlib.suppress(PlaywrightTimeout):
        page.wait_for_function(
            "() => [...document.querySelectorAll('main img')].every((i) => i.complete)",
            timeout=15_000,
        )
    widths = page.evaluate(
        "() => [...document.querySelectorAll('main img')].map((i) => i.naturalWidth)"
    )
    loaded = bool(widths) and all(w > 0 for w in widths)
    screen.add("review image loads", loaded, f"naturalWidth {widths}")
    if loaded:
        guarded(screen, OUTLINES_CHECK, check_review_outlines, page, screen, shots)


def cord_upload_file() -> Path:
    """The first CORD v2 dev PNG whose bytes match the committed sha256 list: only the public
    dataset's own bytes are uploaded."""
    listing = json.loads(CORD_HASHES.read_text(encoding="utf-8"))
    revision = listing["revision"]
    configured = os.environ.get("INTAKE_EVALS_CORD_DIR")
    root = Path(configured) if configured else CORD_RAW / revision
    images = root / "dev" / "images"
    for path in sorted(images.glob("cord-v2-dev-*.png")):
        want = listing["images"].get(path.stem)
        if want and hashlib.sha256(path.read_bytes()).hexdigest() == want:
            return path
    raise FileNotFoundError(f"no CORD v2 dev PNG under {images} matches {CORD_HASHES.name}")


def check_upload_write(
    context: BrowserContext, base: str, screen: Screen, timeout_s: float
) -> None:
    try:
        sample = cord_upload_file()
    except (OSError, KeyError, ValueError) as err:
        screen.add("upload: one CORD dev PNG", False, _clip(str(err)))
        return
    screen.facts["uploaded_file"] = sample.name
    page = _fresh(context, screen)
    if page is None:
        return
    page.locator("input[type=file]").first.set_input_files(str(sample))
    row = page.locator("table:has(caption:text('Uploads from this page')) tbody tr").filter(
        has_text=sample.name
    )
    label = ""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and label not in UPLOAD_FINAL:
        if row.count():
            text = row.first.locator("td").nth(1).inner_text()
            label = next((w for w in sorted(UPLOAD_FINAL, key=len, reverse=True) if w in text), "")
        page.wait_for_timeout(250)
    if label not in ("Uploaded", "Already uploaded"):
        screen.add("upload: one CORD dev PNG", False, f"upload row state {label or 'not shown'}")
        page.close()
        return
    href = row.first.locator("a[href^='/documents/']").first.get_attribute("href") or ""
    screen.add("upload: one CORD dev PNG", True, f"{label}; {href}")
    if href:
        screen.facts["uploaded_document"] = href  # the only document the superseded flow touches
    # Watch the document's inbox row until its status word settles (workers may not be running:
    # then the last word seen is recorded, and the check still passes on the upload itself).
    seen: list[str] = []
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        page.goto(urljoin(base, "/documents"), wait_until="load", timeout=NAV_TIMEOUT_MS)
        cell = page.locator(f"{INBOX_ROWS}:has(a[href='{href}']) td").first
        if cell.count():
            text = cell.inner_text()
            word = next((w for w in sorted(STATUS_WORDS, key=len, reverse=True) if w in text), "?")
            if not seen or seen[-1] != word:
                seen.append(word)
            if word in SETTLED_WORDS:
                break
        page.wait_for_timeout(5_000)
    screen.facts["upload_status_words"] = seen
    screen.add(
        "upload: inbox row reaches a status",
        bool(seen),
        (
            " -> ".join(seen)
            + (
                ""
                if seen and seen[-1] in SETTLED_WORDS
                else f" (not settled within {timeout_s:.0f} s)"
            )
        )
        if seen
        else "row not in the inbox's first page",
    )
    page.close()


# --- keyboard help focus, saved views and paging, upload rows across a move (wave 23) ----------

HELP_DIALOG = 'dialog:not([aria-label="Command palette"])'
HELP_TABS = 12

FOCUS_JS = """(sel) => {
  const d = document.querySelector(sel);
  const a = document.activeElement;
  return {
    open: !!(d && d.open),
    inside: !!(d && a && d.contains(a)),
    text: ((a && a.textContent) || '').trim().slice(0, 40),
    keys: !!(a && a.matches('button[aria-haspopup=dialog]')),
  };
}"""


def check_help_focus(page: Page, screen: Screen) -> None:
    """Follow-up 332: opened from the header's Keys button, focus is on Close; Tab stays inside;
    Escape closes it and focus returns to Keys; `?` opened then `?` again closes it. And, as its
    own check, `j` doesn't reach the inbox behind it: the active row is first put on row 1 (with
    `k`), where `j` would move it without the dialog; an inbox of 0 or 1 rows is a skip."""
    name = "keyboard help: focus kept and returned"
    behind = "keyboard help: keys go no further"
    keys = page.locator("header button[aria-haspopup=dialog]")
    if keys.count() != 1:
        screen.add(name, False, f"{keys.count()} header Keys buttons")
        screen.add(behind, None, "not reached: no Keys button")
        return
    before = _top_row(page)
    keys.focus()
    page.keyboard.press("Enter")
    page.wait_for_timeout(150)
    opened = page.evaluate(FOCUS_JS, HELP_DIALOG)
    if not opened["open"]:
        screen.add(name, False, "Enter on Keys did not open the help")
        screen.add(behind, None, "not reached: the help did not open")
        return
    problems = []
    if not opened["text"].startswith("Close"):
        problems.append(f"focus on open is {opened['text']!r}, not Close")
    for n in range(1, HELP_TABS + 1):
        page.keyboard.press("Shift+Tab" if n % 4 == 0 else "Tab")
        now = page.evaluate(FOCUS_JS, HELP_DIALOG)
        if not now["inside"]:
            problems.append(f"Tab {n} left the dialog (focus {now['text']!r})")
            break
    page.keyboard.press("j")
    page.wait_for_timeout(100)
    after_j = _active_row(page)
    if before["rows"] < 2:
        screen.add(behind, None, f"{before['rows']} inbox rows: j could not move anyway")
    elif before["active"] != 0:
        screen.add(behind, False, f"k did not put the active row on row 1 ({before['active']})")
    else:
        screen.add(
            behind,
            after_j["active"] == 0,
            f"j with the help open: active row {before['active'] + 1} -> {after_j['active'] + 1}",
        )
    page.keyboard.press("Escape")
    page.wait_for_timeout(150)
    closed = page.evaluate(FOCUS_JS, HELP_DIALOG)
    if closed["open"]:
        problems.append("Escape left the help open")
    elif not closed["keys"]:
        problems.append(f"focus after Escape is {closed['text']!r}, not the Keys button")
    _blur(page)
    page.keyboard.press("?")
    page.wait_for_timeout(150)
    by_key = page.evaluate(FOCUS_JS, HELP_DIALOG)["open"]
    page.keyboard.press("?")
    page.wait_for_timeout(150)
    shut = not page.evaluate(FOCUS_JS, HELP_DIALOG)["open"]
    if not (by_key and shut):
        problems.append(f"? opened={by_key}, ? again closed={shut}")
    if page.evaluate(FOCUS_JS, HELP_DIALOG)["open"]:
        page.keyboard.press("Escape")
    _blur(page)
    screen.add(
        name,
        not problems,
        "; ".join(problems)
        or f"focus on Close, {HELP_TABS} Tabs inside, Escape back to Keys, ? toggles",
    )


def _top_row(page: Page) -> dict[str, Any]:
    """Press `k` until the first inbox row is active (at most one press per row), so a `j`
    after it has somewhere to go; the state after. Focus is left where the inbox put it."""
    state = _active_row(page)
    if state["rows"] < 2:
        return state
    _blur(page)
    for _ in range(min(state["rows"], MAX_WALK) + 1):
        page.keyboard.press("k")
        page.wait_for_timeout(30)
        state = _active_row(page)
        if state["active"] == 0:
            break
    return state


VIEW_LINKS = "nav[aria-labelledby=views-heading] a"
# The inbox's status word each saved view's rows must show (lib/inbox.ts VIEWS and
# app/documents/status-word.ts); "All documents" has none.
VIEW_WORDS = {
    "Needs review": "Needs review",
    "Waiting": "Waiting",
    "Retrying": "Retrying",
    "Failed": "Failed",
    "Rejected": "Rejected",
    "Delivered": "Delivered",
}


def _row_words(page: Page) -> list[str]:
    return page.evaluate(
        """(sel) => [...document.querySelectorAll(sel)].map((r) => {
          const cell = r.querySelector('td');
          return ((cell && cell.textContent) || '').trim();
        })""",
        INBOX_ROWS,
    )


def check_views(page: Page, screen: Screen) -> None:
    """Follow-up 91: each saved view, clicked in the app, is marked current and shows either its
    own documents (every row with the view's status word) or its designed empty state, never a
    "no match on this page" state."""
    name = "inbox saved views"
    labels = [t.strip() for t in page.locator(VIEW_LINKS).all_inner_texts()]
    labels = [label.lstrip("\u203a").strip() for label in labels]  # the current view's mark
    if not labels:
        screen.add(name, False, "no Views links")
        return
    seen, problems = [], []
    for label in labels:
        link = page.locator(VIEW_LINKS).filter(has_text=label).first
        link.click()
        with contextlib.suppress(PlaywrightTimeout):
            page.wait_for_function(
                """([sel, label]) => [...document.querySelectorAll(sel)].some(
                     (a) => a.getAttribute('aria-current') === 'page'
                       && a.textContent.replace('\\u203a', '').trim() === label)""",
                arg=[VIEW_LINKS, label],
                timeout=8_000,
            )
        current = page.evaluate(
            """(sel) => [...document.querySelectorAll(sel)]
                 .filter((a) => a.getAttribute('aria-current') === 'page')
                 .map((a) => a.textContent.replace('\\u203a', '').trim())""",
            VIEW_LINKS,
        )
        words = _row_words(page)
        empty = page.locator("#empty-heading").all_inner_texts()
        if current != [label]:
            problems.append(f"{label}: current view {current}")
            continue
        want = VIEW_WORDS.get(label)
        if words:
            wrong = [w for w in words if want is not None and want not in w]
            if wrong:
                problems.append(f"{label}: {len(wrong)} of {len(words)} rows without {want!r}")
            seen.append(f"{label} {len(words)} rows")
        elif empty:
            expected = (
                "No documents yet" if want is None else f"No documents in \u201c{label}\u201d"
            )
            if empty[0].strip() != expected:
                problems.append(f"{label}: empty heading {empty[0].strip()!r}")
            seen.append(f"{label} empty")
        else:
            problems.append(f"{label}: neither rows nor the empty state")
    screen.add(name, not problems, "; ".join(problems) or ", ".join(seen))


def check_paging(page: Page, screen: Screen) -> None:
    """Follow-up 91: on "All documents", Older then Newer returns to the same first page (by its
    first row's link); one page only is a skip."""
    name = "inbox Older and Newer"
    page.locator(VIEW_LINKS).filter(has_text="All documents").first.click()
    # A soft navigation: the old view's rows stay until the new page has rendered, so wait for
    # All documents to be the current view (review of wave 23), then read.
    try:
        page.wait_for_function(
            """([sel, label]) => !location.search.includes('before=')
                 && [...document.querySelectorAll(sel)].some(
                   (a) => a.getAttribute('aria-current') === 'page'
                     && a.textContent.replace('\\u203a', '').trim() === label)""",
            arg=[VIEW_LINKS, "All documents"],
            timeout=8_000,
        )
    except PlaywrightTimeout:
        screen.add(name, False, "All documents never became the current view")
        return
    pager = page.locator("nav[aria-label=Pages]")
    first = document_links(page, 1)
    older = pager.get_by_role("link", name="Older")
    if older.count() == 0:
        screen.add(name, None, "one page only: no Older link")
        return
    older.first.click()
    try:
        # The older page rendered: its URL has a cursor and its pager offers a way back.
        page.wait_for_function(
            """() => location.search.includes('before=')
                 && [...document.querySelectorAll('nav[aria-label=Pages] a')]
                   .some((a) => /^(Newer|Newest)$/.test(a.textContent.trim()))""",
            timeout=8_000,
        )
    except PlaywrightTimeout:
        screen.add(name, False, f"Older did not reach a before= page ({urlparse(page.url).path})")
        return
    second = document_links(page, 1)
    newer = page.locator("nav[aria-label=Pages]").get_by_role(
        "link", name=re.compile("^Newer$|^Newest$")
    )
    if newer.count() == 0:
        screen.add(name, False, "no Newer or Newest link on the older page")
        return
    newer.first.click()
    with contextlib.suppress(PlaywrightTimeout):
        page.wait_for_function(
            """(href) => !location.search.includes('before=')
                 && !!document.querySelector(`main a[href='${href}']`)""",
            arg=first[0] if first else "",
            timeout=8_000,
        )
    back = document_links(page, 1)
    ok = bool(first) and back[:1] == first[:1] and second[:1] != first[:1]
    screen.add(
        name,
        ok,
        f"first row {first[:1]}, older page's {second[:1]}, after Newer {back[:1]}",
    )


# A PNG's signature and padding: enough for the upload's client-side type and size checks. The
# request is aborted in the browser (`page.route`), so nothing reaches this server or the API.
ABORTED_PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 56
ABORTED_NAME = "browser-check-aborted.png"
ROW_WAIT_MS = 15_000  # how long the aborted upload's row may take to offer Retry


def _upload_row(page: Page) -> Any:
    return page.locator("table:has(caption:text('Uploads from this page')) tbody tr").filter(
        has_text=ABORTED_NAME
    )


def check_upload_rows_kept(context: BrowserContext, base: str, screen: Screen) -> None:
    """Follow-ups 316 and 334, no write: an upload the browser itself aborts leaves a failed row
    with Retry; `g u` to /runs and the header's Documents link back keep the row (an in-app
    move); signed in, Sign out first warns that the row would be dropped, and Escape keeps the
    session and returns focus.

    Fails closed (review of wave 23): every POST the page makes is aborted in the browser unless
    it is a Server Action (`Next-Action` header; the app's reads such as the page layout), so no
    upload under any path reaches the web server; "upload rows check sent nothing" then passes
    only if exactly one POST was aborted and it went to the upload route."""
    name = "upload rows kept across a move"
    later = (SIGN_OUT_CHECK, ACCOUNT_CHECK)
    # This page's own errors go to a scratch screen first: the one request the check aborts
    # on purpose (its failed request and Chrome's console line for it) is left out, the rest kept.
    scratch = Screen(screen.path, screen.url, screen.build)
    page = _fresh(context, scratch)
    if page is None:
        _keep_errors(scratch, screen)
        if scratch.sign_in_required:
            screen.add(name, None, "the inbox redirected to /sign-in")
        else:
            screen.add(name, False, f"the inbox did not open ({scratch.navigation_error})")
        _not_reached(screen, later, "the inbox did not open")
        return
    aborted: list[str] = []

    def guard(route: Any) -> None:
        request = route.request
        if request.method == "POST" and "next-action" not in request.headers:
            aborted.append(urlparse(request.url).path)
            route.abort()
        else:
            route.continue_()

    try:
        page.route("**/*", guard)
        page.locator("input[type=file]").first.set_input_files(
            {"name": ABORTED_NAME, "mimeType": "image/png", "buffer": ABORTED_PNG}
        )
        row = _upload_row(page)
        try:
            row.get_by_role("button", name=re.compile(r"^Retry")).wait_for(timeout=ROW_WAIT_MS)
        except PlaywrightTimeout:
            screen.add(name, False, f"the aborted upload's row shows no Retry in {ROW_WAIT_MS} ms")
            _not_reached(screen, later, "no failed upload row")
            return
        _blur(page)
        page.keyboard.press("g")
        page.keyboard.press("u")
        try:
            page.wait_for_url(re.compile(r"/runs/?(\?.*)?$"), timeout=8_000)
        except PlaywrightTimeout:
            screen.add(name, False, f"g u stayed on {urlparse(page.url).path}")
            _not_reached(screen, later, "g u did not leave the inbox")
            return
        page.locator("header nav").get_by_role("link", name="Documents", exact=True).click()
        try:
            page.wait_for_url(re.compile(r"/documents/?(\?.*)?$"), timeout=8_000)
            _upload_row(page).get_by_role("button", name=re.compile(r"^Retry")).wait_for(
                timeout=8_000
            )
        except PlaywrightTimeout:
            screen.add(name, False, "back on /documents, the failed row or its Retry is gone")
            _not_reached(screen, later, "the failed row was not kept")
            return
        screen.add(name, True, "failed row with Retry kept across g u and the Documents link")
        try:
            check_sign_out_warning(page, screen)
        except PlaywrightError as exc:
            # Recorded under the check that raised it, not under the upload check above.
            recorded = {c.name for c in screen.checks}
            failed = ACCOUNT_CHECK if SIGN_OUT_CHECK in recorded else SIGN_OUT_CHECK
            screen.add(failed, False, f"{type(exc).__name__}: {str(exc).splitlines()[0]}")
            if failed == SIGN_OUT_CHECK:
                _not_reached(screen, (ACCOUNT_CHECK,), "the sign-out check raised")
    finally:
        with contextlib.suppress(PlaywrightError):
            page.close()
        _keep_errors(scratch, screen)
        screen.add(
            NOTHING_SENT_CHECK,
            aborted == [UPLOAD_ROUTE],
            f"POSTs aborted in the browser: {len(aborted)}"
            + (f" ({_list(sorted(set(aborted)))})" if aborted else ""),
        )


# The web app's upload route (apps/web/src/lib/upload.ts UPLOAD_PATH; a test pins it).
UPLOAD_ROUTE = "/documents/upload"
NOTHING_SENT_CHECK = "upload rows check sent nothing"
SIGN_OUT_CHECK = "sign-out warns about unsent rows"
ACCOUNT_CHECK = "account panel: Escape and outside click"


def _not_reached(screen: Screen, names: tuple[str, ...], why: str) -> None:
    """Checks a failed earlier step kept from running: recorded as skips, never left out."""
    for name in names:
        screen.add(name, None, f"not reached: {why}")


def _keep_errors(scratch: Screen, screen: Screen) -> None:
    """Every error the scratch screen saw, except the upload request this check aborted."""
    aborted = [r for r in scratch.failed_requests if urlparse(r["url"]).path == UPLOAD_ROUTE]
    screen.failed_requests += [r for r in scratch.failed_requests if r not in aborted]
    screen.console_errors += [
        line
        for line in scratch.console_errors
        if not (aborted and "net::ERR_FAILED" in line and UPLOAD_ROUTE in line)
    ]
    screen.page_errors += scratch.page_errors
    screen.error_responses += scratch.error_responses


def check_sign_out_warning(page: Page, screen: Screen) -> None:
    """Follow-up 334: with an unsent row, the account panel's Sign out asks first; Escape closes
    the warning only (the account panel stays open), focus returns to Sign out, and the session
    is kept. Not signed in: a skip."""
    name = SIGN_OUT_CHECK
    account = page.locator("header button[aria-expanded]").filter(has_text="Account:")
    if account.count() != 1:
        screen.add(name, None, "not signed in: the header has no account menu")
        _not_reached(screen, (ACCOUNT_CHECK,), "not signed in")
        return
    account.click()
    ask = page.locator("header").get_by_role("button", name="Sign out…")
    if ask.count() != 1:
        screen.add(name, False, "no 'Sign out…' button while a row is unsent")
        _not_reached(screen, (ACCOUNT_CHECK,), "no 'Sign out…' button")
        return
    ask.click()
    page.wait_for_timeout(150)
    state = page.evaluate(
        """() => {
          const a = document.activeElement;
          const anyway = [...document.querySelectorAll('header button')]
            .find((b) => b.textContent.trim() === 'Sign out anyway');
          return {
            focus: ((a && a.textContent) || '').trim().slice(0, 120),
            anyway: !!anyway && anyway.offsetParent !== null,
          };
        }"""
    )
    warned = state["focus"].startswith("Signing out drops") and state["anyway"]
    page.keyboard.press("Escape")
    page.wait_for_timeout(150)
    focus = page.evaluate(
        "() => ((document.activeElement && document.activeElement.textContent) || '').trim()"
    )
    menu = page.evaluate(ACCOUNT_JS)["open"]
    kept = focus == "Sign out…" and menu and urlparse(page.url).path.rstrip("/") == "/documents"
    screen.add(
        name,
        warned and kept,
        f"warning focused={state['focus'][:40]!r}, Sign out anyway shown={state['anyway']},"
        f" after Escape focus={focus[:20]!r}, account panel still open={menu}",
    )
    if not menu:
        _not_reached(screen, (ACCOUNT_CHECK,), "the account panel closed with the warning")
        return
    check_account_panel(page, screen)


ACCOUNT_JS = """() => {
  const b = [...document.querySelectorAll('header button[aria-expanded]')]
    .find((x) => x.textContent.includes('Account:'));
  return {open: !!b && b.getAttribute('aria-expanded') === 'true',
          focused: !!b && document.activeElement === b};
}"""


# A point inside <main> whose topmost element is outside the account menu (its button and panel)
# and is not a control (a click there must do nothing but close the panel): the corners, edges
# and middle of the visible part of <main>, the first that qualifies. Null when none does.
OUTSIDE_POINT_JS = """() => {
  const b = [...document.querySelectorAll('header button[aria-expanded]')]
    .find((x) => x.textContent.includes('Account:'));
  const menu = b && b.parentElement;
  const main = document.querySelector('main');
  if (!menu || !main) return null;
  const r = main.getBoundingClientRect();
  const top = Math.max(r.top, 0), bottom = Math.min(r.bottom, innerHeight);
  const left = Math.max(r.left, 0), right = Math.min(r.right, innerWidth);
  const xs = [left + 4, (left + right) / 2, right - 4];
  const ys = [bottom - 4, (top + bottom) / 2, top + 4];
  for (const y of ys) for (const x of xs) {
    const el = document.elementFromPoint(x, y);
    const controls = 'a, button, input, select, textarea, label, summary, [tabindex]';
    const control = el && el.closest(controls);
    if (el && main.contains(el) && !menu.contains(el) && !control) return {x, y};
  }
  return null;
}"""


def check_account_panel(page: Page, screen: Screen) -> None:
    """Follow-up 302: the header's account panel (a disclosure) closes on Escape with focus back
    on its button, and on a click outside it. Run while the panel is open."""
    name = ACCOUNT_CHECK
    first = page.evaluate(ACCOUNT_JS)
    if not first["open"]:
        screen.add(name, False, "the account panel was not open")
        return
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    escaped = page.evaluate(ACCOUNT_JS)
    page.locator("header button[aria-expanded]").filter(has_text="Account:").click()
    page.wait_for_timeout(100)
    reopened = page.evaluate(ACCOUNT_JS)["open"]
    # Outside means outside the open panel: the panel lies over the page (the inbox's h1 under
    # it took the click once), so the point is one in <main> that the panel does not cover.
    point = page.evaluate(OUTSIDE_POINT_JS)
    if point is None:
        screen.add(name, False, "no point in <main> outside the open account panel")
        return
    page.mouse.click(point["x"], point["y"])
    page.wait_for_timeout(100)
    outside = page.evaluate(ACCOUNT_JS)
    ok = (not escaped["open"]) and escaped["focused"] and reopened and not outside["open"]
    screen.add(
        name,
        ok,
        f"Escape closed={not escaped['open']} focus back={escaped['focused']},"
        f" reopened={reopened}, outside click closed={not outside['open']}",
    )


# --- wave 25: theme switch, Enter and /, review queue line, provider line, hidden tab, outlines,
# the showcase's keys (follow-ups 92, 105, 299, 313, 340, 561) ----------------------------------

THEME_CHECK = "theme switch pressed"
# components/theme-switch.tsx: "Theme: <current>", aria-label "Theme: <current>. Switch to
# <next>"; lib/theme.ts cycles System -> Light -> Dark and sets data-theme on <html> (none for
# System) and localStorage `intake-theme` (removed for System). A test ties these to the source.
THEME_BUTTON = 'header button[aria-label^="Theme:"]'
THEME_CYCLE = {"System": "Light", "Light": "Dark", "Dark": "System"}
THEME_ATTR = {"System": None, "Light": "light", "Dark": "dark"}

THEME_STATE_JS = """(sel) => {
  const b = document.querySelector(sel);
  return {
    present: !!b,
    text: b ? b.textContent.trim() : '',
    label: b ? (b.getAttribute('aria-label') || '') : '',
    focused: !!b && document.activeElement === b,
    attr: document.documentElement.getAttribute('data-theme'),
    stored: (() => {
      try { return localStorage.getItem('intake-theme'); } catch (e) { return 'x'; }
    })(),
    background: getComputedStyle(document.body).backgroundColor,
  };
}"""


def check_theme_switch(page: Page, screen: Screen) -> None:
    """Follow-ups 92 and 561: the header's theme switch, pressed with Enter three times, goes
    through every theme and back. After each press the button names the theme it set (text and
    label, with the next one), `data-theme` and the saved theme follow, focus stays on the
    button, and Dark's background differs from Light's. The theme in this profile only (the
    browser's own localStorage): nothing reaches the app."""
    name = THEME_CHECK
    start = page.evaluate(THEME_STATE_JS, THEME_BUTTON)
    if not start["present"]:
        screen.add(name, False, "no theme switch in the header")
        return
    current = start["text"].removeprefix("Theme:").strip()
    if current not in THEME_CYCLE:
        screen.add(name, False, f"the switch names no theme ({start['text'][:40]!r})")
        return
    page.locator(THEME_BUTTON).focus()
    trail, problems, backgrounds = [current], [], {current: start["background"]}
    for _ in range(len(THEME_CYCLE)):
        want = THEME_CYCLE[current]
        page.keyboard.press("Enter")
        page.wait_for_timeout(100)
        now = page.evaluate(THEME_STATE_JS, THEME_BUTTON)
        trail.append(now["text"].removeprefix("Theme:").strip())
        if now["text"] != f"Theme: {want}":
            problems.append(f"after {current}: the button says {now['text'][:40]!r}")
            break
        if now["label"] != f"Theme: {want}. Switch to {THEME_CYCLE[want]}":
            problems.append(f"{want}: label {now['label'][:60]!r}")
        if now["attr"] != THEME_ATTR[want]:
            problems.append(f"{want}: data-theme {now['attr']!r}")
        if now["stored"] != THEME_ATTR[want]:
            problems.append(f"{want}: saved theme {now['stored']!r}")
        if not now["focused"]:
            problems.append(f"{want}: focus left the button")
        backgrounds[want] = now["background"]
        current = want
    if not problems and backgrounds.get("Dark") == backgrounds.get("Light"):
        problems.append(f"Dark and Light share the background {backgrounds.get('Dark')}")
    screen.add(
        name,
        not problems,
        "; ".join(problems) or f"Enter x3: {' -> '.join(trail)}; Dark's background differs",
    )
    _blur(page)


ENTER_CHECK = "inbox Enter opens the row"
FIND_CHECK = "inbox / focuses find"


def _path_of(href: str) -> str:
    return urlparse(href).path.rstrip("/")


def check_inbox_enter(page: Page, screen: Screen) -> None:
    """Follow-ups 92 and 561: `j` chooses row 1, Enter opens it (its link has focus); back on the
    inbox, `j` again, focus dropped to the page, and Enter still opens the chosen row (the
    inbox's own handler). A read: it opens a document page and goes back."""
    name = ENTER_CHECK
    inbox = page.url
    _blur(page)
    page.keyboard.press("j")
    page.wait_for_timeout(100)
    state = _active_row(page)
    if state["rows"] == 0:
        screen.add(name, None, "no inbox rows to open")
        return
    if state["active"] < 0:
        screen.add(name, False, "j chose no row")
        return
    hrefs = document_links(page, state["active"] + 1)
    href = hrefs[state["active"]] if len(hrefs) > state["active"] else ""
    seen = []
    for how in ("focused link", "focus on the page"):
        if how == "focus on the page":
            page.goto(inbox, wait_until="load", timeout=NAV_TIMEOUT_MS)
            _settle(page)
            _blur(page)
            page.keyboard.press("j")
            page.wait_for_timeout(100)
            _blur(page)
        page.keyboard.press("Enter")
        try:
            page.wait_for_url(lambda url: _path_of(url) == _path_of(href), timeout=8_000)
        except PlaywrightTimeout:
            screen.add(name, False, f"Enter with {how}: still on {urlparse(page.url).path}")
            return
        seen.append(how)
    screen.add(name, True, f"opened row {state['active'] + 1} with " + " and with ".join(seen))
    page.goto(inbox, wait_until="load", timeout=NAV_TIMEOUT_MS)
    _settle(page)


FIND_JS = """() => {
  const a = document.activeElement;
  const label = a && a.labels && a.labels[0] ? a.labels[0].textContent.trim() : '';
  return {search: !!a && a.matches('input[type=search]'), label, value: a ? (a.value || '') : ''};
}"""


def check_find_key(page: Page, screen: Screen) -> None:
    """Follow-ups 92 and 561: `/` puts focus in the find field ("Find on this page") without
    typing the slash; Escape leaves it."""
    name = FIND_CHECK
    _blur(page)
    page.keyboard.press("/")
    page.wait_for_timeout(100)
    now = page.evaluate(FIND_JS)
    ok = now["search"] and now["label"] == "Find on this page" and now["value"] == ""
    detail = (
        f"focus in find={now['search']}, its label {now['label'][:40]!r},"
        f" slash typed into it={now['value'] != ''}"
    )
    if now["search"]:
        page.keyboard.press("Escape")
        page.wait_for_timeout(100)
        left = not page.evaluate(FIND_JS)["search"]
        ok = ok and left
        detail += f", Escape left it={left}"
    screen.add(name, ok, detail)
    _blur(page)


REVIEW_QUEUE_CHECK = "home: review queue line"
# app/page.tsx ReviewQueueLine: one of four lines, then (when documents at Needs review
# outnumber the open tasks) how many have no task.
REVIEW_QUEUE_STATES = {
    "unknown": re.compile(r"^This Intake API doesn\u2019t count review tasks"),
    "empty": re.compile(r"^No review task is open\.$"),
    "claimed": re.compile(r"^([0-9]+) tasks? (?:is|are) open, all held by reviewers now", re.ASCII),
    "free": re.compile(r"^([0-9]+) tasks? open, (all|[0-9]+) free to claim now\.", re.ASCII),
}
UNTASKED = re.compile(
    r"^([0-9]+) documents? at Needs review (?:has|have) no task the queue offers", re.ASCII
)
NO_FIGURE = "\u2013"  # app/page.tsx: a count the API didn't send is shown as an en dash

REVIEW_QUEUE_JS = """() => {
  const spoken = (el) => {
    const c = el.cloneNode(true);
    c.querySelectorAll('[aria-hidden="true"]').forEach((n) => n.remove());
    return (c.textContent || '').replace(/\\s+/g, ' ').trim();
  };
  const section = document.querySelector('section[aria-labelledby="review-queue-heading"]');
  const figure = [...document.querySelectorAll('main a[href="/documents?position=needs_review"]')]
    .find((a) => !(section && section.contains(a)));
  const number = figure ? figure.querySelector('span') : null;
  const panel = document.querySelector('section[aria-labelledby="documents-heading"]');
  return {
    present: !!section,
    lines: section ? [...section.querySelectorAll('p')].map(spoken) : [],
    review_link: !!section && !!section.querySelector('a[href="/review"]'),
    needs_review: number ? number.textContent.trim() : null,
    panel: panel ? spoken(panel).slice(0, 200) : null,
    panel_alert: !!panel && !!panel.querySelector('[role=alert]'),
  };
}"""


def check_review_queue_line(
    context: BrowserContext, base: str, screen: Screen, path: str = "/"
) -> None:
    """Follow-up 340, read only: the home page's "Review queue" line is one of its four states
    and agrees with the Needs review figure: documents at Needs review beyond the open tasks are
    named as having no task (and none when there are none). The state seen is recorded, so a run
    says which of the four were seen."""
    name = REVIEW_QUEUE_CHECK
    scratch = Screen(path, urljoin(base, path), "interaction")
    page = _fresh(context, scratch)
    _copy_errors(scratch, screen)
    if page is None:
        screen.add(name, None, f"the page did not open ({scratch.navigation_error or 'sign-in'})")
        return
    try:
        state = page.evaluate(REVIEW_QUEUE_JS)
    finally:
        page.close()
    if not state["present"]:
        why = (
            "the documents panel failed to load"
            if state["panel_alert"]
            else "no documents yet"
            if state["panel"] and "No documents yet" in state["panel"]
            else "the page has no review queue line"
        )
        screen.add(name, None, f"not shown: {why}")
        return
    lines = state["lines"]
    main = lines[0] if lines else ""
    kind = next((k for k, rx in REVIEW_QUEUE_STATES.items() if rx.search(main)), None)
    screen.facts["review_queue_state"] = kind
    if kind is None:
        screen.add(name, False, "the line is none of the four states")
        return
    problems = []
    open_tasks = 0
    match = REVIEW_QUEUE_STATES[kind].search(main)
    if kind in ("claimed", "free") and match:
        open_tasks = int(match.group(1))
        if kind == "free" and match.group(2) != "all" and int(match.group(2)) > open_tasks:
            problems.append("more tasks free than open")
    if kind == "free" and not state["review_link"]:
        problems.append("free tasks but no link to /review")
    untasked_lines = [m for m in (UNTASKED.search(x) for x in lines[1:]) if m]
    shown = int(untasked_lines[0].group(1)) if untasked_lines else 0
    figure = state["needs_review"]
    if kind == "unknown":
        if untasked_lines:
            problems.append("an untasked count without task counts")
    elif figure == NO_FIGURE and not problems:
        screen.add(name, None, f"state {kind}; the API sent no Needs review count to compare with")
        return
    elif figure is None or not re.fullmatch(r"[0-9]+", figure):
        problems.append("no Needs review figure to compare with")
    else:
        expected = max(0, int(figure) - open_tasks)
        if shown != expected:
            problems.append(
                f"Needs review {figure}, {open_tasks} open tasks: {expected} without a task"
                f" expected, {shown} shown"
            )
    words = {"unknown": "API without task counts", "empty": "no task open"}
    seen = words.get(kind, f"{kind}, {open_tasks} open")
    screen.add(
        name,
        not problems,
        "; ".join(problems) or f"state {seen}; {shown} documents at Needs review without a task",
    )


PROVIDER_CHECK = "provider pause line"
# app/runs/evals.ts providerMark: each state in words (the symbol is aria-hidden).
PROVIDER_WORDS = {
    "paused": ": paused",
    "probing": ": pause over, one call is testing it",
    "pause_ended": ": pause over, the next call tests it",
}
NONE_PAUSED = "Model providers: none paused"
PROVIDER_LIST = 'ul[aria-label="Model providers with a pause not yet cleared"]'

PROVIDER_LINE_JS = """([sel, nonePaused]) => {
  const spoken = (el) => {
    const c = el.cloneNode(true);
    c.querySelectorAll('[aria-hidden="true"]').forEach((n) => n.remove());
    return (c.textContent || '').replace(/\\s+/g, ' ').trim();
  };
  const heading = document.getElementById('summary-heading');
  const panel = heading ? heading.closest('section') : null;
  const list = panel ? panel.querySelector(sel) : null;
  return {
    panel: !!panel,
    none: !!panel && [...panel.querySelectorAll('p')].some((p) => spoken(p) === nonePaused),
    items: list ? [...list.querySelectorAll('li')].map((li) => ({
      text: spoken(li), time: !!li.querySelector('time'),
    })) : null,
  };
}"""


def api_url_problem(api: str) -> str | None:
    """Why `--api-url` is refused, or None: the rule of apps/web/src/lib/config.ts for
    INTAKE_API_URL (http or https, no user or password, no query, no fragment)."""
    try:
        url = urlparse(api)
        _ = url.port  # a bad port raises here
    except ValueError:
        return "--api-url is not a URL"
    if url.scheme not in ("http", "https") or not url.hostname:
        return "--api-url must be an http(s) URL with a host"
    if url.username is not None or url.password is not None:
        return "--api-url must not carry a user name or password"
    if url.query or url.fragment or api.rstrip("/").endswith(("?", "#")):
        return "--api-url must not carry a query or fragment"
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is answered as the 3xx it is, never followed (to another host or path)."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


# No proxy from the environment (the probe is for the API the web app uses, on its own host),
# and no redirect followed.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
READY_MAX_BYTES = 65_536


def _api_get(
    api: str, route: str, max_bytes: int, body_on_503: bool = False, hint: bool = True
) -> tuple[dict[str, Any] | None, str]:
    """GET one API route (relative, with its query): its JSON object, or why not. Plain urllib,
    outside the browser, so no session cookie of the run goes with it. Whatever the peer sends
    (not HTTP, a redirect, a body too deep or not JSON) is a reason, never an exception out of
    the check."""
    problem = api_url_problem(api)
    if problem is not None:
        return None, problem
    url = urljoin(api, route)
    shown = "/" + route.split("?")[0]
    try:
        try:
            with _OPENER.open(url, timeout=10) as response:
                raw = response.read(max_bytes)
        except urllib.error.HTTPError as err:
            if 300 <= err.code < 400:
                return None, f"{shown} answered a redirect (HTTP {err.code}), not followed"
            if not (body_on_503 and err.code == 503):
                return None, f"{shown} answered HTTP {err.code}"
            raw = err.read(max_bytes)
    except (OSError, ValueError, http.client.HTTPException) as err:
        tail = "; pass --api-url" if hint else ""
        return None, f"the API at {api} did not answer ({type(err).__name__}){tail}"
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return None, f"{shown} did not answer readable JSON"
    return (body if isinstance(body, dict) else None), f"{shown} answered no object"


def _ready(api: str, hint: bool = True) -> tuple[dict[str, Any] | None, str]:
    """GET the API's /healthz/ready: its body, or why not. The probe needs no session and holds
    no tenant data. 503 (database down) still has a body. `hint`: say "pass --api-url" when it
    does not answer (only useful when the flag was not given)."""
    return _api_get(api, "healthz/ready", READY_MAX_BYTES, body_on_503=True, hint=hint)


def _providers(body: dict[str, Any]) -> list[tuple[str, str]] | None:
    raw = body.get("providers")
    if not isinstance(raw, list):
        return None
    out = []
    for entry in raw:
        if isinstance(entry, dict) and isinstance(entry.get("provider"), str):
            out.append((entry["provider"], str(entry.get("state"))))
    return sorted(out)


def check_provider_line(
    context: BrowserContext,
    base: str,
    api: str,
    screen: Screen,
    path: str = "/runs",
    api_given: bool = False,
) -> None:
    """Follow-up 105, read only: the API's /healthz/ready and the /runs provider line agree.
    No provider in a pause: /runs says "Model providers: none paused" and readiness is not
    degraded by a provider. Each provider listed: /runs names it with its state in words
    (paused with the time it ends; probing; pause ended), and a paused or probing one makes
    readiness `degraded`. Readiness is read before and after the page; when the two reads
    differ the state moved during the check, a skip. The states seen are recorded (row 105
    asks for each of paused, probing and pause ended to be seen)."""
    name = PROVIDER_CHECK
    before, why = _ready(api, hint=not api_given)
    # Which API answered (follow-up 105 review): /healthz/ready carries no identity and
    # /whoami needs a credential, so the URL. A pass against another API than the web app's
    # shows here and in the record's `api_url`.
    screen.facts["provider_api"] = api
    if before is None:
        screen.add(name, None, why)
        return
    scratch = Screen(path, urljoin(base, path), "interaction")
    page = _fresh(context, scratch)
    _copy_errors(scratch, screen)
    if page is None:
        screen.add(name, None, f"/runs did not open ({scratch.navigation_error or 'sign-in'})")
        return
    try:
        line = page.evaluate(PROVIDER_LINE_JS, [PROVIDER_LIST, NONE_PAUSED])
    finally:
        page.close()
    after, _ = _ready(api, hint=not api_given)
    listed = _providers(before)
    if after is None or _providers(after) != listed:
        screen.add(name, None, "the providers' state changed during the check; run it again")
        return
    if listed is None:
        screen.add(name, None, "/healthz/ready could not read the providers (providers null)")
        return
    screen.facts["provider_states_seen"] = sorted({state for _, state in listed})
    if not line["panel"]:
        screen.add(name, False, "/runs has no summary panel")
        return
    problems = []
    if not listed:
        if not line["none"] or line["items"]:
            problems.append(f"no provider paused, but /runs does not say {NONE_PAUSED!r}")
    elif line["items"] is None:
        problems.append(f"{len(listed)} providers listed by the API, no provider list on /runs")
    else:
        texts = line["items"]
        for provider, state in listed:
            want = provider + PROVIDER_WORDS.get(state, f": {state}")
            item = next((t for t in texts if t["text"].startswith(want)), None)
            if item is None:
                problems.append(f"{provider} not shown as {state}")
            elif state in ("paused", "pause_ended") and not item["time"]:
                problems.append(f"{provider} {state} without its time")
        if len(texts) != len(listed):
            problems.append(f"{len(texts)} providers on /runs, {len(listed)} from the API")
    degrading = any(state in ("paused", "probing") for _, state in listed)
    if degrading and before.get("status") == "ok":
        problems.append("a provider is paused or probing but readiness is ok")
    if not degrading and before.get("status") == "degraded" and before.get("object_store") == "ok":
        problems.append("readiness degraded with no provider paused or probing")
    summary = ", ".join(f"{p} {s}" for p, s in listed) or "none paused"
    screen.add(
        name,
        not problems,
        "; ".join(problems) or f"{summary}; readiness {before.get('status')}",
    )


ACCURACY_CHECK = "accuracy panel agrees with the API"
EVAL_PAGE_SIZE = 10  # lib/runs.ts EVAL_PAGE_SIZE (a test pins it): the panel's first page
EVALS_ROUTE = "runs/evals"  # eval_results.py: router prefix /runs, GET /evals
EVALS_MAX_BYTES = 1_048_576
# app/runs/evals.ts: the marks a result carries, in words (the symbol is aria-hidden).
LABELS_UNAUDITED_WORDS = "Labels unaudited"
LABELS_AUDITED_WORDS = "Labels audited"
WITHDRAWN_WORDS = "Withdrawn: no longer a current result"
UNDEFINED_RATE = "Undefined: a repeat scored nothing"  # accuracy-panel.tsx Rate, a null rate

# Each result card of the panel (accuracy-panel.tsx ResultCard): its result id (the heading's
# id is `eval-<id>`), the run id the heading shows (its own text, not the sr-only suffix), the
# "Field accuracy" figure as spoken, and the visible marks. Nothing else of the page is read.
ACCURACY_PANEL_JS = r"""() => {
  const spoken = (el) => {
    const c = el.cloneNode(true);
    c.querySelectorAll('[aria-hidden="true"]').forEach((n) => n.remove());
    return (c.textContent || '').replace(/\s+/g, ' ').trim();
  };
  const seen = (el) => typeof el.checkVisibility !== 'function'
    || el.checkVisibility({visibilityProperty: true, opacityProperty: true});
  const heading = document.getElementById('accuracy-heading');
  const panel = heading ? heading.closest('section') : null;
  if (!panel) return {panel: false, cards: []};
  const cards = [...panel.querySelectorAll('article[aria-labelledby^="eval-"]')].map((card) => {
    const h = document.getElementById(card.getAttribute('aria-labelledby'));
    const own = h ? [...h.childNodes].filter((n) => n.nodeType === 3)
      .map((n) => n.data).join('').trim() : '';
    // accuracy-panel.tsx Rate: <dd><span><span><span.font-mono>{percent}</span> <span>(mean
    // n/d)</span></span><span>repeats ...</span>...</span></dd>, or the undefined line first.
    let figure = null;
    for (const dt of card.querySelectorAll('dt')) {
      if (spoken(dt) !== 'Field accuracy' || !dt.nextElementSibling) continue;
      const first = dt.nextElementSibling.querySelector(':scope > span > :first-child');
      const mean = first ? first.querySelector(':scope > .font-mono') : null;
      const fraction = mean ? mean.nextElementSibling : null;
      figure = {first: first ? spoken(first) : null, mean: mean ? spoken(mean) : null,
                fraction: fraction ? spoken(fraction) : null};
      break;
    }
    const list = card.querySelector('ul[aria-label="What this result is"]');
    const marks = list ? [...list.querySelectorAll('li')].filter(seen).map(spoken) : [];
    return {id: card.getAttribute('aria-labelledby').slice(5), run_id: own, figure: figure,
            marks: marks};
  });
  return {panel: true, cards: cards};
}"""


def percent_text(value: float) -> str:
    """app/runs/evals.ts `percent`: Intl en-GB percent, one decimal, half away from zero."""
    scaled = Decimal(repr(value)) * 100
    return f"{scaled.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}%"


def _withdrawn(item: dict[str, Any]) -> bool:
    """app/runs/evals.ts `withdrawal`: any value other than null in either field is withdrawn."""
    return item.get("withdrawn_at") is not None or item.get("withdrawn_reason") is not None


def _eval_items(body: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    items = body.get("items") if body is not None else None
    if not isinstance(items, list) or not all(
        isinstance(i, dict) and isinstance(i.get("id"), str) and isinstance(i.get("run_id"), str)
        for i in items
    ):
        return None
    return items


def _expected_figure(item: dict[str, Any]) -> dict[str, str] | None:
    """The mean's percentage and its `(mean n/d)` as the panel prints them; None for a rate the
    record leaves undefined (accuracy-panel.tsx Rate)."""
    rate = item.get("field_accuracy")
    if rate is None:
        return None
    mean = rate["mean"]
    return {
        "mean": percent_text(float(mean["value"])),
        "fraction": f"(mean {int(mean['num'])}/{int(mean['den'])})",
    }


def _figure_problems(item: dict[str, Any], figure: dict[str, Any] | None) -> list[str]:
    """Each part compared for equality with its own element, never as a substring of the cell
    (6.7% inside 66.7%, or a repeat's figure, must not match: wave 27 review M1)."""
    run = item["run_id"]
    if figure is None:
        return [f"{run}: no Field accuracy figure"]
    want = _expected_figure(item)
    if want is None:
        return [] if figure["first"] == UNDEFINED_RATE else [f"{run}: {UNDEFINED_RATE!r} not shown"]
    out = []
    if figure["mean"] != want["mean"]:
        out.append(f"{run}: Field accuracy mean is not {want['mean']!r}")
    if figure["fraction"] != want["fraction"]:
        out.append(f"{run}: Field accuracy fraction is not {want['fraction']!r}")
    return out


def _mark_problems(item: dict[str, Any], marks: list[str], withdrawn: bool) -> list[str]:
    run = item["run_id"]
    out = []
    if item.get("labels_audited") is False and LABELS_UNAUDITED_WORDS not in marks:
        out.append(f"{run}: labels unaudited, but no visible {LABELS_UNAUDITED_WORDS!r} mark")
    if item.get("labels_audited") is True and LABELS_AUDITED_WORDS not in marks:
        out.append(f"{run}: labels audited, but no visible {LABELS_AUDITED_WORDS!r} mark")
    if withdrawn and WITHDRAWN_WORDS not in marks:
        out.append(f"{run}: withdrawn, but shown without the {WITHDRAWN_WORDS!r} mark")
    if not withdrawn and WITHDRAWN_WORDS in marks:
        out.append(f"{run}: marked withdrawn, but the API has it current")
    return out


def _card_problems(
    item: dict[str, Any], card: dict[str, Any], withdrawn: bool
) -> tuple[list[str], bool]:
    """The card's problems, and whether its Field accuracy figure matched."""
    out = []
    if card["run_id"] != item["run_id"]:
        out.append(f"{item['run_id']}: the card's heading names another run")
    figure = _figure_problems(item, card["figure"])
    return out + figure + _mark_problems(item, card["marks"], withdrawn), not figure


def _with_query(path: str, extra: str) -> str:
    return path + ("&" if "?" in path else "?") + extra


def _read_panel(
    context: BrowserContext, base: str, target: str, screen: Screen
) -> dict[str, Any] | str:
    """The panel as ACCURACY_PANEL_JS reads it, or why the page did not open."""
    scratch = Screen(target, urljoin(base, target), "interaction")
    page = _fresh(context, scratch)
    _copy_errors(scratch, screen)
    if page is None:
        return f"{target} did not open ({scratch.navigation_error or 'sign-in'})"
    try:
        return page.evaluate(ACCURACY_PANEL_JS)
    finally:
        page.close()


def check_accuracy_panel(
    context: BrowserContext,
    base: str,
    api: str,
    screen: Screen,
    api_given: bool,
    path: str = "/runs",
) -> None:
    """The /runs accuracy panel against the API's GET /runs/evals, read only (wave 27). Both
    lists are the first page of EVAL_PAGE_SIZE, newest run first. Default view: every current
    result is shown once as its own card, with its run id, its field accuracy as the panel
    formats it (the mean's percentage and its exact fraction, each compared whole) and, for
    unaudited labels, a visible "Labels unaudited" mark; a withdrawn result is either not shown
    (the panel's design) or marked withdrawn; no card the API doesn't list, and no result shown
    twice. With `withdrawn=1`, each withdrawn result on the API's first page is shown marked
    withdrawn. The API is read before and after; a list that changed in between is a skip.
    Recorded: the run ids seen (from the API's items), the percentages matched, a count of
    cards the API doesn't list; no page text."""
    name = ACCURACY_CHECK
    if not api_given:
        screen.add(name, None, "no --api-url given: the published results are read from it")
        return
    screen.facts["accuracy_api"] = api
    route = f"{EVALS_ROUTE}?limit={EVAL_PAGE_SIZE}"
    every_route = route + "&include_withdrawn=true"
    current_body, why = _api_get(api, route, EVALS_MAX_BYTES, hint=False)
    every_body, why_every = _api_get(api, every_route, EVALS_MAX_BYTES, hint=False)
    current, every = _eval_items(current_body), _eval_items(every_body)
    if current is None or every is None:
        body, reason = (current_body, why) if current is None else (every_body, why_every)
        screen.add(name, None, reason if body is None else f"/{EVALS_ROUTE}: items not readable")
        return
    by_id = {i["id"]: i for i in every} | {i["id"]: i for i in current}
    shown_ids = {i["id"] for i in current if not _withdrawn(i)}
    withdrawn = {i["id"]: i for i in every if _withdrawn(i)}
    views = {"default": path}
    if withdrawn:
        views["withdrawn"] = _with_query(path, "withdrawn=1")
    read: dict[str, dict[str, Any]] = {}
    for view, target in views.items():
        got = _read_panel(context, base, target, screen)
        if isinstance(got, str):
            screen.add(name, None, got)
            return
        read[view] = got
    after_current, _ = _api_get(api, route, EVALS_MAX_BYTES, hint=False)
    after_every, _ = _api_get(api, every_route, EVALS_MAX_BYTES, hint=False)
    if _eval_items(after_current) != current or _eval_items(after_every) != every:
        screen.add(name, None, "the published results changed during the check; run it again")
        return
    if not read["default"]["panel"]:
        screen.add(name, False, f"{path} has no accuracy panel (#accuracy-heading)")
        return
    problems: list[str] = []
    figure_ok: dict[str, bool] = {}
    unlisted = 0
    for view, panel in read.items():
        ids = [c["id"] for c in panel["cards"]]
        for card_id in sorted({i for i in ids if ids.count(i) > 1}):
            known = by_id.get(card_id)
            problems.append(
                f"{known['run_id'] if known else 'a card the API does not list'}:"
                f" shown {ids.count(card_id)} times ({view} view)"
            )
    cards = {c["id"]: c for c in read["default"]["cards"]}
    for item in current:
        if _withdrawn(item):
            continue  # the API lists no withdrawn result without include_withdrawn
        card = cards.get(item["id"])
        if card is None:
            problems.append(f"{item['run_id']}: not shown")
            continue
        found, figure_ok[item["id"]] = _card_problems(item, card, withdrawn=False)
        problems += found
    for card_id, card in cards.items():
        if card_id in shown_ids:
            continue
        if card_id in withdrawn:
            problems += _card_problems(withdrawn[card_id], card, withdrawn=True)[0]
        else:
            unlisted += 1  # counted only: its text is not the API's, so not recorded
    if unlisted:
        problems.append(f"{unlisted} cards shown that the API does not list")
    withdrawn_seen: list[str] = []
    if "withdrawn" in read:
        listed = {c["id"]: c for c in read["withdrawn"]["cards"]}
        for item in withdrawn.values():
            card = listed.get(item["id"])
            if card is None:
                problems.append(f"{item['run_id']}: withdrawn, missing from the withdrawn view")
            else:
                withdrawn_seen.append(item["run_id"])
                problems += _card_problems(item, card, withdrawn=True)[0]
    # Run ids from the API's items, and the percentages matched: no page text (wave 27).
    screen.facts["accuracy_panel"] = {
        "run_ids_seen": [i["run_id"] for i in current if i["id"] in cards],
        "unlisted_cards": unlisted,
        # Only runs whose figure matched; null for a rate the record leaves undefined.
        "field_accuracy_matched": {
            i["run_id"]: (_expected_figure(i) or {}).get("mean")
            for i in current
            if figure_ok.get(i["id"])
        },
        "withdrawn_run_ids_seen": sorted(withdrawn_seen),
    }
    if not shown_ids and not withdrawn and not cards:
        screen.add(name, True, "the API lists no published result and the panel shows none")
        return
    summary = f"{len(shown_ids)} current results shown as the API gives them"
    if withdrawn:
        summary += f"; {len(withdrawn)} withdrawn, each hidden or marked"
    screen.add(name, not problems, _list(problems) if problems else summary)


HIDDEN_CHECK = "hidden tab stops polling (simulated)"
POLL_ROUTE = "/documents/poll"  # lib/poll-request.ts POLL_PATH (a test pins it)
INBOX_POLL_MS = 15_000  # lib/poll.ts INBOX_POLL_MS (a test pins it)
HIDDEN_WAIT_MS = INBOX_POLL_MS + 2_000  # past the check the inbox schedules on load
SHOWN_WAIT_MS = 5_000
PAUSED_TEXT = "Automatic checks are paused while this tab is hidden."
POLLING_TEXT = re.compile(r"Checks for changes every [0-9]+ seconds?\.", re.ASCII)

# Playwright gives no way to hide a tab in headless Chrome that this tool relies on: the
# author's tries (another tab in front, a minimised window, Page.setWebLifecycleState) left
# `document.visibilityState` "visible", an untraced observation with no record. So the check
# stubs the property in the page, before its scripts run, and fires `visibilitychange` itself:
# the app's own handler and timers run, the browser's own signal doesn't. Every poll the page
# starts (a `fetch` of the poll route) and each hide and show are timed in the page, with one
# clock (`performance.now()`), so no time is compared across processes.
VISIBILITY_STUB = """(() => {
  let hidden = false;
  const get = (v) => ({configurable: true, get: () => v()});
  Object.defineProperty(Document.prototype, 'visibilityState',
    get(() => (hidden ? 'hidden' : 'visible')));
  Object.defineProperty(Document.prototype, 'hidden', get(() => hidden));
  const polls = [];
  window.__browserCheckPolls = polls;
  const fetch = window.fetch;
  window.fetch = function (input, init) {
    try {
      const raw = typeof input === 'string' || input instanceof URL ? input : input.url;
      if (new URL(raw, location.href).pathname === %s) polls.push(performance.now());
    } catch (e) {}
    return fetch.apply(this, arguments);
  };
  window.__browserCheckHide = (h) => {
    hidden = h;
    const at = performance.now();
    document.dispatchEvent(new Event('visibilitychange'));
    return at;
  };
})()"""

POLL_LINE_JS = """([paused, polling]) => {
  const rx = new RegExp(polling);
  const ps = [...document.querySelectorAll('main p')];
  const text = (p) => (p.textContent || '').replace(/\\s+/g, ' ').trim();
  return {
    paused: ps.some((p) => text(p).includes(paused)),
    polling: ps.some((p) => rx.test(text(p))),
  };
}"""


def check_hidden_tab(
    context: BrowserContext, base: str, screen: Screen, path: str = "/documents"
) -> None:
    """Follow-up 313, simulated (see VISIBILITY_STUB): on the inbox, a tab made hidden says its
    checks are paused and sends no poll for longer than the inbox's interval; shown again it
    checks at once and says it polls. Read only: the polls are GETs the page makes itself."""
    name = HIDDEN_CHECK
    scratch = Screen(path, urljoin(base, path), "interaction")
    page = context.new_page()
    Watch(page, scratch)
    polls_after = "(t) => window.__browserCheckPolls.filter((p) => p >= t).length"
    try:
        page.add_init_script(VISIBILITY_STUB.replace("%s", json.dumps(POLL_ROUTE)))
        if not open_screen(page, scratch):
            screen.add(
                name, None, f"the inbox did not open ({scratch.navigation_error or 'sign-in'})"
            )
            return
        before = page.evaluate(POLL_LINE_JS, [PAUSED_TEXT, POLLING_TEXT.pattern])
        if not before["polling"]:
            screen.add(name, False, "the inbox shows no 'Checks for changes every …' line")
            return
        hidden_at = page.evaluate("() => window.__browserCheckHide(true)")
        page.wait_for_timeout(300)
        paused = page.evaluate(POLL_LINE_JS, [PAUSED_TEXT, POLLING_TEXT.pattern])["paused"]
        page.wait_for_timeout(max(HIDDEN_WAIT_MS - 300, 0))
        # A poll the hide aborted was started before it: only polls started after count.
        while_hidden = page.evaluate(polls_after, hidden_at)
        shown_at = page.evaluate("() => window.__browserCheckHide(false)")
        deadline = time.monotonic() + SHOWN_WAIT_MS / 1000
        while time.monotonic() < deadline and not page.evaluate(polls_after, shown_at):
            page.wait_for_timeout(100)
        caught_up = bool(page.evaluate(polls_after, shown_at))
        page.wait_for_timeout(300)
        back = page.evaluate(POLL_LINE_JS, [PAUSED_TEXT, POLLING_TEXT.pattern])
        ok = paused and while_hidden == 0 and caught_up and not back["paused"]
        screen.add(
            name,
            ok,
            f"hidden {HIDDEN_WAIT_MS / 1000:.0f} s: paused line={paused}, polls sent"
            f" {while_hidden}; shown again: a poll within {SHOWN_WAIT_MS / 1000:.0f} s="
            f"{caught_up}, paused line gone={not back['paused']} (visibility stubbed in the"
            " page, not the browser's own)",
        )
    finally:
        with contextlib.suppress(PlaywrightError):
            page.close()
        _copy_errors(scratch, screen)


OUTLINES_CHECK = "review outlines drawn"
OUTLINES_JS = """() => {
  const img = document.querySelector('main img');
  const summary = document.querySelector('[data-outline-summary]');
  const r = img ? img.getBoundingClientRect() : null;
  const boxes = [...document.querySelectorAll('[data-field-box]')].map((b) => {
    const x = b.getBoundingClientRect();
    return r ? (x.left >= r.left - 1 && x.top >= r.top - 1 && x.right <= r.right + 1
      && x.bottom <= r.bottom + 1 && x.width > 0 && x.height > 0) : false;
  });
  const text = summary ? (summary.textContent || '') : '';
  return {
    summary: !!summary,
    boxes: boxes.length,
    outside: boxes.filter((ok) => !ok).length,
    listed: summary ? summary.querySelectorAll('ol[aria-label^="Outlined lines"] li').length : 0,
    refused: !!(summary && summary.querySelector('[data-outline-refused]')),
    loading: text.includes('Loading the page layout'),
    absent: text.includes('No field outlines:'),
    failed: !!(summary && summary.querySelector('[role=alert]')),
    nowhere: /is on no line/.test(text) || text.includes('on no line of this page'),
    // The viewer's states before a selection reaches it: the prompt, or a value not printed.
    prompt: text.includes('Choose') && text.includes('Show on page'),
    not_printed: text.includes('not printed, so there is nothing to outline'),
  };
}"""


def check_review_outlines(page: Page, screen: Screen, shots: Path | None = None) -> None:
    """Follow-up 299, on a claimed task (so behind --allow-writes): the first "Show on page"
    pressed, the outlines drawn match the lines the summary names, each inside the page image;
    or the summary says why none is drawn (the image's shape differs from the layout's, follow-up
    411; the value on no line; no layout). Whether an outline sits on its line needs eyes: with
    screenshots on, the page image and its outlines are saved as `review-outlines.png`. No value
    or line text is recorded."""
    name = OUTLINES_CHECK
    show = page.locator("main button:not([disabled])", has_text="Show on page")
    if show.count() == 0:
        screen.add(name, None, "the task has no field with an enabled Show on page button")
        return

    def settled() -> dict[str, Any]:
        # The layout loaded (or failed): the summary no longer says it is loading.
        deadline = time.monotonic() + 10
        state = page.evaluate(OUTLINES_JS)
        while time.monotonic() < deadline and (not state["summary"] or state["loading"]):
            page.wait_for_timeout(200)
            state = page.evaluate(OUTLINES_JS)
        return state

    settled()
    button = show.first.element_handle()
    button.click()
    settled()
    page.wait_for_timeout(200)  # the outlines render with the summary
    s = page.evaluate(OUTLINES_JS)
    pressed = button.get_attribute("aria-pressed") == "true"
    screen.facts["review_outlines"] = {k: s[k] for k in ("boxes", "listed", "refused", "nowhere")}
    if shots is not None:
        with contextlib.suppress(PlaywrightError):
            shots.mkdir(parents=True, exist_ok=True)
            target = shots / "review-outlines.png"
            page.locator("main img").first.locator("xpath=..").screenshot(path=str(target))
            screen.facts["review_outlines_screenshot"] = _shown(target)
    if not pressed:
        screen.add(name, False, 'Show on page pressed, but it is not aria-pressed="true"')
    elif not s["summary"]:
        screen.add(name, False, "no outline summary beside the page image")
    elif s["prompt"] or s["not_printed"]:
        which = "the Choose prompt" if s["prompt"] else "the not-printed line"
        screen.add(name, False, f"the summary still shows {which}: the selection did not reach it")
    elif s["loading"]:
        screen.add(name, False, "the layout was still loading after 10 s")
    elif s["absent"]:
        screen.add(name, None, "this generation has no layout, so no outlines")
    elif s["failed"]:
        screen.add(name, False, "the page layout couldn't be read (the viewer's error state)")
    elif s["refused"]:
        screen.add(
            name,
            s["boxes"] == 0,
            "not outlined: the image's shape differs from the layout's"
            + ("" if s["boxes"] == 0 else f", yet {s['boxes']} outlines drawn"),
        )
    elif s["nowhere"] and s["boxes"] == 0:
        # Nothing to compare: the value is on no line (or only on another page).
        screen.add(name, None, "the value is on no line of this page; nothing to check")
    elif s["boxes"] == 0 and s["listed"] == 0:
        screen.add(name, False, "nothing drawn or named, and the summary gives no reason")
    else:
        ok = s["boxes"] == s["listed"] and s["outside"] == 0
        screen.add(
            name,
            ok,
            f"{s['boxes']} outlines drawn, {s['listed']} lines named, {s['outside']} outside"
            " the image (whether each sits on its line needs eyes)",
        )


# --- the superseded task (follow-up 95), with --allow-writes -----------------------------------

REPROCESS_CHECK = "review: the claimed task's document reprocessed"
REFUSED_CHECK = "review: Approve on a superseded task is refused"
RELOAD_CHECK = "review: Reload shows the superseded outcome"
SUPERSEDE_CHECKS = (REPROCESS_CHECK, REFUSED_CHECK, RELOAD_CHECK)
# app/review/review-workbench.tsx (a test pins each to the source).
CONFLICT_TITLE = "This task can\u2019t be changed"
SUPERSEDED_BODY = "This task was already superseded."
SUPERSEDED_OUTCOME = "Closed by a reprocess of the document, not decided by a person"
SUPERSEDED_WORD = "Superseded"  # lib/status.ts TASK_STATUS_MARK.superseded.label
RESULT_LINK = "Open the document\u2019s result page"
# app/documents/[id]/result-actions.tsx.
REPROCESS_BUTTON = "Reprocess\u2026"
REPROCESS_CONFIRM = re.compile(r"^Reprocess: ")
REPROCESS_STARTS = re.compile(r"This starts generation ([0-9]+)\.", re.ASCII)
REPROCESS_QUEUED = re.compile(
    r"Reprocess queued: generation ([0-9]+) starts with (parse|extraction)\.", re.ASCII
)
REPROCESS_REFUSED = "Not done"
REPROCESS_WAIT_S = 20
ACTION_TIMEOUT_MS = 5_000  # a click in the superseded flow (Approve, Reload task, Next task)

# The task on /review as the workbench shows it: its status word (the heading's mark), its
# generation, the result page link, Approve, the notice and the outcome. Words of the app's own
# copy only; the filename and values are never read out.
TASK_STATE_JS = """(linkText) => {
  // Text without its aria-hidden parts (a mark's symbol, the notice's cross).
  const words = (el) => {
    if (!el) return null;
    const copy = el.cloneNode(true);
    copy.querySelectorAll('[aria-hidden=true]').forEach((n) => n.remove());
    return (copy.textContent || '').replace(/\\s+/g, ' ').trim();
  };
  const h = document.getElementById('task-heading');
  if (!h) return {task: false};
  const art = h.closest('article') || document;
  const dt = [...art.querySelectorAll('dt')].find((d) => d.textContent.trim() === 'Generation');
  const gen = dt && dt.nextElementSibling ? dt.nextElementSibling.textContent.trim() : '';
  const link = [...art.querySelectorAll('a')].find((a) => a.textContent.trim() === linkText);
  const approve = [...art.querySelectorAll('button')]
    .find((b) => /^Approve\\b/.test((b.textContent || '').trim()));
  const alert = document.querySelector('section[role=alert][aria-labelledby=notice-heading]');
  const heading = alert ? alert.querySelector('#notice-heading') : null;
  const reload = alert ? [...alert.querySelectorAll('button')]
    .find((b) => (b.textContent || '').trim() === 'Reload task') : null;
  const outcome = document.querySelector('section[aria-labelledby=outcome-heading]');
  return {
    task: true,
    mark: words(h.lastElementChild) || '',
    generation: /^[0-9]+$/.test(gen) ? Number(gen) : null,
    href: link ? link.getAttribute('href') : null,
    approve: !!approve && !approve.disabled,
    alert_title: words(heading),
    alert_body: heading ? (words(heading.nextElementSibling) || '') : '',
    reload: !!reload && !reload.disabled,
    outcome_heading: outcome ? words(outcome.querySelector('h3')) : null,
    outcome_text: outcome ? words(outcome.querySelector('p')) : null,
    status_line: [...document.querySelectorAll('[role=status]')]
      .map((s) => words(s)).filter((t) => t).join(' | '),
  };
}"""


def _task_state(page: Page) -> dict[str, Any]:
    return page.evaluate(TASK_STATE_JS, RESULT_LINK)


def _wait_state(page: Page, ready: Any, seconds: float) -> dict[str, Any]:
    deadline = time.monotonic() + seconds
    state = _task_state(page)
    while time.monotonic() < deadline and not ready(state):
        page.wait_for_timeout(250)
        state = _task_state(page)
    return state


def _reprocess(
    context: BrowserContext, base: str, href: str, generation: int, screen: Screen
) -> tuple[int | None, str]:
    """On the document's result page: Reprocess…, then the confirm panel's button, only when the
    panel says it starts generation `generation + 1`. Returns the generation the notice names
    (None when it was refused or not sent) and what happened, in the app's words."""
    scratch = Screen(href, urljoin(base, href), "interaction")
    page = context.new_page()
    Watch(page, scratch)
    try:
        if not open_screen(page, scratch):
            return None, f"the result page did not open ({scratch.navigation_error or 'sign-in'})"
        opener = page.get_by_role("button", name=REPROCESS_BUTTON, exact=True)
        if opener.count() != 1:
            return None, f"{opener.count()} buttons named {REPROCESS_BUTTON!r} on the result page"
        opener.click()
        confirm = page.get_by_role("button", name=REPROCESS_CONFIRM)
        confirm.first.wait_for(state="visible", timeout=5_000)
        panel = page.locator("[role=group]", has=confirm.first).first.inner_text()
        starts = REPROCESS_STARTS.search(panel)
        if starts is None or int(starts.group(1)) != generation + 1:
            page.get_by_role("button", name="Cancel", exact=True).click()
            return None, (
                f"the confirm panel starts generation {starts.group(1) if starts else '?'}, not"
                f" {generation + 1}: the document moved; cancelled, nothing sent"
            )
        choice = confirm.first.inner_text().strip()
        flow = screen.facts.setdefault("superseded_flow", {})
        flow.update(
            document=href,
            task_generation=generation,
            reprocess_choice=choice,
            reprocess_pressed=True,  # set before the click: from here a reprocess may land
            new_generation=None,
        )
        confirm.first.click()
        deadline = time.monotonic() + REPROCESS_WAIT_S
        said = ""
        while time.monotonic() < deadline:
            said = " | ".join(
                t.strip() for t in page.locator("[role=status]").all_inner_texts() if t.strip()
            )
            if REPROCESS_QUEUED.search(said) or REPROCESS_REFUSED in said:
                break
            page.wait_for_timeout(250)
        queued = REPROCESS_QUEUED.search(said)
        flow["new_generation"] = int(queued.group(1)) if queued else None
        if queued is None:
            return None, f"{choice!r} pressed; the page said {_clip(said) or 'nothing'}"
        return int(queued.group(1)), f"{choice!r}: generation {queued.group(1)} queued"
    finally:
        _copy_errors(scratch, screen)
        with contextlib.suppress(PlaywrightError):
            page.close()


def _same_document(href: str | None, own: str) -> bool:
    """The task's result link names the run's own upload (`/documents/<id>`, by path)."""
    if not href:
        return False
    return urlparse(href).path.rstrip("/") == urlparse(own).path.rstrip("/")


def _step_failed(screen: Screen, name: str, err: BaseException, after: tuple[str, ...]) -> None:
    screen.add(name, False, f"{_error_text(err)}, after a reprocess was sent")
    _not_reached(screen, after, f"{name!r} broke")


# How long an open task's Approve may stay disabled while the claim settles (a first value).
APPROVE_SETTLE_S = 10


def check_superseded(
    context: BrowserContext, page: Page, screen: Screen, base: str, own: str
) -> None:
    """Follow-up 95 on the run's own upload (`own`, its `/documents/<id>`) and only on it: the
    review page's task must be that document's, else nothing is pressed. Its document is
    reprocessed from the result page (one write: a new generation; the API closes the open task
    as superseded in the same transaction), then Approve on the review page, still showing the
    task, must be refused with the 409 "already superseded", and Reload task must show the
    superseded outcome. Approve is pressed only after the result page said the next generation
    was queued, so the API can't take it as a decision (the task is no longer open). Each check
    is recorded once: an error in a step after the reprocess lands on that step's check."""
    state = _task_state(page)
    if not state["task"]:
        _not_reached(screen, SUPERSEDE_CHECKS, "no task on the review page (an empty queue?)")
        return
    if not _same_document(state["href"], own):
        _not_reached(
            screen,
            SUPERSEDE_CHECKS,
            "the claimed task is for another document, not the run's own upload; nothing pressed",
        )
        return
    if state["mark"] == "Open" and not state["approve"]:
        # The claim (Next task) can still be settling when the heading appears: the workbench
        # keeps Approve disabled while its transition is pending. Wait for it, bounded, before
        # deciding there is nothing to supersede (seen live in browser-check-20261230-021337-ebba).
        deadline = time.monotonic() + APPROVE_SETTLE_S
        while not state["approve"] and time.monotonic() < deadline:
            page.wait_for_timeout(250)
            state = _task_state(page)
    if state["mark"] != "Open" or not state["approve"]:
        _not_reached(
            screen,
            SUPERSEDE_CHECKS,
            f"the claimed task is {state['mark'] or 'unmarked'}, Approve"
            f" {'enabled' if state['approve'] else 'not enabled'}: nothing to supersede",
        )
        return
    if state["generation"] is None:
        screen.add(REPROCESS_CHECK, False, "the task shows no generation")
        _not_reached(screen, SUPERSEDE_CHECKS[1:], "the task could not be read")
        return
    generation = state["generation"]
    try:
        new, said = _reprocess(context, base, state["href"], generation, screen)
    except (PlaywrightError, *SHAPE_ERRORS) as err:
        sent = (screen.facts.get("superseded_flow") or {}).get("reprocess_pressed")
        screen.add(
            REPROCESS_CHECK,
            False,
            _error_text(err) + (", after the confirm was pressed" if sent else ""),
        )
        _not_reached(screen, SUPERSEDE_CHECKS[1:], "the reprocess step broke; Approve not pressed")
        return
    if new != generation + 1:
        screen.add(REPROCESS_CHECK, False, said)
        _not_reached(screen, SUPERSEDE_CHECKS[1:], "no reprocess confirmed, so Approve not pressed")
        return
    screen.add(REPROCESS_CHECK, True, f"task at generation {generation}; {said}")
    try:
        page.get_by_role("button", name=re.compile(r"^Approve\b")).first.click(
            timeout=ACTION_TIMEOUT_MS
        )
        refused = _wait_state(
            page, lambda s: s["alert_title"] is not None or "Approved." in s["status_line"], 20
        )
    except (PlaywrightError, *SHAPE_ERRORS) as err:
        _step_failed(screen, REFUSED_CHECK, err, (RELOAD_CHECK,))
        return
    if "Approved." in refused["status_line"]:
        screen.add(REFUSED_CHECK, False, "Approve went through: the API decided the task")
        _not_reached(screen, (RELOAD_CHECK,), "the task was approved")
        return
    title, body = refused["alert_title"], refused["alert_body"]
    screen.add(
        REFUSED_CHECK,
        title == CONFLICT_TITLE and body == SUPERSEDED_BODY and refused["reload"],
        f"notice {_clip(title or 'none')!r}: {_clip(body)!r};"
        f" Reload task {'offered' if refused['reload'] else 'not offered'}",
    )
    if not refused["reload"]:
        _not_reached(screen, (RELOAD_CHECK,), "the notice offers no Reload task")
        return
    try:
        page.locator("section[role=alert]").get_by_role("button", name="Reload task").click(
            timeout=ACTION_TIMEOUT_MS
        )
        shown = _wait_state(page, lambda s: s["outcome_heading"] is not None, 15)
    except (PlaywrightError, *SHAPE_ERRORS) as err:
        _step_failed(screen, RELOAD_CHECK, err, ())
        return
    problems = []
    if SUPERSEDED_WORD not in (shown["outcome_heading"] or ""):
        problems.append(f"outcome heading {shown['outcome_heading']!r}")
    if not (shown["outcome_text"] or "").startswith(SUPERSEDED_OUTCOME):
        problems.append("no 'closed by a reprocess' line")
    if shown["mark"] != SUPERSEDED_WORD:
        problems.append(f"task heading marked {shown['mark']!r}")
    if shown["approve"]:
        problems.append("Approve still offered")
    if shown["alert_title"] is not None:
        problems.append("the notice still shown")
    screen.add(
        RELOAD_CHECK,
        not problems,
        "; ".join(problems)
        or f"marked {SUPERSEDED_WORD} in words, outcome '{SUPERSEDED_OUTCOME}', no Approve",
    )


NO_OWN_TASK = "the run's upload has no review task (needs the parse, extract and validate workers)"


def _claim_shown_or_next(page: Page) -> None:
    """The review page's task: the one shown, else Next task pressed as `browser-check` (a task
    this reviewer already holds comes back first) and its answer awaited."""
    if page.locator("#task-heading").count():
        return
    name = page.locator("#reviewer")
    if name.count() == 1 and name.is_visible() and name.input_value() == "":
        name.fill(REVIEWER_NAME)
    page.get_by_role("button", name=re.compile(r"^Next task")).first.click(
        timeout=ACTION_TIMEOUT_MS
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if (
            page.locator("#task-heading").count()
            or page.get_by_text("No documents need review").count()
        ):
            return
        page.wait_for_timeout(250)


def run_superseded(
    context: BrowserContext, base: str, screen: Screen, review_path: str = "/review"
) -> None:
    """With --allow-writes, after check_upload_write: the superseded flow on the run's own
    upload, if it reached Needs review (so it has a review task); else three skips."""
    own = screen.facts.get("uploaded_document")
    words = screen.facts.get("upload_status_words") or []
    if not own:
        _not_reached(screen, SUPERSEDE_CHECKS, "the run's upload did not happen")
        return
    if not words or words[-1] != "Needs review":
        last = words[-1] if words else "none seen"
        _not_reached(screen, SUPERSEDE_CHECKS, f"{NO_OWN_TASK}; its last status: {last}")
        return
    review = Screen(review_path, urljoin(base, review_path), "interaction")
    page = _fresh(context, review)
    try:
        if page is None:
            _not_reached(screen, SUPERSEDE_CHECKS, "the review page did not open")
            return
        _claim_shown_or_next(page)
        check_superseded(context, page, screen, base, own)
    finally:
        _copy_errors(review, screen)
        if page is not None:
            with contextlib.suppress(PlaywrightError):
                page.close()


# --- the outlines on the run's own CORD upload (follow-up 299), --sign-in --allow-writes -------

OWN_OUTLINES_CHECK = "review outlines drawn (run's own CORD upload)"
OWN_OUTLINES_SHOT = "review-outlines-own.png"
OWN_POLL_S = 5.0  # between reloads of the upload's result page while the new generation runs
OWN_MAX_FIELDS = 40  # "Show on page" buttons tried at most, in the panel's order
# Positions (lib/status.ts POSITION_LABEL) after which the generation has no review task.
OWN_SETTLED_ELSEWHERE = ("Accepted", "Rejected", "Delivered")
NEEDS_REVIEW = "Needs review"
# components/document-result.tsx's Status section: its Position, Stage status and Generation
# rows, in the app's words (a mark's aria-hidden symbol left out). No receipt text is read.
RESULT_STATUS_JS = """() => {
  const s = document.querySelector('section[aria-labelledby=status-heading]');
  if (!s) return null;
  const words = (el) => {
    if (!el) return '';
    const copy = el.cloneNode(true);
    copy.querySelectorAll('[aria-hidden=true]').forEach((n) => n.remove());
    return (copy.textContent || '').replace(/\\s+/g, ' ').trim();
  };
  const row = {};
  s.querySelectorAll('dt').forEach((dt) => { row[words(dt)] = words(dt.nextElementSibling); });
  const gen = row['Generation'] || '';
  return {
    position: row['Position'] || null,
    stage_status: row['Stage status'] || null,
    generation: /^[0-9]+$/.test(gen) ? Number(gen) : null,
  };
}"""


def _status_word(state: dict[str, Any] | None) -> str:
    if state is None:
        return "no Status section"
    word = f"generation {state['generation']}: {state['position'] or '?'}"
    stage = state["stage_status"] or ""
    return word if not stage or stage.startswith("OK") else f"{word} ({stage})"


def _wait_generation(
    context: BrowserContext,
    base: str,
    own: str,
    generation: int,
    timeout_s: float,
    seen: list[str],
    screen: Screen,
) -> str | None:
    """Reloads the run's upload's result page every OWN_POLL_S until `generation` is at Needs
    review (None), or says why it won't be within `timeout_s` (a reason for a skip: a slow or
    stopped pipeline, or a generation that settled without review). `seen` gets each new
    status word."""
    scratch = Screen(own, urljoin(base, own), "interaction")
    page = context.new_page()
    Watch(page, scratch)
    try:
        deadline = time.monotonic() + timeout_s
        while True:
            page.goto(urljoin(base, own), wait_until="load", timeout=NAV_TIMEOUT_MS)
            state = page.evaluate(RESULT_STATUS_JS)
            word = _status_word(state)
            if not seen or seen[-1] != word:
                seen.append(word)
            if state is not None and state["generation"] is not None:
                gen, position = state["generation"], state["position"] or ""
                stage = state["stage_status"] or ""
                if gen > generation:
                    return f"the upload moved on to generation {gen}; nothing outlined"
                if gen == generation and position == NEEDS_REVIEW:
                    return None
                if gen == generation and position in OWN_SETTLED_ELSEWHERE:
                    return (
                        f"generation {generation} reached {position}, not {NEEDS_REVIEW}: no"
                        " review task to outline on"
                    )
                if gen == generation and stage.startswith("Failed"):
                    return f"generation {generation} failed at a stage ({stage}); no review task"
            left = deadline - time.monotonic()
            if left <= 0:
                return (
                    f"generation {generation} did not reach {NEEDS_REVIEW} within"
                    f" {timeout_s:.0f} s (--write-timeout; last seen {word}): a second model"
                    " call on the extract worker's provider, or the workers not running"
                )
            page.wait_for_timeout(min(OWN_POLL_S, left) * 1000)
    finally:
        _copy_errors(scratch, screen)
        with contextlib.suppress(PlaywrightError):
            page.close()


def _outline_state(page: Page) -> dict[str, Any]:
    """The viewer's summary once the layout is no longer loading (at most 10 s), and 200 ms
    for the outlines to render with it."""
    deadline = time.monotonic() + 10
    state = page.evaluate(OUTLINES_JS)
    while time.monotonic() < deadline and (not state["summary"] or state["loading"]):
        page.wait_for_timeout(200)
        state = page.evaluate(OUTLINES_JS)
    page.wait_for_timeout(200)
    return page.evaluate(OUTLINES_JS)


def own_outline_verdict(s: dict[str, Any], pressed: bool) -> tuple[bool | None, str]:
    """The pressed field's outlines judged: a failure only for outlines drawn wrongly (outside
    the image, not one per named line, or none for a value the layout holds) or a viewer that
    didn't take the press; a skip when there is honestly nothing to outline."""
    if not pressed:
        return False, 'Show on page pressed, but it is not aria-pressed="true"'
    if not s["summary"]:
        return False, "no outline summary beside the page image"
    if s["prompt"]:
        return False, "the summary still shows the Choose prompt: the selection did not reach it"
    if s["loading"]:
        return False, "the layout was still loading after 10 s"
    if s["absent"]:
        return None, "this generation has no layout, so no outlines"
    if s["failed"]:
        return False, "the page layout couldn't be read (the viewer's error state)"
    if s["refused"]:
        if s["boxes"]:
            return False, f"not outlined (the image's shape differs), yet {s['boxes']} drawn"
        return None, (
            "not outlined: the page image's shape differs from the layout's (follow-up 411);"
            " nothing drawn to check"
        )
    if s["boxes"] == 0 and s["listed"] > 0:
        return False, (
            f"Show on page drew nothing for a value the layout holds on {s['listed']} named"
            f" line{'s' if s['listed'] != 1 else ''}"
        )
    if s["boxes"] == 0:
        return False, "nothing drawn or named, and the summary gives no reason"
    if s["outside"] or s["boxes"] != s["listed"]:
        return False, (
            f"{s['boxes']} outlines drawn, {s['listed']} lines named, {s['outside']} outside"
            " the image"
        )
    return True, (
        f"{s['boxes']} outline{'s' if s['boxes'] != 1 else ''} drawn inside the image, one per"
        " named line (whether each sits on its line needs eyes)"
    )


def check_own_outlines(
    page: Page, screen: Screen, own: str, generation: int, shots: Path | None = None
) -> None:
    """On /review in the run's own tenant, the task shown (or Next task's): only if it is the
    run's upload at `generation`. Each enabled "Show on page" is pressed in turn until one
    names a line on this page (fields not printed, or on no line, are passed over); that one's
    outlines are judged by own_outline_verdict. Counts only are recorded, no value or line."""
    name = OWN_OUTLINES_CHECK
    facts = screen.facts.setdefault("own_outlines", {})
    state = _task_state(page)
    if not state["task"]:
        screen.add(name, None, "no task on the review page (the queue handed none out)")
        return
    if not _same_document(state["href"], own):
        screen.add(name, None, "the task shown is for another document, not the run's own upload")
        return
    if state["generation"] != generation:
        screen.add(
            name,
            None,
            f"the run's upload's task shown is at generation {state['generation']}, not"
            f" {generation}",
        )
        return
    with contextlib.suppress(PlaywrightTimeout):
        page.wait_for_function(
            "() => { const i = [...document.querySelectorAll('main img')];"
            " return i.length > 0 && i.every((x) => x.complete); }",
            timeout=20_000,
        )
    widths = page.evaluate(
        "() => [...document.querySelectorAll('main img')].map((i) => i.naturalWidth)"
    )
    if not widths or not all(w > 0 for w in widths):
        screen.add(name, False, f"the task's page image did not load (naturalWidth {widths})")
        return
    show = page.locator("main button:not([disabled])", has_text="Show on page")
    count = min(show.count(), OWN_MAX_FIELDS)
    if count == 0:
        screen.add(name, None, "the task has no field with an enabled Show on page button")
        return
    _outline_state(page)  # the layout loaded (or failed) before the first press
    tried = 0
    s: dict[str, Any] = {}
    pressed = False
    for i in range(count):
        button = show.nth(i).element_handle()
        button.click()
        s = _outline_state(page)
        pressed = button.get_attribute("aria-pressed") == "true"
        tried += 1
        if not (pressed and (s["not_printed"] or (s["nowhere"] and s["boxes"] == 0))):
            break
    else:
        facts.update(fields_tried=tried, outlines=0, lines_named=0, outside=0)
        screen.add(
            name,
            None,
            f"no field's value is on a line of this page ({tried} fields tried): nothing to"
            " outline",
        )
        return
    facts.update(
        fields_tried=tried, outlines=s["boxes"], lines_named=s["listed"], outside=s["outside"]
    )
    if shots is not None:
        with contextlib.suppress(PlaywrightError):
            shots.mkdir(parents=True, exist_ok=True)
            target = shots / OWN_OUTLINES_SHOT
            page.locator("main img").first.locator("xpath=..").screenshot(path=str(target))
            facts["screenshot"] = _shown(target)
    ok, why = own_outline_verdict(s, pressed)
    screen.add(name, ok, f"{why}; field {tried} of {count} with Show on page")


def run_own_outlines(
    context: BrowserContext,
    base: str,
    screen: Screen,
    timeout_s: float,
    shots: Path | None = None,
    review_path: str = "/review",
) -> None:
    """After the superseded flow in the run's own tenant: wait (at most `timeout_s`) for the
    reprocessed generation of the run's upload to reach Needs review, open /review (the task
    shown, else Next task as `browser-check`: a second claim) and check the outlines there on
    a real CORD photo (follow-up 299). Recorded: `facts.own_outlines`."""
    own = screen.facts.get("uploaded_document")
    flow = screen.facts.get("superseded_flow") or {}
    new = flow.get("new_generation")
    reprocessed = any(c.name == REPROCESS_CHECK and c.status == "pass" for c in screen.checks)
    if not own:
        screen.add(OWN_OUTLINES_CHECK, None, "not reached: the run's upload did not happen")
        return
    if not reprocessed or not isinstance(new, int):
        screen.add(
            OWN_OUTLINES_CHECK,
            None,
            "not reached: the superseded flow queued no new generation of the run's upload",
        )
        return
    seen: list[str] = []
    screen.facts["own_outlines"] = {
        "document": urlparse(own).path,
        "generation": new,
        "status_seen": seen,
    }
    why = _wait_generation(context, base, own, new, timeout_s, seen, screen)
    if why is not None:
        screen.add(OWN_OUTLINES_CHECK, None, why)
        return
    review = Screen(review_path, urljoin(base, review_path), "interaction")
    page = _fresh(context, review)
    try:
        if page is None:
            why = review.navigation_error or "a sign-in redirect"
            screen.add(OWN_OUTLINES_CHECK, None, f"the review page did not open ({why})")
            return
        _claim_shown_or_next(page)
        # Each on its own: a fault in one is not the other's.
        guarded(screen, OWN_OUTLINES_CHECK, check_own_outlines, page, screen, own, new, shots)
        guarded(screen, ADD_ON_SAVE_CHECK, check_add_on_save, page, screen, own, new, shots)
    finally:
        _copy_errors(review, screen)
        if page is not None:
            with contextlib.suppress(PlaywrightError):
                page.close()


# --- add-ons in the review form (follow-ups 974, 995) -----------------------------------------

ADD_ON_FORM_CHECK = "review form: add-ons added and removed, nothing saved"
ADD_ON_SAVE_CHECK = "review form: add-ons saved (run's own CORD upload)"
ADD_ON_SAVE_SHOT = "review-add-ons-saved.png"
ADD_ON_TEXT = "browser-check"  # what the checks type as names: never a document's text
ADD_ON_PRICE = "1"
TOO_LONG = "9" * 300  # over the receipt schema's bound for a price (64 characters): refused
EDITED_WORDS = "Edited in review"  # lib/status.ts EDITED_MARK.label
REFUSED_TITLE = "The change was refused"
NARROW = {"width": 375, "height": 800}

# The form's rows by the ids receipt-panel.tsx gives their controls (draft.ts removeId,
# addAddOnId, ADD_LINE_ID). Counts, ids and the form's own labels only: never a value.
ADD_ON_FORM_JS = r"""() => {
  const form = document.querySelector('main form:has(input[id^="field-"])');
  if (!form) return { editing: false };
  const ids = (re) => [...form.querySelectorAll('[id]')].map((e) => e.id).filter((i) => re.test(i));
  const lines = ids(/^line-\d+-remove$/).length;
  const addOns = Array.from({ length: lines }, (_, i) =>
    ids(new RegExp(`^line-${i}-add-on-\\d+-remove$`)).length);
  const inputs = [...form.querySelectorAll('table input[id^="line-"]')];
  const words = { name: 'name', quantity: 'quantity', unit_price: 'unit price', price: 'price' };
  const mislabelled = inputs.filter((e) => {
    const m = /^line-(\d+)-(?:add-on-(\d+)-)?([a-z_]+)$/.exec(e.id);
    if (!m) return true;
    const want = `Line ${Number(m[1]) + 1} `
      + (m[2] === undefined ? '' : `add-on ${Number(m[2]) + 1} `) + words[m[3]];
    return e.labels.length !== 1 || e.labels[0].textContent.trim() !== want;
  }).map((e) => e.id);
  const table = inputs.length ? inputs[0].closest('table') : null;
  const active = document.activeElement;
  return {
    editing: true,
    lines,
    add_ons: addOns,
    mislabelled,
    clipped_px: table ? Math.max(0, table.scrollWidth - table.parentElement.clientWidth) : 0,
    focus: !active || active === document.body ? null : (active.id || active.tagName),
    invalid: [...form.querySelectorAll('[aria-invalid="true"]')].map((e) => e.id),
    unexplained: [...form.querySelectorAll('[aria-invalid="true"]')].filter((e) => {
      const why = document.getElementById(e.getAttribute('aria-describedby') || '');
      return !why || !why.textContent.trim() || why.closest('td') !== e.closest('td');
    }).map((e) => e.id),
  };
}"""

# After a save: the lines (row header "N") and add-ons ("Line N add-on M") that hold the check's
# own names, with the columns whose cell is marked as edited.
ADD_ON_SAVED_JS = r"""([own, edited]) => {
  const rows = [...document.querySelectorAll('main table tr:has(> th[scope="row"])')];
  return rows.flatMap((r) => {
    const m = /(?:Line )?(\d+)(?: add-on (\d+))?$/.exec(r.querySelector('th').textContent.trim());
    const cells = [...r.querySelectorAll('td')];
    if (!m || !cells.length || !cells[0].textContent.includes(own)) return [];
    const kept = cells[0].textContent.match(new RegExp(own + ' ([a-z]+)'));
    const cols = ['name', 'quantity', 'unit price', 'price'];
    return [{
      line: Number(m[1]), add_on: m[2] ? Number(m[2]) : null, which: kept ? kept[1] : '',
      edited: cells.flatMap((c, i) => (c.textContent.includes(edited) ? [cols[i]] : [])),
    }];
  });
}"""


class _Steps:
    """What went wrong in a form flow, step by step, so one record names every fault."""

    def __init__(self, page: Page) -> None:
        self.page = page
        self.bad: list[str] = []

    def state(self) -> dict[str, Any]:
        self.page.wait_for_timeout(100)  # React renders the row and moves the focus
        state: dict[str, Any] = self.page.evaluate(ADD_ON_FORM_JS)
        return state

    def expect(self, ok: bool, problem: str) -> None:
        if not ok:
            self.bad.append(problem)

    def press(self, selector: str) -> None:
        """A button by its id, with the keyboard, as the focus rules are for."""
        self.page.locator(selector).focus(timeout=ACTION_TIMEOUT_MS)
        self.page.keyboard.press("Enter")


def _open_edit_form(page: Page) -> str | None:
    """Presses Edit fields; why not, when the form can't be opened."""
    edit = page.locator("main button:not([disabled])", has_text="Edit fields")
    if edit.count() == 0:
        return "the task has no enabled Edit fields button"
    edit.first.click(timeout=ACTION_TIMEOUT_MS)
    page.locator('main form input[id^="field-"]').first.wait_for(timeout=ACTION_TIMEOUT_MS)
    return None


def _on_edit_button(page: Page) -> bool:
    return bool(
        page.evaluate(
            "() => document.activeElement?.tagName === 'BUTTON'"
            " && document.activeElement.textContent.includes('Edit fields')"
        )
    )


def _add_two(page: Page, steps: _Steps) -> tuple[int, int]:
    """Two add-ons under line 1 (a line added first when the receipt has none), named by the
    check. Returns (add-ons line 1 had before, lines the receipt had)."""
    before = steps.state()
    if before["lines"] == 0:
        steps.press("#add-line-item")
        page.locator("#line-0-name").fill(ADD_ON_TEXT, timeout=ACTION_TIMEOUT_MS)
    had = before["add_ons"][0] if before["lines"] else 0
    for i, word in enumerate(("first", "second")):
        steps.press("#line-0-add-add-on")
        page.locator(f"#line-0-add-on-{had + i}-name").fill(
            f"{ADD_ON_TEXT} {word}", timeout=ACTION_TIMEOUT_MS
        )
    return had, before["lines"]


def check_add_on_form(page: Page, screen: Screen) -> None:
    """On the claimed task (behind --allow-writes, as the claim is), with **no save**: two
    add-ons added under line 1, their labels, the Tab order through a row, the table inside its
    panel at 1280 px and the page inside the window at 375 px, the focus after each removal, and
    Discard, which leaves the receipt as it was and the focus on Edit fields. Nothing is sent to
    the API: Save is never pressed."""
    name = ADD_ON_FORM_CHECK
    why = _open_edit_form(page)
    if why is not None:
        screen.add(name, None, why)
        return
    steps = _Steps(page)
    at_start = steps.state()
    sent: list[str] = []  # methods of requests that could write (a Server Action is a POST)

    def watch(request: Request) -> None:
        if request.method not in ("GET", "HEAD"):
            sent.append(request.method)

    page.on("request", watch)
    had, lines = _add_two(page, steps)
    s = steps.state()
    steps.expect(s["add_ons"][0] == had + 2, "Add add-on did not add a row under line 1")
    steps.expect(not s["mislabelled"], f"inputs without their own label: {_list(s['mislabelled'])}")
    steps.expect(
        s["clipped_px"] <= 1,
        f"the line-item table is {s['clipped_px']} px wider than its panel while editing",
    )
    row = f"line-0-add-on-{had}"
    page.locator(f"#{row}-name").focus()
    walked = [f"{row}-name"]
    for _ in range(3):
        page.keyboard.press("Tab")
        walked.append(str(steps.state()["focus"]))
    want = [f"{row}-{part}" for part in ("name", "quantity", "price", "remove")]
    steps.expect(walked == want, f"Tab through an add-on goes {' > '.join(walked)}")
    page.set_viewport_size(NARROW)
    page.wait_for_timeout(200)
    over = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    page.set_viewport_size(VIEWPORT)
    steps.expect(over <= 1, f"the page is {over} px wider than a 375 px window while editing")
    # Not the last add-on: the next takes its place. Then the last: the one before, or, with
    # none left, the line's Add add-on.
    steps.press(f"#{row}-remove")
    s = steps.state()
    steps.expect(s["add_ons"][0] == had + 1, "Remove did not remove one add-on")
    steps.expect(
        s["focus"] == f"{row}-remove", f"after a removal the focus is on {s['focus'] or 'the page'}"
    )
    steps.press(f"#{row}-remove")
    s = steps.state()
    last = f"line-0-add-on-{had - 1}-remove" if had else "line-0-add-add-on"
    steps.expect(
        s["focus"] == last,
        f"after the last add-on's removal the focus is on {s['focus'] or 'the page'}",
    )
    page.locator("main form button", has_text="Discard edits").first.focus()
    page.keyboard.press("Enter")
    page.wait_for_timeout(200)
    steps.expect(_on_edit_button(page), "after Discard the focus is not on Edit fields")
    if _open_edit_form(page) is None:
        s = steps.state()
        same = (s["lines"], s["add_ons"]) == (at_start["lines"], at_start["add_ons"])
        steps.expect(same, "Discard did not leave the receipt's rows as they were")
        page.locator("main form button", has_text="Discard edits").first.click()
    page.remove_listener("request", watch)
    steps.expect(not sent, f"the form sent {len(sent)} request(s) that could write, unsaved")
    screen.facts["add_on_form"] = {"lines": lines, "add_ons_of_line_1": had}
    screen.add(
        name,
        not steps.bad,
        "; ".join(steps.bad)
        or "labels, Tab order, focus after a removal and after Discard, the table's fit at"
        " 1280 px and the page's at 375 px; nothing sent",
    )


def _save_edits(page: Page) -> None:
    page.locator('main form button[type="submit"]', has_text="Save edits").first.focus()
    page.keyboard.press("Enter")


def check_add_on_save(
    page: Page, screen: Screen, own: str, generation: int, shots: Path | None = None
) -> None:
    """In the run's own tenant, only on the run's own upload at `generation` (follow-ups 974,
    995): a too-long price on the second of two added add-ons is refused beside that input, and
    stays with it when the first is removed; corrected, the add-ons and an added line are saved;
    then an add-on is removed and saved, and last the receipt's own line before the added one,
    whose "Edited in review" marks must move up with it. **It saves edits to that task** (three
    saves); it never approves or rejects."""
    name = ADD_ON_SAVE_CHECK
    state = _task_state(page)
    if not state["task"]:
        screen.add(name, None, "no task on the review page")
        return
    if not _same_document(state["href"], own) or state["generation"] != generation:
        screen.add(name, None, "the task shown is not the run's own upload at its new generation")
        return
    why = _open_edit_form(page)
    if why is not None:
        screen.add(name, None, why)
        return
    steps = _Steps(page)
    had, lines = _add_two(page, steps)
    marks = "a receipt with no line of its own, so the Edited mark's move was not checked"
    first, second = f"line-0-add-on-{had}", f"line-0-add-on-{had + 1}"
    refused = page.get_by_text(REFUSED_TITLE)
    ok_line = page.locator('main [role="status"]', has_text=re.compile(r"Saved [0-9]+ change"))

    def saved(step: str) -> bool:
        """Waits for the save's answer; the status line clears while a save is on its way."""
        try:
            page.locator("main button:not([disabled])", has_text="Edit fields").first.wait_for(
                timeout=ACTION_TIMEOUT_MS * 2
            )
            ok_line.wait_for(timeout=ACTION_TIMEOUT_MS)
        except PlaywrightTimeout:
            steps.bad.append(f"{step} was not saved within 10 s")
            return False
        page.wait_for_timeout(200)
        steps.expect(_on_edit_button(page), f"after {step} the focus is not on Edit fields")
        return True

    def finish() -> None:
        screen.add(
            name,
            not steps.bad,
            "; ".join(steps.bad)
            or "a refused price stays beside its own add-on when another is removed; add-ons"
            f" saved and removed; {marks}",
        )

    page.locator(f"#{second}-price").fill(TOO_LONG)
    _save_edits(page)
    try:
        refused.first.wait_for(timeout=ACTION_TIMEOUT_MS * 2)
    except PlaywrightTimeout:
        steps.bad.append("a 300-character price was not refused within 10 s")
        finish()
        return
    page.wait_for_timeout(300)
    s = steps.state()
    steps.expect(s["invalid"] == [f"{second}-price"], f"marked as refused: {_list(s['invalid'])}")
    steps.expect(not s["unexplained"], "the refused input has no message in its own cell")
    steps.expect(s["focus"] == f"{second}-price", "the focus is not on the refused input")
    steps.press(f"#{first}-remove")
    s = steps.state()  # the second add-on is now where the first was
    steps.expect(
        s["invalid"] == [f"{first}-price"] and not s["unexplained"],
        f"after a removal the message is beside {_list(s['invalid']) or 'no input'}, not beside"
        " the add-on it is about",
    )
    # Put a row back after it ("second", then "third"), and a line after the receipt's last.
    page.locator(f"#{first}-price").fill(ADD_ON_PRICE)
    steps.press("#line-0-add-add-on")
    page.locator(f"#{second}-name").fill(f"{ADD_ON_TEXT} third")
    page.locator(f"#{second}-price").fill(ADD_ON_PRICE)
    steps.press("#add-line-item")
    added = steps.state()["lines"] - 1
    page.locator(f"#line-{added}-name").fill(f"{ADD_ON_TEXT} line")
    _save_edits(page)
    if saved("the first save") and _open_edit_form(page) is None:
        steps.press(f"#{first}-remove")
        _save_edits(page)
        if saved("the add-on's removal"):
            rows = page.evaluate(ADD_ON_SAVED_JS, [ADD_ON_TEXT, EDITED_WORDS])
            facts = screen.facts["add_on_save"] = {"document": urlparse(own).path, "rows": rows}
            left = [r for r in rows if r["add_on"] is not None]
            steps.expect(
                [r["which"] for r in left] == ["third"], "the add-on left is not the one kept"
            )
            if shots is not None:
                with contextlib.suppress(PlaywrightError):
                    shots.mkdir(parents=True, exist_ok=True)
                    target = shots / ADD_ON_SAVE_SHOT
                    page.locator("main form:has(table)").first.screenshot(path=str(target))
                    facts["screenshot"] = _shown(target)
            # The receipt's own last line, unmarked, goes: the check's line takes its number.
            # A mark kept by row number would now be on no row (follow-up 974). A receipt with no
            # line of its own has only added lines, all marked: nothing there would tell.
            if lines and _open_edit_form(page) is None:
                steps.press(f"#line-{added - 1}-remove")
                steps.expect(
                    steps.state()["focus"] == f"line-{added - 1}-remove",
                    "after a line's removal the focus is not on the next line's Remove",
                )
                _save_edits(page)
                if saved("the line's removal"):
                    rows = page.evaluate(ADD_ON_SAVED_JS, [ADD_ON_TEXT, EDITED_WORDS])
                    facts["rows_after_line_removal"] = rows
                    moved = [r for r in rows if r["which"] == "line"]
                    steps.expect(
                        [r["line"] for r in moved] == [added]
                        and {"name", "price"} <= set(moved[0]["edited"]),
                        f'"{EDITED_WORDS}" did not move up with the added line',
                    )
                    marks = "the Edited mark moves up with its line"
    finish()


UPLOAD_CHECK = "upload: one CORD dev PNG"
WRITE_CHECKS = (UPLOAD_CHECK, *SUPERSEDE_CHECKS, OWN_OUTLINES_CHECK, ADD_ON_SAVE_CHECK)
OWN_ONLY = (
    "only in the run's own tenant (--sign-in --allow-writes): there the reprocessed upload is"
    " the only task the queue can hand out"
)


def run_write_checks(
    context: BrowserContext,
    base: str,
    screen: Screen,
    allow_writes: bool,
    write_timeout: float,
    own_tenant: bool = False,
    shots: Path | None = None,
) -> None:
    """The writes, last: one CORD dev PNG upload, then the superseded flow on that upload, in
    the tenant `context` is signed in to (the dev tenant without --sign-in; with it, the
    tenant made for the run: sign_in.SignInRun.own_tenant_writes, `own_tenant`), and there
    only, the outlines on the reprocessed generation (follow-up 299)."""
    if not allow_writes:
        screen.add(UPLOAD_CHECK, None, "no upload without --allow-writes")
        _not_reached(
            screen,
            SUPERSEDE_CHECKS,
            "reprocessing the run's own upload is a write; run with --allow-writes",
        )
        for name in (OWN_OUTLINES_CHECK, ADD_ON_SAVE_CHECK):
            screen.add(name, None, OWN_ONLY)
        return
    guarded(
        screen, "upload: one CORD dev PNG", check_upload_write, context, base, screen, write_timeout
    )
    guarded(screen, REPROCESS_CHECK, run_superseded, context, base, screen)
    for name in SUPERSEDE_CHECKS:
        _ensure(screen, name, "the flow broke before this step")
    if not own_tenant:
        for name in (OWN_OUTLINES_CHECK, ADD_ON_SAVE_CHECK):
            screen.add(name, None, OWN_ONLY)
        return
    guarded(
        screen,
        OWN_OUTLINES_CHECK,
        run_own_outlines,
        context,
        base,
        screen,
        write_timeout,
        shots,
    )
    _ensure(screen, OWN_OUTLINES_CHECK, "the flow broke before this step")
    _ensure(screen, ADD_ON_SAVE_CHECK, "the run's own reprocessed upload was not in review")


def _copy_errors(scratch: Screen, screen: Screen) -> None:
    screen.console_errors += scratch.console_errors
    screen.page_errors += scratch.page_errors
    screen.error_responses += scratch.error_responses
    screen.failed_requests += scratch.failed_requests


def _ensure(screen: Screen, name: str, why: str) -> None:
    """A check an earlier step kept from running is a skip with its reason, never missing."""
    if not any(c.name == name for c in screen.checks):
        screen.add(name, None, f"not reached: {why}")


def run_keyboard_checks(context: BrowserContext, screen: Screen) -> None:
    """The inbox's Enter and `/` and the theme switch (follow-ups 92, 561), on a fresh page of
    the screen's inbox."""
    page = _fresh(context, screen)
    if page is None:
        for name in (FIND_CHECK, ENTER_CHECK, THEME_CHECK):
            _ensure(screen, name, "the inbox did not open")
        return
    try:
        guarded(screen, THEME_CHECK, check_theme_switch, page, screen)
        guarded(screen, FIND_CHECK, check_find_key, page, screen)
        guarded(screen, ENTER_CHECK, check_inbox_enter, page, screen)
    finally:
        with contextlib.suppress(PlaywrightError):
            page.close()


SHOWCASE_INBOX = "/documents/"


def run_showcase_interactions(context: BrowserContext, base: str) -> Screen:
    """Follow-up 561: the showcase's keys on its inbox (`j`, `k`, Enter, `/`) and the theme
    toggle; no write is possible (a static build)."""
    screen = Screen(SHOWCASE_INBOX, urljoin(base, SHOWCASE_INBOX), "showcase-interaction")
    page = _fresh(context, screen)
    if page is None:
        _ensure(screen, "inbox j/k", "the showcase inbox did not open")
    else:
        try:
            guarded(screen, "inbox j/k", check_inbox_jk, page, screen)
        finally:
            with contextlib.suppress(PlaywrightError):
                page.close()
    run_keyboard_checks(context, screen)
    return screen


def run_review_checks(
    context: BrowserContext,
    base: str,
    allow_writes: bool,
    shots: Path | None = None,
    path: str = "/review",
) -> Screen:
    """/review: the claimed task's image, its outlines and the edit form's add-ons (nothing
    saved); each a skip with its reason when it can't run (no --allow-writes: all)."""
    review = Screen(path, urljoin(base, path), "interaction")
    rpage = _fresh(context, review)
    if rpage is not None:
        guarded(
            review, "review image loads", check_review_image, rpage, review, allow_writes, shots
        )
        if allow_writes and rpage.locator("#task-heading").count():
            guarded(review, ADD_ON_FORM_CHECK, check_add_on_form, rpage, review)
        with contextlib.suppress(PlaywrightError):
            rpage.close()
    _ensure(
        review,
        OUTLINES_CHECK,
        "no task image loaded" if allow_writes else "claiming a review task is a write",
    )
    _ensure(
        review,
        ADD_ON_FORM_CHECK,
        "no review task shown" if allow_writes else "claiming a review task is a write",
    )
    return review


def run_interactions(
    context: BrowserContext,
    base: str,
    allow_writes: bool,
    write_timeout: float,
    api: str = "http://127.0.0.1:8000/",
    shots: Path | None = None,
    api_given: bool = False,
    writes_elsewhere: bool = False,
) -> Screen:
    """The app's interactions on one screen. With `writes_elsewhere` (--sign-in with
    --allow-writes) the upload and the superseded flow are left out: the caller runs them on
    this screen later, in the run's own tenant (follow-up 95)."""
    screen = Screen("/documents", urljoin(base, "/documents"), "interaction")
    page = _fresh(context, screen)
    if page is not None:
        guarded(screen, "inbox j/k", check_inbox_jk, page, screen)
        guarded(screen, "Ctrl+K palette", lambda: (_blur(page), check_palette(page, screen)))
        guarded(screen, "? opens help", check_help, page, screen)
        guarded(screen, "upload: Choose files button", check_upload_zone, page, screen)
        guarded(screen, "inbox j keeps the row in view", check_inbox_row_in_view, page, screen)
        guarded(screen, "keyboard help: focus kept and returned", check_help_focus, page, screen)
        guarded(screen, "inbox saved views", check_views, page, screen)
        guarded(screen, "inbox Older and Newer", check_paging, page, screen)
        guarded(screen, "g u goes to /runs", check_go_runs, page, screen)
        with contextlib.suppress(PlaywrightError):
            page.close()
    run_keyboard_checks(context, screen)
    run_palette_checks(context, screen)
    guarded(screen, REVIEW_QUEUE_CHECK, check_review_queue_line, context, base, screen)
    guarded(
        screen, PROVIDER_CHECK, check_provider_line, context, base, api, screen, "/runs", api_given
    )
    guarded(screen, ACCURACY_CHECK, check_accuracy_panel, context, base, api, screen, api_given)
    guarded(screen, HIDDEN_CHECK, check_hidden_tab, context, base, screen)
    review = run_review_checks(context, base, allow_writes, shots)
    guarded(screen, "upload rows kept across a move", check_upload_rows_kept, context, base, screen)
    screen.checks += review.checks
    screen.console_errors += review.console_errors
    screen.page_errors += review.page_errors
    screen.error_responses += review.error_responses
    screen.failed_requests += review.failed_requests
    if not writes_elsewhere:
        run_write_checks(context, base, screen, allow_writes, write_timeout)
    return screen


# --- the run ----------------------------------------------------------------------------------


def _git_out(*args: str) -> str | None:
    """git's raw output, or None when git is missing or fails."""
    try:
        return subprocess.run(  # noqa: S603 (git with fixed arguments)
            ["git", "--no-optional-locks", *args],  # noqa: S607
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None


def _git(*args: str) -> str:
    """git's output stripped, or "" when git is missing or fails."""
    out = _git_out(*args)
    return "" if out is None else out.strip()


# The recorders' shared tree-state rule (follow-up 612): `intake_evals.tree_state`, standard
# library only, loaded by path as `scripts/probe_ollama.py` loads it, so this tool needs no
# installed package. Its `git status` runs with `--no-optional-locks`.
TREE_STATE_FILE = REPO_ROOT / "evals" / "src" / "intake_evals" / "tree_state.py"


def _load_tree_state() -> ModuleType:
    module = sys.modules.get("intake_evals.tree_state")
    if module is None:
        spec = importlib.util.spec_from_file_location("intake_evals_tree_state", TREE_STATE_FILE)
        if spec is None or spec.loader is None:  # pragma: no cover - the file is in the repo
            raise ImportError(f"cannot load {TREE_STATE_FILE.name}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


shared_tree = _load_tree_state()
MAX_UNTRACKED: int = shared_tree.MAX_NAMED


def git_status() -> str | None:
    """`git --no-optional-locks status --porcelain=v1 -z --untracked-files=all` unstripped (a
    status code's leading space matters), or None when git is missing or fails: an empty string
    is a clean tree, so a failure must not read as one (`intake_evals.tree_state.git_status_z`)."""
    out: str | None = shared_tree.git_status_z(REPO_ROOT)
    return out


def tree_state(porcelain_z: str | None) -> dict[str, Any]:
    """The working tree beside `commit`, from `git_status()`, by the shared rule
    (`intake_evals.tree_state.tree_state`, follow-ups 523 and 612), under this record's flat keys:

    - `tree_verified`: git answered. When it didn't, every other field is None or empty
      (unknown), never a clean tree that was not checked.
    - `dirty_tracked`: a tracked file is modified, staged, deleted or renamed.
    - `untracked_count`: untracked paths; `untracked_other_count` those that are not a record.
      A record is a file directly in docs/runs/ or docs/incidents/ with a recorder's name
      (`is_record`); any other untracked path there (a `.py`, `notes.json`, a subfolder) is
      other. Records are published in a public repo, so no other untracked path is named;
      `untracked_records` names the records (other runs', at most MAX_UNTRACKED).
    - `dirty`: what differs from the commit beyond records: `dirty_tracked`, or an untracked
      path that is not a record.
    """
    block = shared_tree.tree_state(porcelain_z)
    return {
        "tree_verified": block["verified"],
        "dirty": block["dirty"],
        "dirty_tracked": block["dirty_tracked"],
        "untracked_count": block["untracked_count"],
        "untracked_other_count": block["untracked_other_count"],
        "untracked_records": list(block["untracked_records"]),
    }


def document_links(page: Page, limit: int) -> list[str]:
    hrefs = page.evaluate(
        "(sel) => [...document.querySelectorAll(sel + ' th[scope=row] a')]"
        ".map((a) => a.getAttribute('href'))",
        INBOX_ROWS,
    )
    out: list[str] = []
    for href in hrefs:
        if href and href not in out and urlparse(href).path.rstrip("/") != "/documents/upload":
            out.append(href)
    return out[:limit]


def inbox_data_note(page: Page) -> dict[str, Any]:
    """Counts only (no filenames): how many inbox rows on the first page are CORD v2 files."""
    names = page.evaluate(
        "(sel) => [...document.querySelectorAll(sel + ' th[scope=row] a')]"
        ".map((a) => a.textContent.trim())",
        INBOX_ROWS,
    )
    cord = sum(1 for n in names if CORD_NAME.match(n))
    return {
        "inbox_rows_first_page": len(names),
        "cord_named_rows": cord,
        "all_cord_named": cord == len(names),
    }


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--web-url", default="http://127.0.0.1:3000")
    p.add_argument(
        "--api-url",
        default=None,
        help="the API the web app uses (its INTAKE_API_URL; default " + DEFAULT_API_URL + "):"
        " the provider check reads its /healthz/ready (a GET with no session); only when given,"
        " the accuracy check reads its GET /runs/evals (no session either)",
    )
    p.add_argument(
        "--showcase-url", default=None, help="the static showcase build, served separately"
    )
    p.add_argument(
        "--showcase-only",
        action="store_true",
        help="check only the showcase at --showcase-url (no app and none of its interactions;"
        " the showcase's keys still run unless --screens or --no-interactions); --screens then"
        " names showcase paths",
    )
    p.add_argument(
        "--screens",
        nargs="*",
        default=None,
        help="paths to check instead of the app's screens (no document pages added)",
    )
    p.add_argument("--max-documents", type=int, default=2, help="/documents/<id> pages to check")
    p.add_argument(
        "--no-interactions",
        action="store_true",
        help="skip the app's interactions and the showcase's keys",
    )
    p.add_argument(
        "--allow-writes",
        action="store_true",
        help="upload one CORD dev PNG and claim one review task; if that upload reached review,"
        " reprocess the run's own upload, never any other document (with workers running: one"
        " model call on the configured provider, and a clean result can be accepted and delivered"
        " to the tenant's webhooks or Sheets; README.md says exactly what is written). With"
        " --sign-in the upload and the reprocess happen in the tenant made for the run, signed in"
        " as its account: the upload goes through the running workers for that tenant, on"
        " whatever provider the extract worker has, and the run then waits (up to"
        " --write-timeout) for the reprocessed generation to reach review, a second model call on"
        " that provider, and claims its task to check the outlines on the CORD photo",
    )
    p.add_argument(
        "--write-timeout",
        type=float,
        default=120.0,
        help="seconds to watch the uploaded row (with --sign-in, also the most seconds to wait"
        " for its reprocessed generation to reach review)",
    )
    p.add_argument("--record-dir", type=Path, default=DEFAULT_RECORD_DIR)
    p.add_argument("--screenshot-dir", type=Path, default=DEFAULT_SCREENSHOT_DIR)
    p.add_argument("--no-screenshots", action="store_true")
    p.add_argument("--headed", action="store_true", help="show the browser window (debugging)")
    p.add_argument(
        "--sign-in",
        action="store_true",
        help="make two accounts for the run (intake-tenants, intake-users), read the app's"
        " screens signed in and run the sign-in checks (sign_in.py)",
    )
    p.add_argument(
        "--web-requires-sign-in",
        action="store_true",
        help="with --sign-in: the web server runs with INTAKE_WEB_REQUIRE_SIGN_IN=1 (checked)",
    )
    p.add_argument(
        "--first-tenant",
        type=UUID,
        default=None,
        help="with --sign-in: the first account's tenant, whose documents the cross-tenant"
        " check reads (default: the local-dev tenant)",
    )
    p.add_argument(
        "--api-dir",
        type=Path,
        default=REPO_ROOT / "apps" / "api",
        help="with --sign-in: where the operator CLIs run (`uv run --no-sync`)",
    )
    args = p.parse_args(argv)
    args.api_url_given = args.api_url is not None
    if args.api_url is None:
        args.api_url = DEFAULT_API_URL
    if args.showcase_only and not args.showcase_url:
        p.error("--showcase-only needs --showcase-url")  # exits 2
    problem = api_url_problem(args.api_url)
    if problem is not None:
        p.error(problem)  # exits 2
    import sign_in  # imports this module: loaded late

    sign_in.check_args(p, args)
    return args


def new_context(
    browser: Browser, theme: str, cookies: list[dict[str, Any]] | None = None
) -> BrowserContext:
    context = browser.new_context(viewport=VIEWPORT, color_scheme=theme, reduced_motion="reduce")
    context.add_init_script(theme_script(theme))
    if cookies:
        context.add_cookies(cookies)  # type: ignore[arg-type]
    return context


def check_build(
    browser: Browser,
    base: str,
    build: str,
    paths: list[str],
    add_documents: bool,
    max_documents: int,
    shots: Path | None,
    data_note: dict[str, Any],
    screens: list[Screen] | None = None,
    first_run: bool = False,
    cookies: list[dict[str, Any]] | None = None,
    header_check: HeaderCheck | None = None,
) -> list[Screen]:
    """Checks each path, appending to `screens` as it goes (a run that breaks part way keeps
    the screens done). With `first_run`, a connection error on the first navigation is a
    `SetupError`: the web app isn't there, so nothing would be checked (review L7)."""
    screens = [] if screens is None else screens
    light = new_context(browser, "light", cookies)
    dark = new_context(browser, "dark", cookies)
    queue = list(paths)
    index_paths = {"/documents", "/documents/"}
    first = first_run
    try:
        while queue:
            path = queue.pop(0)
            screen = Screen(path, urljoin(base, path), build)
            page = None
            try:
                page = check_screen(light, dark, screen, shots, header_check)
                if page is not None and add_documents and path in index_paths:
                    links = document_links(page, max_documents)
                    queue[0:0] = links
                    screen.facts["document_pages_added"] = len(links)
                    if build == "app":
                        data_note.update(inbox_data_note(page))
            except PlaywrightError as err:  # this screen fails; the next is still checked (M3)
                screen.add("screen checks completed", False, _error_text(err))
            finally:
                if page is not None:
                    with contextlib.suppress(PlaywrightError):
                        page.close()
            if first and _CONNECTION_ERROR.search(screen.navigation_error):
                raise SetupError(
                    f"the web app is not reachable at {base}: {screen.navigation_error}"
                )
            first = False
            screens.append(screen)
    finally:
        light.close()
        dark.close()
    return screens


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    started = datetime.now(UTC)
    run_id = f"browser-check-{started:%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    shots = None if args.no_screenshots else args.screenshot_dir / run_id
    web = args.web_url.rstrip("/") + "/"
    custom = args.screens is not None
    app_paths = args.screens if custom else APP_SCREENS
    data_note: dict[str, Any] = {}
    screens: list[Screen] = []
    withheld: Any = None  # sign_in.Withheld with --sign-in
    if args.sign_in:
        import sign_in  # imports this module: loaded late

        withheld = sign_in.Withheld()
        SCRUBBERS.append(withheld.scrub)  # every result text, before it is clipped
    try:
        return _main(
            args, run_id, started, shots, web, custom, app_paths, data_note, screens, withheld
        )
    finally:
        if withheld is not None:
            SCRUBBERS.remove(withheld.scrub)


def _main(
    args: argparse.Namespace,
    run_id: str,
    started: datetime,
    shots: Path | None,
    web: str,
    custom: bool,
    app_paths: list[str],
    data_note: dict[str, Any],
    screens: list[Screen],
    withheld: Any,
) -> int:
    version: str | None = None
    error: str | None = None
    run: Any = None  # sign_in.SignInRun with --sign-in
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=not args.headed)
            except PlaywrightError as err:
                print(
                    f"Chrome could not be started (this tool never downloads a browser): {err}",
                    file=sys.stderr,
                )
                return 2
            try:
                version = browser.version
                if args.sign_in:
                    run = _prepare_sign_in(browser, web, run_id, args, withheld)
                if args.showcase_only:
                    check_build(
                        browser,
                        args.showcase_url.rstrip("/") + "/",
                        "showcase",
                        args.screens if custom else SHOWCASE_SCREENS,
                        not custom,
                        args.max_documents,
                        shots,
                        {},
                        screens,
                        first_run=True,
                    )
                else:
                    cookies = None
                    header = None
                    if run is not None:
                        screens.append(run.first_sign_in(browser, web, shots))
                        cookies = run.first_cookies or None
                        header = run.header_check(run.accounts["first"])
                    if run is None or cookies:
                        check_build(
                            browser,
                            web,
                            "app",
                            app_paths,
                            not custom,
                            args.max_documents,
                            shots,
                            data_note,
                            screens,
                            first_run=run is None,
                            cookies=cookies,
                            header_check=header,
                        )
                    signed_in_ok = run is None or bool(cookies)
                    # Follow-up 95: with --sign-in the writes run in the run's own tenant, after
                    # the sign-in cases (its account's first session is ended by them).
                    own_writes = run is not None and args.allow_writes
                    interaction: Screen | None = None
                    if not args.no_interactions and signed_in_ok:
                        context = new_context(browser, "light", cookies)
                        try:
                            interaction = run_interactions(
                                context,
                                web,
                                args.allow_writes,
                                args.write_timeout,
                                args.api_url.rstrip("/") + "/",
                                shots,
                                args.api_url_given,
                                writes_elsewhere=own_writes,
                            )
                            screens.append(interaction)
                        finally:
                            context.close()
                    if run is not None and cookies:
                        try:
                            screens += run.run(browser, web, shots)
                            if own_writes and interaction is not None:
                                guarded(
                                    interaction,
                                    UPLOAD_CHECK,
                                    run.own_tenant_writes,
                                    browser,
                                    web,
                                    interaction,
                                    args.write_timeout,
                                    shots,
                                )
                        finally:
                            if own_writes and interaction is not None:
                                for name in WRITE_CHECKS:
                                    _ensure(interaction, name, "the sign-in cases broke first")
                    elif run is not None:
                        run.notes.append("the first sign-in failed, so no other check ran")
                if args.showcase_url and not args.showcase_only:
                    showcase = args.showcase_url.rstrip("/") + "/"
                    check_build(
                        browser,
                        showcase,
                        "showcase",
                        SHOWCASE_SCREENS,
                        True,
                        args.max_documents,
                        shots,
                        {},
                        screens,
                    )
                # The showcase's keys (follow-up 561): not with --screens (only those paths).
                if args.showcase_url and not args.no_interactions and not custom:
                    context = new_context(browser, "light")
                    try:
                        screens.append(
                            run_showcase_interactions(context, args.showcase_url.rstrip("/") + "/")
                        )
                    finally:
                        context.close()
            finally:
                try:
                    browser.close()
                finally:
                    if run is not None:
                        run.cleanup()  # every account tried is disabled whatever happened
    except SetupError as err:
        print(
            f"setup error, nothing checked, no record: {_say(withheld, str(err))}", file=sys.stderr
        )
        return 2
    except Exception as err:  # the run broke: what was checked is still recorded (M3)
        error = _error_text(err)

    withheld_count = 0
    if withheld is not None:
        import sign_in  # imports this module: loaded late

        leak = sign_in.leak_screen(withheld, screens)
        if leak is not None:
            screens.append(leak)
    record = build_record(
        args,
        run_id,
        started,
        version,
        screens,
        data_note,
        shots,
        error,
        run.block() if run is not None else None,
    )
    if withheld is not None:
        # A backstop: anything left is a secret the scrubbing missed; it fails the run (L1).
        record, withheld_count = withheld.redact(record)
        if record.get("sign_in") is not None:
            record["sign_in"]["secrets_withheld_from_record"] = withheld_count
        if withheld_count:
            record["ok"] = False
    args.record_dir.mkdir(parents=True, exist_ok=True)
    out = args.record_dir / f"{run_id}.json"
    with out.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(record, fh, indent=1, ensure_ascii=False)
        fh.write("\n")

    for s in screens:
        mark = "FAIL" if not s.ok else "SKIP" if s.not_checked else "ok  "
        extra = (
            " (sign-in required, not checked)"
            if s.sign_in_required
            else (" (only skipped checks, not checked)" if s.not_checked else "")
        )
        print(_say(withheld, f"{mark} {s.build:<11} {s.path}{extra}"))
        for f in s.failures():
            print(_say(withheld, f"       - {f}"))
        for k in s.skipped():
            print(_say(withheld, f"       ~ skipped {k}"))
    for note in run.notes if run is not None else []:
        print(_say(withheld, f"note: {note}"))
    if withheld_count:
        print(f"{withheld_count} secret(s) withheld from the record: a failure", file=sys.stderr)
    summary = record["summary"]
    print(
        f"{summary['passed']} passed, {summary['failed']} failed, {summary['not_checked']} not"
        f" checked, {summary['skipped_checks']} checks skipped"
    )
    if error:
        print(_say(withheld, f"run stopped: {error} (partial record)"), file=sys.stderr)
    print(f"record: {out}")
    if shots:
        print(f"screenshots: {shots}")
    return exit_code(record)


def _say(withheld: Any, text: str) -> str:
    """Console text with every secret of the run replaced (sign-in mode)."""
    return withheld.redact_text(text) if withheld is not None else text


def _prepare_sign_in(
    browser: Browser, web: str, run_id: str, args: argparse.Namespace, withheld: Any
) -> Any:
    """The sign-in run with its accounts made, after the web app answered. On any failure the
    accounts tried are disabled first; a CLI failure or an unreachable web app is a SetupError
    (exit 2, no record)."""
    import sign_in  # imports this module: loaded late

    problem = sign_in.probe_web(browser, web)
    if problem is not None:
        raise SetupError(problem)
    run = sign_in.SignInRun(run_id, args, sign_in.Admin(withheld, args.api_dir), withheld)
    try:
        run.prepare()
    except BaseException as err:
        run.cleanup()
        if isinstance(err, sign_in.AdminError):
            left = "".join(f"; {note}" for note in run.notes)
            raise SetupError(f"the run's accounts could not be made: {err}{left}") from None
        raise
    return run


def exit_code(record: dict[str, Any]) -> int:
    """2 the run broke (partial record), 1 a failure (a secret withheld from the record counts),
    3 a screen not checked, 0 all passed."""
    if record.get("error"):
        return 2
    if record["summary"]["failed"]:
        return 1
    if (record.get("sign_in") or {}).get("secrets_withheld_from_record"):
        return 1
    if record["summary"]["not_checked"]:
        return 3
    return 0


def build_record(
    args: argparse.Namespace,
    run_id: str,
    started: datetime,
    version: str | None,
    screens: list[Screen],
    data_note: dict[str, Any],
    shots: Path | None,
    error: str | None,
    sign_in: dict[str, Any] | None = None,
) -> dict[str, Any]:
    failed = [s for s in screens if not s.ok]
    not_checked = [s for s in screens if s.ok and s.not_checked]
    skipped = sum(len(s.skipped()) for s in screens)
    return {
        "run_id": run_id,
        "record_version": RECORD_VERSION,
        "kind": "browser-check",
        "label": LABEL,
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "commit": _git("rev-parse", "HEAD"),
        **tree_state(git_status()),
        "chrome_version": version,
        "headless": not args.headed,
        "viewport": VIEWPORT,
        "web_url": args.web_url,
        # Version 6: which Next.js server the app screens' scripts came from (follow-up 382).
        "web_build": web_build(screens),
        "api_url": args.api_url,
        # Version 7: whether --api-url was given (the accuracy check reads the API only then).
        "api_url_given": args.api_url_given,
        "showcase_url": args.showcase_url,
        "showcase_only": args.showcase_only,
        "allow_writes": args.allow_writes,
        "screens_checked": [
            s.path if s.build in ("app", "interaction") else f"{s.build}:{s.path}" for s in screens
        ],
        # The sign-in mode: accounts by role and tenant, outcomes; never a credential.
        "sign_in": sign_in,
        "dev_data": data_note
        | {
            "note": "screenshots are not committed (gitignored folder); this record holds no"
            " page text"
            " beyond error messages and element descriptions",
        },
        "screenshot_dir": _shown(shots) if shots else None,
        # Disjoint: a failed screen counts as failed even if nothing on it was checked.
        "summary": {
            "screens": len(screens),
            "passed": len(screens) - len(failed) - len(not_checked),
            "failed": len(failed),
            "not_checked": len(not_checked),
            "skipped_checks": skipped,
        },
        "ok": not failed and not not_checked and error is None,
        "error": error,
        "screens": [s.as_dict() for s in screens],
    }


if __name__ == "__main__":
    sys.exit(main())
