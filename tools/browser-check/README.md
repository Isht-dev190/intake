# browser-check

A browser smoke of every screen of `apps/web`, in the locally installed Chrome (headless, through
Playwright's `channel="chrome"`). **A browser smoke, not an accessibility audit**: the checks are cheap
heuristics, listed below with what they miss. Dev only; not part of CI.

It never starts the API or the web app and never downloads a browser (do not run `playwright install`; if
Chrome is missing it exits 2). It types no credential unless `--sign-in` is given (below). Playwright uses a fresh temporary profile, so nothing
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
uv run --no-sync python check_screens.py --allow-writes           # also uploads one CORD dev PNG, claims one review task and may reprocess the run's own upload (below)
uv run --no-sync python check_screens.py --showcase-url http://127.0.0.1:4000   # plus the static showcase build
uv run --no-sync python check_screens.py --showcase-only --showcase-url http://127.0.0.1:4000   # only the showcase, no app needed
```

The showcase is a static folder (`apps/web/out/`, `docs/showcase.md`); serve it yourself, for example
`python -m http.server 4000 --bind 127.0.0.1 --directory apps/web/out`.

Options: `--web-url` (default `http://127.0.0.1:3000`), `--api-url` (default `http://127.0.0.1:8000`: the API the
web app uses, its `INTAKE_API_URL`, whose `/healthz/ready` the provider check reads), `--screens PATH ...` (check only these paths; no
document pages added), `--max-documents N` (document pages taken from the inbox, default 2),
`--no-interactions`, `--no-screenshots`, `--write-timeout S` (how long to watch an uploaded row, default 120),
`--record-dir`, `--screenshot-dir`, `--headed` (show the window, for debugging).

Exit codes:

| Code | Meaning | Record |
|---|---|---|
| 0 | every screen was checked and passed | written, `ok` true |
| 1 | a screen has a console error, a page error, a 5xx response or a failed check (a Playwright error inside a check, such as a click that timed out, is that check's failure; so is a `KeyError`, `TypeError`, `ValueError`, `IndexError` or `AttributeError`, an unexpected page shape or a fault in this tool, named as such and recorded on that check as `tool_fault: true`) | written, `ok` false |
| 2 | setup error: Chrome could not be started, bad arguments, or the web app is not reachable at the first navigation (connection refused, name not resolved) | none |
| 2 | the run itself broke (an unexpected error outside the checks) | partial: the screens done so far, with `error` |
| 3 | nothing failed, but a screen was not checked: it redirected to `/sign-in`, or every check on it was a skip | written, `ok` false |

A failure outranks "not checked": a run with both exits 1. `summary` counts `passed`, `failed`, `not_checked`
(disjoint, over `screens`) and `skipped_checks`; the console names every skipped check (`~ skipped ...`).

## Sign-in mode (`--sign-in`; 5.2, ADR 0021)

`sign_in.py`. **It writes to the database the API uses.** After the web app answers `/sign-in`, it makes with the
operator CLIs (`uv run --no-sync intake-tenants` and `intake-users` in `apps/api`, as `migrator` by their own
settings; no SQL by hand) a second tenant `Browser check <run stamp>`, an account in the first tenant
(`--first-tenant`, default local-dev, whose documents the probes read; it needs at least one document on the inbox's
first page, and `--max-documents` 1 or more) and one in the second. Emails are
`browser-check-<stamp>-first|second@example.test`. Each password is generated in-process, sent on stdin and typed
into the form, never printed or recorded; session tokens are only copied between browser contexts. **Each run
leaves one tenant and two disabled accounts behind**: every account tried is disabled at the end, whatever happened
(its sessions die with it); `intake-tenants` has no delete. If the web app or the CLIs fail first it exits 2 with no
record.

Checks: sign in through `/sign-in` (fields, button, landing on `/documents`, HttpOnly cookie, `/sign-in` showing
the session); every app screen and the interactions read signed in, each with "header shows the account and
workspace" (email and `tenant_name`); a wrong password shows the error, sets no cookie, empties the field; signed in
to the second tenant, the first tenant's documents are "Document not found" and not in its inbox (none to try: that
screen is not checked, exit 3); sign-out from `/sign-in` forgets the cookie and the old token is refused after; with
that ended session Next task shows "Your session ended" with Sign in (any other alert fails); the first account
signed in again, signed out, and its token probed on every screen, its document pages and their page images
(`/review/page-image/<id>/1`): no rows, no document, no task, no PNG. The web cookie expires with the session, so
only an idle timeout or a revocation reaches the API's 401; a revocation stands in for the idle timeout. Skipped:
a real sign-out failure and sign-in with the API down (need the API stopped mid-run). The page a failed sign-out
lands on, `/sign-in?signed-out=failed` (follow-up 132), is opened by its URL (a GET; no sign-out sent): with the
session live it must say "Sign-out failed: … Try again." and keep the Signed in section and Sign out; after the
sign-out the same URL must show the form and no such alert ("sign-out failed page (opened by its URL)"). A page
that can't be read fails that check only; the sign-out checks around it still run. Screenshots are taken only with every
password field empty. Result text is scrubbed of secrets before it is clipped; any secret found fails the run.

