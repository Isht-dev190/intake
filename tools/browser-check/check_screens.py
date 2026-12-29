"""Browser smoke of every screen of apps/web, in the locally installed Chrome (headless).

Not an accessibility audit: the checks are cheap heuristics (README.md lists them and what they
miss). For each screen it records the HTTP status, console errors, page errors, failed requests
and 4xx/5xx responses, takes a full-page screenshot in light and dark mode, and runs keyboard and
markup checks; then it runs the interactions the follow-ups ask for (inbox j/k, Ctrl+K, g u, ?,
the upload zone, the review image). It writes one record, `docs/runs/browser-check-*.json`.

It never starts the API or the web app, never downloads a browser (Playwright drives Chrome
through `channel="chrome"`), and writes nothing to the app unless `--allow-writes` is given
(then: one CORD v2 dev PNG upload whose bytes match the committed sha256 list, and one
review-task claim as the reviewer name `browser-check`). It types no credential unless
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
import importlib.util
import json
import os
import re
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urljoin, urlparse
from uuid import UUID

from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright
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
RECORD_VERSION = 4
VIEWPORT = {"width": 1280, "height": 800}
NAV_TIMEOUT_MS = 30_000
IDLE_TIMEOUT_MS = 6_000
TAB_STEPS = 8
MAX_TEXT = 300
REVIEWER_NAME = "browser-check"  # a reviewer name the app records, not a credential

# The app's screens (apps/web/src/app). /documents/<id> pages are added from the inbox's links.
APP_SCREENS = ["/", "/documents", "/review", "/runs", "/design", "/sign-in", "/integrations/drive"]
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

STYLE_JS = r"""
(el) => {
  if (!el.isConnected) return null;
  const s = getComputedStyle(el);
  return {outline: [s.outlineStyle, s.outlineWidth, s.outlineColor].join(' '),
          outline_style: s.outlineStyle, outline_width: parseFloat(s.outlineWidth) || 0,
          box_shadow: s.boxShadow};
}
"""


# --- results ----------------------------------------------------------------------------------


@dataclass
class Check:
    name: str
    status: str  # "pass" | "fail" | "skip"
    detail: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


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


def guarded(screen: Screen, name: str, check: Any, *args: Any) -> None:
    """Runs one check; a Playwright error in it (a click that times out, a page closed under
    it) becomes that check's failure, and the next check still runs (review M3)."""
    try:
        check(*args)
    except PlaywrightError as err:
        screen.add(name, False, _error_text(err))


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
    """Tab moves focus, and each focused element shows an indicator: its outline or box-shadow
    is visible while focused and differs from the same element's style once focus moves on."""
    page.evaluate("() => { if (document.activeElement) document.activeElement.blur(); }")
    seen: list[dict[str, Any]] = []
    previous: Any = None
    previous_style: dict[str, Any] | None = None
    previous_desc = ""

    def judge(desc: str, focused: dict[str, Any] | None, unfocused: dict[str, Any] | None) -> None:
        if focused is None:
            return
        visible = (focused["outline_style"] != "none" and focused["outline_width"] > 0) or focused[
            "box_shadow"
        ] != "none"
        changed = unfocused is None or (
            focused["outline"] != unfocused["outline"]
            or focused["box_shadow"] != unfocused["box_shadow"]
        )
        seen.append(
            {
                "element": desc,
                "indicator": bool(visible and changed),
                "focused": focused["outline"] + " | " + focused["box_shadow"],
            }
        )

    for _ in range(steps + 1):
        page.keyboard.press("Tab")
        if previous is not None:
            # Focus came back to the same element (its only stop): no unfocused style to compare.
            same = previous.evaluate("(el) => el === document.activeElement")
            judge(previous_desc, previous_style, None if same else previous.evaluate(STYLE_JS))
            previous.dispose()
            previous = None
        if len(seen) >= steps:
            break
        desc = page.evaluate(ACTIVE_JS)
        if desc is None:
            break
        previous = page.evaluate_handle("() => document.activeElement")
        previous_style = previous.evaluate(STYLE_JS)
        previous_desc = desc
    if previous is not None:
        previous.dispose()

    screen.add(
        "Tab moves focus",
        bool(seen),
        f"{len(seen)} elements reached" if seen else "focus stayed on the page",
    )
    missing = [s["element"] for s in seen if not s["indicator"]]
    if seen:
        screen.add(
            "visible focus indicator",
            not missing,
            ("no indicator: " + "; ".join(missing))
            if missing
            else f"{len(seen)} of {len(seen)} show one",
        )
    screen.facts["focus_order"] = [s["element"] for s in seen]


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
    try:
        if shots is not None:
            screenshot(page, screen, "light", shots)
        light_facts = static_checks(page, screen)
        if header_check is not None:
            guarded(screen, "header", header_check, page, screen)
        focus_checks(page, screen)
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
        except PlaywrightError as err:
            screen.add("dark mode applies", False, _clip(str(err).splitlines()[0]))
        finally:
            dpage.close()
    return page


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


