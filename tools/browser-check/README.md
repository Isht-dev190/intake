# browser-check

A browser smoke of every screen of `apps/web`, in the locally installed Chrome (headless, through
Playwright's `channel="chrome"`). **A browser smoke, not an accessibility audit**: the checks are cheap
heuristics, listed below with what they miss. Dev only; not part of CI.

It never starts the API or the web app, never types a credential, and never downloads a browser (do not run
`playwright install`; if Chrome is missing it exits 2). Playwright uses a fresh temporary profile, so nothing
touches your own Chrome profile.

## Run it

1. The stack, as the root `README.md` says: `docker compose up -d`, then from `apps/api`
   `uv run --no-sync intake-api` (API on 127.0.0.1:8000) and the workers you want
   (`INTAKE_EXTRACT_MODE=rules uv run --no-sync intake-worker extract`, `... validate`, `... deliver`).
2. The web app as a production build, from `apps/web`: `pnpm.cmd build`, then `pnpm.cmd start`
   (binds 127.0.0.1:3000). Screens behind sign-in are checked as the local-dev tenant (U12): leave
   `INTAKE_WEB_REQUIRE_SIGN_IN` unset. A screen that redirects to `/sign-in` is recorded as
   `sign_in_required` and not checked, and the run exits 3 (not a pass).
3. From this folder:

```sh
uv run --no-sync python check_screens.py                          # every app screen, read only
uv run --no-sync python check_screens.py --allow-writes           # also uploads one CORD dev PNG and claims one review task
uv run --no-sync python check_screens.py --showcase-url http://127.0.0.1:4000   # plus the static showcase build
```

The showcase is a static folder (`apps/web/out/`, `docs/showcase.md`); serve it yourself, for example
`python -m http.server 4000 --bind 127.0.0.1 --directory apps/web/out`.

Options: `--web-url` (default `http://127.0.0.1:3000`), `--screens PATH ...` (check only these paths; no
document pages added), `--max-documents N` (document pages taken from the inbox, default 2),
`--no-interactions`, `--no-screenshots`, `--write-timeout S` (how long to watch an uploaded row, default 120),
`--record-dir`, `--screenshot-dir`, `--headed` (show the window, for debugging).

Exit codes:

| Code | Meaning | Record |
|---|---|---|
| 0 | every screen was checked and passed | written, `ok` true |
| 1 | a screen has a console error, a page error, a 5xx response or a failed check (a Playwright error inside a check, such as a click that timed out, is that check's failure) | written, `ok` false |
| 2 | setup error: Chrome could not be started, bad arguments, or the web app is not reachable at the first navigation (connection refused, name not resolved) | none |
| 2 | the run itself broke (an unexpected error outside the checks) | partial: the screens done so far, with `error` |
| 3 | nothing failed, but a screen was not checked: it redirected to `/sign-in`, or every check on it was a skip | written, `ok` false |

A failure outranks "not checked": a run with both exits 1. `summary` counts `passed`, `failed`, `not_checked`
(disjoint, over `screens`) and `skipped_checks`; the console names every skipped check (`~ skipped ...`).

## What it checks

Screens: `/`, `/documents`, up to N `/documents/<id>` (links from the inbox's first page), `/review`, `/runs`,
`/design`, `/sign-in`, `/integrations/drive`; with `--showcase-url`, the showcase's `/`, `/documents/`, its
document pages and `/review/`.

For each screen, in a 1280x800 viewport:

- HTTP status of the page (4xx/5xx fails), console errors, uncaught page errors, failed requests (recorded;
  Next.js prefetch aborts are normal) and every 4xx/5xx response (a 5xx fails the screen).
- A full-page screenshot in light and in dark mode. Dark mode is set the way the app does it: the saved theme in
  localStorage (`intake-theme`, `lib/theme.ts`) plus `prefers-color-scheme: dark`. Check "dark mode applies":
  the page background differs from light mode. Console errors in dark mode count too.
- Keyboard: Tab moves focus off the page body; for up to 8 Tab stops, the focused element has a visible
  `outline` or `box-shadow` that differs from the same element's style once focus has moved on. The focus order
  is recorded by tag, id, role and type only (no text or label, which could be a dev document's filename).
- Markup: exactly one rendered `h1`; exactly one `main` landmark; every exposed `input`, `select` and
  `textarea` has an accessible name (`aria-labelledby`, `aria-label`, a `<label>`, `title`; a placeholder alone
  does not count); every `img` has an `alt` attribute and no rendered image is broken; status not shown by
  colour alone (an element with the app's tone classes `text-ok`/`text-warn`/`text-danger` has text or a label,
  and no cell of a table's "Status" column is empty, aria-hidden parts left out).

Interactions (the app only), from a fresh `/documents`:

- `j`, `j`, `k` move the active row (`tr[data-active]`) and the focus with it (skipped with no rows).
- `Ctrl+K` opens the command palette with focus inside; `Escape` closes it.
- `?` opens the keyboard help (skipped if the page has no help dialog); `Escape` closes it.
- The upload drop zone: one focusable, enabled "Choose files" button, a file input, and the zone's "drop" text.
- `g` `u` goes to `/runs`.
- `/review`: with `--allow-writes`, enters the reviewer name `browser-check` (a name the app records, not a
  credential), presses Next task and checks the page image loads (`naturalWidth > 0`); an empty queue is a
  skip. The claim stays on the task until its lease ends. Without `--allow-writes`: skipped.
- With `--allow-writes` only: uploads one CORD v2 dev PNG (from `$INTAKE_EVALS_CORD_DIR`, default
  `evals/data/cord-v2/raw/<pinned revision>`; only a file whose sha256 matches
  `evals/data/cord-v2/images-sha256.json`), waits for the upload row to say Uploaded or Already uploaded, then
  reloads the inbox every 5 s until the document's status word settles or `--write-timeout` runs out. The words
  seen are recorded; an unsettled status (workers not running) is noted, not failed.

What it misses: anything an accessibility audit would catch beyond the above (contrast, reading order, ARIA
roles and states, screen-reader output, zoom and reflow), focus indicators shown only by a border or background
change (reported as missing), Tab stops past the eighth, and pages past the inbox's first.

## Output

- `docs/runs/browser-check-<UTC YYYYMMDD-HHMMSS>-<4 hex>.json`: commit, dirty flag (`git status`, without
  taking the index lock), Chrome version, viewport, the label, and per screen the results above. It holds no
  page text beyond error messages (clipped to 300 characters) and element descriptions. `dev_data` counts how
  many inbox rows on the first page have CORD v2 file names (counts only, no file names), to show whether the
  screenshots show only public samples.
- Screenshots in `tools/browser-check/screenshots/<run id>/` (gitignored in the root `.gitignore`): they show
  whatever the local-dev tenant holds, so they are not committed by default. Look at them before sharing one.

The tool disables CSS transitions and animations in the pages it checks (and asks for reduced motion), so
focus styles and screenshots are read in their end states.

## Tests

`uv run --no-sync pytest` from this folder. The tests start a small `http.server` on a free loopback port that
serves `tests/fixtures/` (pages with known failures, and a stand-in inbox with the app's markup hooks) and run
the real checks in the local Chrome. Negative tests: a console error, a page error, an unlabeled input, no focus
indicator, a missing alt, a broken image, two `h1`s, no `main`, a colour-only status, a 5xx page and a 5xx
sub-request, dark mode with no change, and an inbox without its keyboard handlers all fail; a sign-in redirect
is recorded, not failed, and exits 3; a Playwright error in one check or on one screen fails only that check or
screen; an unexpected error writes a partial record (exit 2); an unreachable web app exits 2 with no record. pytest is in the `dev` dependency group (installed from the local uv cache).