The web server's `INTAKE_WEB_REQUIRE_SIGN_IN` decides some cases, so run twice. Unset: the dev tenant under the
`localhost` Host, signed out, listing the first tenant's documents. With `=1` and `--web-requires-sign-in`: no cookie
and a junk cookie redirect every screen, document page and page image to `/sign-in`; a review page whose cookie
turns to junk is sent to `/sign-in` by Next task; and a refused upload (a 1x1 PNG made in memory, as the second
tenant) offers Sign in, which forgets the cookie and opens the form with its note, and signing in again keeps the row
with Retry (not pressed; an upload accepted by mistake is a failure with its document id recorded). The record keeps
the flag as declared and as seen (`/documents` without a cookie), and fails when they differ.

The record's `sign_in.rows` names the follow-up rows a fully passing run can close (108, 298, 850, and 320 with
`--web-requires-sign-in`) and those it only narrows, with what is left (112, 114, 132, 334); the lead closes rows,
not the tool.

```sh
# apps/api (clean worktree; stack up, database migrated):  INTAKE_PORT=8010 uv run --no-sync intake-api
# apps/web, after pnpm.cmd build:  INTAKE_API_URL=http://127.0.0.1:8010 pnpm.cmd start -p 3010
uv run --no-sync python check_screens.py --web-url http://127.0.0.1:3010 --sign-in
# the web server restarted with INTAKE_WEB_REQUIRE_SIGN_IN=1 as well:
uv run --no-sync python check_screens.py --web-url http://127.0.0.1:3010 --sign-in --web-requires-sign-in
```

`--headed` shows typed passwords in the window: don't record the screen.

## What it checks