def check_go_runs(page: Page, screen: Screen) -> None:
    _blur(page)
    page.keyboard.press("g")
    page.keyboard.press("u")
    try:
        page.wait_for_url(re.compile(r"/runs/?(\?.*)?$"), timeout=8_000)
        screen.add("g u goes to /runs", True, urlparse(page.url).path)
    except PlaywrightTimeout:
        screen.add("g u goes to /runs", False, f"still on {urlparse(page.url).path}")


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


def check_review_image(page: Page, screen: Screen, allow_writes: bool) -> None:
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
    screen.add(
        "review image loads", bool(widths) and all(w > 0 for w in widths), f"naturalWidth {widths}"
    )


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


def run_interactions(
    context: BrowserContext, base: str, allow_writes: bool, write_timeout: float
) -> Screen:
    screen = Screen("/documents", urljoin(base, "/documents"), "interaction")
    page = _fresh(context, screen)
    if page is not None:
        guarded(screen, "inbox j/k", check_inbox_jk, page, screen)
        guarded(screen, "Ctrl+K palette", lambda: (_blur(page), check_palette(page, screen)))
        guarded(screen, "? opens help", check_help, page, screen)
        guarded(screen, "upload: Choose files button", check_upload_zone, page, screen)
        guarded(screen, "inbox j keeps the row in view", check_inbox_row_in_view, page, screen)
        guarded(screen, "g u goes to /runs", check_go_runs, page, screen)
        with contextlib.suppress(PlaywrightError):
            page.close()
    review = Screen("/review", urljoin(base, "/review"), "interaction")
    rpage = _fresh(context, review)
    if rpage is not None:
        guarded(review, "review image loads", check_review_image, rpage, review, allow_writes)
        with contextlib.suppress(PlaywrightError):
            rpage.close()
    screen.checks += review.checks
    screen.console_errors += review.console_errors
    screen.page_errors += review.page_errors
    screen.error_responses += review.error_responses
    screen.failed_requests += review.failed_requests
    if allow_writes:
        guarded(
            screen,
            "upload: one CORD dev PNG",
            check_upload_write,
            context,
            base,
            screen,
            write_timeout,
        )
    else:
        screen.add("upload: one CORD dev PNG", None, "no upload without --allow-writes")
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
        "--showcase-url", default=None, help="the static showcase build, served separately"
    )
    p.add_argument(
        "--showcase-only",
        action="store_true",
        help="check only the showcase at --showcase-url (no app, no interactions); --screens"
        " then names showcase paths",
    )
    p.add_argument(
        "--screens",
        nargs="*",
        default=None,
        help="paths to check instead of the app's screens (no document pages added)",
    )
    p.add_argument("--max-documents", type=int, default=2, help="/documents/<id> pages to check")
    p.add_argument(
        "--no-interactions", action="store_true", help="skip the inbox/palette/review interactions"
    )
    p.add_argument(
        "--allow-writes",
        action="store_true",
        help="upload one CORD dev PNG and claim one review task",
    )
    p.add_argument(
        "--write-timeout", type=float, default=120.0, help="seconds to watch the uploaded row"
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
    if args.showcase_only and not args.showcase_url:
        p.error("--showcase-only needs --showcase-url")  # exits 2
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
                    if not args.no_interactions and signed_in_ok:
                        context = new_context(browser, "light", cookies)
                        try:
                            screens.append(
                                run_interactions(
                                    context, web, args.allow_writes, args.write_timeout
                                )
                            )
                        finally:
                            context.close()
                    if run is not None and cookies:
                        screens += run.run(browser, web, shots)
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