Screens: `/`, `/documents`, up to N `/documents/<id>` (links from the inbox's first page), `/review`, `/runs`,
`/design`, `/sign-in`, `/integrations/drive`, `/integrations/imap`; with `--showcase-url`, the showcase's `/`,
`/documents/`, its document pages, `/runs/`, `/review/` and `/sign-in/` (with `--showcase-only`, only these, and `--screens` names
showcase paths; the app's interactions are not run, and the showcase's keys run as below unless `--screens` or
`--no-interactions` is given).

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
- Table layout at 1280 px (follow-ups 522, 332): every rendered table fits its scroll box (no right columns
  clipped or behind a scrollbar) and no cell's content overflows it ("tables fit their box"); no word of 2 to 40
  characters inside a table cell is broken across lines ("no word broken inside a table cell": a word ends at a
  space or just after `- _ . / : @`, so a model name wrapping at its own hyphen passes; visually hidden text is
  left out). Places are named by table, row and column header, never by cell text.
- Key hints readable, in light and in dark (follow-up 520): every exposed `<kbd>` with a background of its own
  has text at 3:1 or more against it (a hint inside a primary button once took the button's text colour on its
  own white surface, an empty box). Only `rgb()` colours are read; the background behind a transparent hint is not.
- Field states on a document page (follow-up 49): every field of the extracted receipt and every line-item cell
  shows exactly one state in words (Trusted, Check, Absent or Not validated), "Absent" only beside "not printed"
  and "Trusted" or "Check" only beside a printed value ("field states shown in words"; pages without an
  extraction add no check). Places are named by field label or line and column, never by value.

Interactions (the app only), from a fresh `/documents`:

- `j`, `j`, `k` move the active row (`tr[data-active]`) and the focus with it (skipped with no rows).
- `Ctrl+K` opens the command palette with focus inside; `Escape` closes it.
- Palette focus return (follow-up 92), on a fresh `/documents`: `j` puts focus on row 1's link, `Ctrl+K`, `Escape`:
  focus is back on that link; the header's Commands button focused and clicked, `Escape`: focus is back on the
  button ("Ctrl+K palette returns focus after Escape"; no row and no button: a skip). Focus is compared by element
  identity in the page; only tag names are recorded.
- One palette command (follow-up 92), **a read**: `Ctrl+K`, `Go to runs` typed, and Enter pressed only if exactly
  one option is shown and it is the chosen one with that label; the page must land on `/runs` with the palette
  closed ("Ctrl+K palette runs a navigation command"). The tool runs no other palette command (the palette has none
  that writes; the label is pinned by a test against `components/command-palette.tsx`).
- `g` `r` goes to `/review` (on a fresh `/documents`; opening `/review` claims nothing, only Next task does).
- `?` opens the keyboard help (skipped if the page has no help dialog); `Escape` closes it.
- The upload drop zone: one focusable, enabled "Choose files" button, a file input, and the zone's "drop" text.
- `j` held down (up to 60 presses, from the top): after each press the active row is inside the window and not
  under a sticky or fixed element, such as the peek panel ("inbox j keeps the row in view"; follow-up 521).
- Keyboard help focus (follow-up 332): the header's Keys button opens the help with focus on Close; 12 Tab and
  Shift+Tab presses stay inside it; `Escape` closes it and focus is back on Keys; `?` opens it and `?` again closes
  it. Its own check "keyboard help: keys go no further": the active row is put on row 1 with `k` first, then `j`
  with the help open must leave it there (an inbox of 0 or 1 rows is a skip).
- Saved views (follow-up 91): each Views link, clicked in the app, is marked `aria-current="page"` and shows rows
  that all carry its status word ("Needs review", "Waiting", "Retrying", "Failed", "Rejected", "Delivered"), or
  its designed empty heading. On All documents, Older then Newer comes back to the same first row (one page
  only: skipped).
- `g` `u` goes to `/runs`.
- Upload rows across a move (follow-ups 316, 334), **no write**: a file of 64 bytes with a PNG signature is chosen;
  every POST the page makes without a `Next-Action` header (a Server Action) is aborted inside the browser
  (`page.route("**/*")`), so no upload reaches the web server or the API, and "upload rows check sent nothing"
  passes only if exactly one POST was aborted and it went to `/documents/upload`; the row
  must offer Retry, and still do so after `g` `u` and the header's Documents link. Signed in, the account panel's
  Sign out must first show the warning (focused) with "Sign out anyway", `Escape` must close only the warning and
  return focus to Sign out, and the panel must close on `Escape` (focus back on its button) and on a click outside
  (follow-up 302). Not signed in, or when an earlier step failed: those two are recorded as "not reached" skips. The aborted request's own failed-request entry and console
  line are left out of the screen's errors.
- `/review`: with `--allow-writes`, enters the reviewer name `browser-check` (a name the app records, not a
  credential), presses Next task and checks the page image loads (`naturalWidth > 0`); an empty queue is a
  skip. The claim stays on the task until its lease ends. Without `--allow-writes`: skipped.
- Review outlines (follow-ups 299, 411), with `--allow-writes` (it needs the claimed task above): the first
  enabled "Show on page" pressed must be `aria-pressed="true"` and the summary must have left its "Choose…"
  prompt (and not say "not printed"); then either the outlines drawn (`[data-field-box]`) are as many as the
  lines the summary names and each lies inside the page image, or the summary says the image's shape differs
  from the layout's and nothing is drawn. The value on no line of the page, or no layout, is a skip; the viewer's
  layout error is a failure. The shape test catches a quarter turn and most crops, not a change that keeps the
  shape (a half turn, a ratio-keeping crop). Whether
  an outline sits on its line needs eyes: with screenshots on, the image and its outlines are saved as
  `review-outlines.png` in the run's screenshot folder. Counts only are recorded (`review_outlines`), no value or
  line text. Without `--allow-writes`, or with no task image, "review outlines drawn" is a skip, "not reached".
- Theme switch (follow-up 92): the header's switch, focused and pressed with Enter three times, goes through
  every theme and back to the start; after each press its text and label name the theme and the next one,
  `data-theme` and the saved theme follow (none for System), focus stays on it, and Dark's background differs
  from Light's. It changes this temporary profile's localStorage only.
- `/` (follow-up 92): focus lands in the "Find on this page" field without the slash typed into it, and Escape
  leaves it.
- Enter (follow-up 92): `j` chooses row 1 and Enter opens its document (the row's link has focus); back on the
  inbox, `j`, focus dropped to the page, and Enter opens it again (the inbox's own handler). A read: it opens a
  document page and goes back. No rows: a skip.
- Home page review queue line (follow-up 340), read only: the "Review queue" line is one of its four states (an
  API without task counts, no task open, all held, N of M free; the state seen is recorded as
  `review_queue_state`), the free state links to `/review`, and the documents at Needs review with no task are
  the Needs review figure less the open tasks (none shown when that is 0). No line (no documents yet, or the
  panel failed), or a figure of "–" (the API sent no count): a skip with that reason. Counts are ASCII digits.
- Provider pause line (follow-up 105), read only: `GET <api-url>/healthz/ready` (urllib, outside the browser: no
  cookie goes with it; the probe needs no session and holds no tenant data), then `/runs`, then the probe again.
  No provider in a pause: `/runs` says "Model providers: none paused". Otherwise every provider the probe lists is
  on `/runs` with its state in words (paused, with its end time; "pause over, one call is testing it"; "pause over,
  the next call tests it", with its time), no other is, and a paused or probing provider makes readiness
  `degraded`. The states seen are recorded (`provider_states_seen`): row 105 wants each of the three seen, which
  needs a provider actually paused. The probe carries no identity (and `/whoami` needs a credential), so the URL
  it read is recorded as `provider_api` beside the record's `api_url`: a pass against another API than the web
  app's would show there. The request goes through no proxy and follows no redirect. Skips: the API not
  answering or not speaking HTTP (pass `--api-url`), a redirect, a body that isn't readable JSON, providers
  `null`, or the two probe reads differing (the state moved during the check). An `--api-url` with a user name
  or password, a query or a fragment is refused (exit 2), as the web app refuses such an `INTAKE_API_URL`.
- Hidden tab (follow-up 313), **simulated**: the tool has no way to hide a tab in headless Chrome (the author's
  tries, another tab in front, a minimised window and `Page.setWebLifecycleState`, left `visibilityState`
  "visible"; an untraced observation, no record), so the check stubs `document.visibilityState` and
  `document.hidden` in the page before its scripts run and fires `visibilitychange` itself. The app's own
  handler and timers run; the browser's own signal does not. Each poll the page starts (a `fetch` of
  `/documents/poll`) and each hide and show are timed in the page by one clock (`performance.now()`). On
  `/documents`: hidden, the line says "Automatic checks are paused while this tab is hidden." and no poll starts
  for 17 s (past the inbox's 15 s interval); shown again, a poll starts within 5 s and the paused line is gone.
  No "Checks for changes every …" line on the inbox is a failure. It adds about 20 s to a run.
- With `--allow-writes` only: uploads one CORD v2 dev PNG (from `$INTAKE_EVALS_CORD_DIR`, default
  `evals/data/cord-v2/raw/<pinned revision>`; only a file whose sha256 matches
  `evals/data/cord-v2/images-sha256.json`), waits for the upload row to say Uploaded or Already uploaded, then
  reloads the inbox every 5 s until the document's status word settles or `--write-timeout` runs out. The words
  seen are recorded; an unsettled status (workers not running) is noted, not failed.
- Superseded task (follow-up 95), with `--allow-writes` only, last, after the upload above, and **only on the run's
  own upload, never any other document**. It runs only if that upload's inbox row reached "Needs review" while it was
  watched (so it has a review task): without the parse, extract and validate workers it doesn't, and the three
  checks are skips saying "the run's upload has no review task (needs the parse, extract and validate workers)".
  Otherwise it opens `/review`; the task shown, or the one Next task gives (as `browser-check`; a task this reviewer
  already holds comes back first, such as the one the image check claimed), must link to the uploaded document
  (same `/documents/<id>`), else nothing is pressed and the three checks are skips ("another document"). So live,
  it passes only when the run's own upload is the task the queue hands out. **Then it writes**: on that document's
  result page (same browser session, so the same tenant the run already writes to) it presses "Reprocess…" and the
  confirm panel's "Reprocess: …" button (the panel's default: "Extract again" when the document has parse output,
  else "Parse again"), but only if the panel says it starts the task's generation + 1 (otherwise Cancel, nothing
  sent). That is one reprocess: the upload gets a new generation (the old generation's results stay recorded), jobs
  still queued for the old one are cancelled, and the API closes its review task as `superseded`. With the workers
  running, the new generation is extracted again: one model call on the configured provider; if it then validates
  clean, it can be accepted and delivered to any webhooks or Sheets targets the tenant has configured; it may also
  come back to review as a new task. A reprocess left at "Sending…" (no answer within 20 s) counts as not
  confirmed and Approve is not pressed, but it may still land. Then, only once the result page said "Reprocess
  queued: generation N" with N the next generation, it presses Approve on the review page still showing the old
  task: the API must refuse it (409), the notice must say "This task can’t be changed" / "This task was already
  superseded." and offer Reload task; Reload task must then show the task marked "Superseded" in words, the outcome
  "Closed by a reprocess of the document, not decided by a person", and no Approve. An Approve that went through is
  a failure (it cannot be, after a confirmed reprocess: the task is no longer open). Recorded as three checks, each
  exactly once ("review: the claimed task's document reprocessed", "review: Approve on a superseded task is
  refused", "review: Reload shows the superseded outcome"; an error in a step after the reprocess fails that step's
  check, "after a reprocess was sent", and skips the rest), and `superseded_flow` (the document path, the task's and
  the new generation, the button pressed, `reprocess_pressed: true` from just before the confirm click; no value or
  filename). Without `--allow-writes`: three skips.

Showcase keys (follow-up 561), with `--showcase-url` and no `--screens`, unless `--no-interactions`: on the
showcase's `/documents/`, `j`/`k`, Enter (both ways, opening a document page of the build), `/` and the theme
switch, as above, recorded as one screen of build `showcase-interaction`. A static build: nothing to write.

What it misses: anything an accessibility audit would catch beyond the above (contrast, reading order, ARIA
roles and states, screen-reader output, zoom and reflow), focus indicators shown only by a border or background
change (reported as missing), Tab stops past the eighth, and pages past the inbox's first. Of layout it catches
only the table and key-hint faults above: other text invisible on its background, text
outside tables, other viewports, and whether a panel shows the right values (follow-up 524) still need the
screenshots looked at.

## Output

- `docs/runs/browser-check-<UTC YYYYMMDD-HHMMSS>-<4 hex>.json` (record version 6; 4 added the `sign_in`
  block, null without `--sign-in`, and screens of build `sign-in`; 5 added `api_url` and a screen of build
  `showcase-interaction`; 6 added `web_build`, below): commit and the working tree
  beside it (`git --no-optional-locks status`, by the recorders' shared rule `intake_evals.tree_state`, loaded by
  path; follow-ups 523, 612): `dirty_tracked` (a tracked file changed), `untracked_count` and
  `untracked_other_count` (counts only: no untracked path that is not a record is named, as records are
  published), `untracked_records` (up to 50 records: files directly in `docs/runs/` or `docs/incidents/` with a
  recorder's name, earlier runs' records and postmortems), and `dirty`, true for a tracked change or any other
  untracked path (a stray file in `docs/runs/` included), so a leftover record alone doesn't make a clean commit
  read dirty; when git fails, `tree_verified` is false and `dirty` is null. Version 2 records named every
  untracked path under `docs/runs/` as `untracked_run_records`, so a stray file there read clean; Chrome version, viewport, the label, and per screen the results above. It holds no
  page text beyond error messages (clipped to 300 characters) and element descriptions. `dev_data` counts how
  many inbox rows on the first page have CORD v2 file names (counts only, no file names), to show whether the
  screenshots show only public samples. `web_build` (follow-up 382) says which Next.js server the app screens'
  scripts came from: `next dev` (its chunk paths name the HMR client, the devtools or React's development build),
  `a production build (next start)` (every script's file name a bare hash of 8 to 20 characters, optionally
  `turbopack-<hash>`), `mixed`, or `unknown` (anything else, such as a webpack build's `framework-<hash>.js`), with
  the count per screen (each app screen's `facts.web_build`). Both markers come from the author's own look at Next
  16.5.3 with Turbopack on 2026-12-30 (`next dev` and `next build` in a worktree), an unrecorded observation, not
  Next's documentation; a new Next version may name its chunks otherwise and read `unknown`. An observation of the
  scripts, not of the process: a production build served by another server would read the same. A check that
  failed on an unexpected page shape or a fault in this tool carries `tool_fault: true` (absent otherwise).
- Screenshots in `tools/browser-check/screenshots/<run id>/` (gitignored in the root `.gitignore`): they show
  whatever the local-dev tenant holds, so they are not committed by default. Look at them before sharing one.
  A full-page screenshot draws a sticky element where it sits in the 800 px window, so the inbox's peek panel
  shows over a row about 780 px down: an artefact of the capture, not the fault of follow-up 521 (that one is
  checked by "inbox j keeps the row in view").

The tool disables CSS transitions and animations in the pages it checks (and asks for reduced motion), so
focus styles and screenshots are read in their end states.

## Tests

`uv run --no-sync pytest` from this folder. The tests start a small `http.server` on a free loopback port that
serves `tests/fixtures/` (pages with known failures, and a stand-in inbox with the app's markup hooks) and run
the real checks in the local Chrome. Negative tests: a console error, a page error, an unlabeled input, no focus
indicator, a missing alt, a broken image, two `h1`s, no `main`, a colour-only status, a 5xx page and a 5xx
sub-request, dark mode with no change, an inbox without its keyboard handlers, a table clipped by its box, a short word
broken across lines in a cell, an unreadable key hint and a row `j` leaves under a sticky panel all
fail; so do (`tests/test_wave26.py`) a palette that drops focus after Escape, is missing or doesn't open, a
palette Enter that does nothing, runs another command or meets two matching options (Enter never pressed), a `g r`
that goes nowhere, a palette option only like the label ("Go to runs now"), a superseded-task flow on a task for
another document than the run's upload (skips, Reprocess never pressed), whose upload has no review task (skips),
whose reprocess is refused, moved to another generation or has no button (Approve never pressed, nothing decided),
an Approve that goes through, an Approve gone after the reprocess (that step fails once, "after a reprocess was
sent"), a 409 with the stale-generation text, a notice without Reload task, an outcome marked by its symbol alone,
a check raising a page-shape error (that check fails with `tool_fault`, the next runs; any other error still ends
the run), production chunk names with one that isn't a bare hash (`unknown`), and each unreachable-app error code; and
(`tests/test_wave25.py`) a theme switch that changes only its words or is missing, an Enter that opens
nothing, a `/` that types the slash or does nothing, a review queue line that disagrees with the Needs review
figure or has no link, a provider line that disagrees with the readiness probe (either way, in colour only, missing,
another state, readiness not degraded), a tab that polls while hidden or has no polling line, outlines more than
the named lines or off the image, a "Show on page" press that selects nothing or isn't marked pressed, a readiness
probe answered by a non-HTTP listener, a redirect or JSON too deep (skips, never an escape), an `--api-url` with
user info, a query or a fragment, and the showcase's inbox without its keys (an inbox not reached is skips, never
nothing); the copy and markup these checks read are tied to `apps/web/src`; the record's tree state is
tested on porcelain samples against the shared rule (a leftover `docs/runs/` record alone is not dirty; a stray
file there is); a sign-in redirect
is recorded, not failed, and exits 3; a Playwright error in one check or on one screen fails only that check or
screen; an unexpected error writes a partial record (exit 2); an unreachable web app exits 2 with no record.
`tests/test_sign_in*.py` test the sign-in mode without a database or the app (the CLIs faked, the app a
stand-in served by Playwright routes): its arguments (each refused combination exits 2), the accounts' names against
the API's rules, passwords only on stdin, CLI errors cut to their last line without paths, the rows block, the
record holding no secret, a scrubbed or leftover secret failing the run, setup failures (web app down, CLI failed,
an interrupt, a break after the accounts) disabling what was tried, the outcome rules with their negatives (an
"unreachable" review alert, a document shown, a sign-out that leaves the session live, a sign-out failed page
without its alert or with it when signed out), and the app copy and markup
the checks read, tied to `apps/web/src`. pytest is in the `dev` dependency group (installed from the local uv cache).
