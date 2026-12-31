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
uv run --no-sync python check_screens.py --allow-writes           # also uploads one CORD dev PNG, claims one review task and may reprocess the run's own upload (below; with --sign-in it then waits for the reprocessed generation, a second model call)
uv run --no-sync python check_screens.py --showcase-url http://127.0.0.1:4000   # plus the static showcase build
uv run --no-sync python check_screens.py --showcase-only --showcase-url http://127.0.0.1:4000   # only the showcase, no app needed
```

The showcase is a static folder (`apps/web/out/`, `docs/showcase.md`); serve it yourself, for example
`python -m http.server 4000 --bind 127.0.0.1 --directory apps/web/out`.

Options: `--web-url` (default `http://127.0.0.1:3000`), `--api-url` (default `http://127.0.0.1:8000`: the API the
web app uses, its `INTAKE_API_URL`, whose `/healthz/ready` the provider check reads; only when it is given, the
accuracy check also reads its `GET /runs/evals`, and the record says so in `api_url_given`), `--screens PATH ...` (check only these paths; no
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

With `--allow-writes` as well (follow-up 95), the interaction screen's upload and superseded flow run **in the
tenant made for the run**, not the dev tenant, after every sign-in case above: the second account signs in again
(the sign-out case ended its first session; "writes: signed in to the run's own tenant"), and in that browser
session the same upload (one CORD v2 dev PNG, the same file and upload checks), the same wait for "Needs review"
(`--write-timeout`) and the same superseded flow (its own-document guard unchanged) run. That tenant has no other
document, so the run's upload is its only review task and Next task can hand out only that one (in the dev
tenant, `/review/next` gives the oldest open task, so the flow skipped live as "another document":
`browser-check-20261230-005012-5e6a`). **This upload goes through the running workers for that tenant**: the parse
worker, the extract worker (one model call on whatever provider it has: Ollama, or another one configured) and
validate; everything the superseded flow below says it writes applies, in that tenant. The record names the tenant
by its slug only (`facts.write_tenant`, `bc-<stamp>`) and `sign_in.writes` says the upload happened there. The
claimed review image check (`/review`) still runs as the first account. Without `--sign-in` nothing changes.

Then, in the same session (follow-up 299, record version 9), **the run waits for the reprocessed generation**: it
reloads the upload's result page every 5 s, up to `--write-timeout`, until its Status section shows the new
generation (2) at "Needs review". With the workers running that generation is extracted again: **a second model
call on the extract worker's provider** (and, if it validates clean, it can be accepted and delivered like the
first). Once it is in review, `/review` (the task shown, else Next task as `browser-check`: a second claim, on the
new generation's task) must show a task for the run's own upload (same `/documents/<id>`) at that generation, its
page image loaded; then each enabled "Show on page" is pressed in turn, passing over fields not printed or on no
line, until one names a line of this page, and that field's outlines are judged: at least one outline drawn, each
inside the page image, one per named line, or the check fails ("review outlines drawn (run's own CORD upload)").
A Show on page that names lines but draws nothing fails; so does a press the viewer doesn't take (not
`aria-pressed`, the prompt still shown), the viewer's layout error, or outlines drawn for an image whose shape
the viewer refused. Skips, each with its reason, never failures: the superseded flow queued no new generation;
the generation not at "Needs review" in time (a slow or stopped pipeline), or settled as Accepted, Rejected or
Delivered, or a stage Failed, or the upload moved past it; the task shown not the run's own upload, or at another
generation, or none handed out; no field with a value on a line of this page; no layout; the image's shape
differs from the layout's (follow-up 411), nothing drawn. A page image that doesn't load fails. With screenshots
on, the image and its outlines are saved as `review-outlines-own.png` for a look by eye. Recorded:
`facts.own_outlines` (the document path, the generation, the status words seen while waiting, and counts only:
fields tried, outlines, lines named, outside the image; the screenshot's path), no value or line text. Without
`--sign-in --allow-writes` the check is a named skip.

Last, on that same task (follow-ups 974, 995; record version 10), "review form: add-ons saved (run's own CORD
upload)" **saves edits to it, up to three times**, and never approves or rejects it. Two add-ons named
`browser-check …` go under line 1 (a line is added first when the receipt has none); a 300-character price on the
second must be refused with its message in that input's own cell and the focus on it, and when the first is removed
the message must stay beside the add-on it is about. Corrected, the add-ons are saved with an added line; an add-on
is removed and saved (the other one must be the one left); then the receipt's own last line is removed and saved,
and "Edited in review" must have moved up with the added line. On a receipt with no line of its own every line is
new and marked, so that last step can't tell and the detail says it was not checked. After every save the focus
must be on Edit fields. The edits stay in the run's own tenant. Recorded: `facts.add_on_save` (the document path,
the check's own rows by number with the columns marked as edited, the path of `review-add-ons-saved.png`), no value
of the receipt. A skip unless the task shown is the run's own upload at its new generation.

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
- Keyboard: the mouse moved to (0, 0) first (no hover style left from an earlier check), Tab moves focus off the
  page body; for up to 8 Tab stops, the focused element shows a visible indicator ("visible focus indicator"): its
  focused style compared with the same element's once focus has moved on, by the same rule as the Tab walk past
  the header below (`a11y_checks.INDICATOR_JS`, shared code; the rule is spelt out there). When focus comes back
  to the same element (its only stop), only an outline or box-shadow drawn on it can be judged. A stop the page
  removed once focus moved on (a re-render) is "element removed after focus" and fails, as in the Tab walk. The
  focus order is recorded by tag, id, role and type only (no text or label, which could be a dev document's
  filename) in `facts.focus_order`, and the kind per stop in `facts.focus_indicators` (record version 8).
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

Past the header (follow-up 115; the app's screens only, not the showcase; record version 7; `a11y_checks.py`,
no new dependency: no axe-core). Each check is guarded on its own, so one failing or breaking check never stops
the others:

- Tab past the header: from the document's first Tab stop, Tab until focus wraps to the first stop, comes back to
  an earlier one or leaves the page, or 40 stops inside `main` (at most 80 presses). `blur()` alone keeps Chrome's
  sequential focus starting point where the 8-stop check left it (about 10 stops in, so the first stops of `main`
  went unchecked: the wave 27 review's H1), so the walk first focuses a temporary element with `tabindex="1"` put
  first in `body`: Tab from it goes where Tab goes on a freshly loaded page (the lowest positive `tabindex`, else
  the first stop in document order). The element is removed at the first step; while it is there the page has one
  extra element at the top of `body`. "Tab past the header: walk starts at the first Tab stop" then compares the
  first stop with the first one the page should have (the lowest positive `tabindex`, else the first focusable,
  rendered element with a `tabindex` of 0 or more in document order; `facts.tab_walk.first_stop_expected`) and fails
  when the walk began after it ("earlier stops skipped"); a first stop ahead of it (an element Chrome makes
  focusable that the reader doesn't count, such as a scroll container) passes and is named. Every stop inside `main` must
  show a visible focus indicator ("Tab past the header: focus indicator inside main"): its focused style compared
  with its style once nothing is focused (read at the end of the walk; the mouse is moved to (0, 0) first), on the
  element or up to 3 ancestors (a ring drawn by a wrapper, `:focus-within`). What counts, element first: an
  outline drawn (a style, a width and a colour with alpha above 0) that changed; a box-shadow with a layer drawn (a
  colour with alpha above 0 and a blur, spread or offset not 0; an offset-only shadow draws a visible copy) that
  changed; a border or background change whose focused colour has alpha above 0 and at least 3:1 against the
  unfocused colour (WCAG 2.4.13's change of contrast, measured with the contrast check's luminance code): a side's
  focused border colour over the element's background against that side's unfocused border colour (or the
  background, where no border was drawn or the side grew), and the element's background over what is behind it,
  focused against unfocused. A changed background image or gradient counts unmeasured. A weaker change fails and is
  named with its ratio, such as "background (1.00:1)" or "border (1.00:1)"; a transparent outline (Tailwind's
  `outline-hidden`) or a box-shadow in a transparent colour is "none". A border whose colour is the text colour in
  both states (`currentColor`) changed with the text and counts as the text change. The kind is recorded per stop
  and counted per screen (`facts.tab_walk.indicator_kinds_in_main`: `outline`, `box-shadow`, `border`,
  `background`, each possibly "on an ancestor"). A change of text colour or underline alone is recorded as "text
  colour or underline only" and fails, as does "none". A border counts only on a side where one is drawn (a side's
  colour follows the text colour even with no border). No page has Tab stops inside `main`: a skip. Every stop the walk reaches (the header's
  included; the stops after its 40th inside `main` are not reached) must be on a visible
  element ("no stop on a hidden element"): not inside `aria-hidden`, not hidden by display, visibility or opacity
  (`checkVisibility`), not 1 px or less in either direction, not off the page, not clipped away by an overflow box.
  `facts.tab_walk` keeps the stops by tag, id, role and type, how the walk ended and the counts. A stop the page
  re-renders after focus left it (React replacing the element, a poll redrawing a row) is read as "element removed
  after focus" and fails as no indicator: run the screen again before taking it as a finding.
- Tab order ("Tab order follows the document"): a stop that comes before the previous one in document order
  (`compareDocumentPosition`) is a backward jump; the count is recorded (with the stops that have a positive
  `tabindex`), and the check fails only when a backward jump lands on a hidden element. A layout that reorders the
  DOM visually (CSS `order`, grid placement) is not compared with what is seen.
- ARIA: every `role` attribute names at least one valid role (WAI-ARIA 1.2 concrete roles, the graphics roles,
  DPUB-ARIA 1.1, and `comment`, `image`, `mark`, `suggestion`; abstract roles such as `widget` and misspellings
  fail; "ARIA roles valid"). Every id named by `aria-labelledby`, `aria-describedby`, `aria-controls`,
  `aria-owns`, `aria-activedescendant`, `aria-errormessage`, `aria-details` and `aria-flowto` exists ("ARIA id
  references exist"); an `aria-controls` on a control with `aria-expanded="false"` may name content not rendered
  while closed (Radix does) and is counted, not failed. Every control of roles `button`, `link`, `switch`, `tab`,
  `menuitem`, `menuitemcheckbox` and `menuitemradio` exposed to assistive technology has a non-empty accessible
  name ("buttons, links, switches, tabs and menu items have an accessible name"): Chrome's own name computation
  through the DevTools protocol (`Accessibility.queryAXTree` per role; ignored nodes, such as hidden ones, left
  out), so `aria-labelledby`, `aria-label`, text, `title` and `alt` count as Chrome counts them; the counts are
  `facts.named_controls`. Chrome reports a button with `aria-pressed` or `aria-haspopup` as `button`, so those are
  covered (the author's probe, an unrecorded observation; a fixture tests it). A nameless node with no DOM node is
  listed as "(no DOM node)" and fails. Not covered by this check: `checkbox`, `radio`, `combobox` and `textbox` by
  role on non-input elements (native inputs are "inputs have an accessible name"), `option`, `treeitem`,
  `gridcell`, and a bare `<summary>`. Live regions (`aria-live` not `off`, roles `status`, `alert`, `log`,
  `marquee`, `timer`, `output`) are recorded per screen in `facts.live_regions`, never failed.
- Narrow screen and zoom: at a 375x800 viewport, and at the CSS viewport Chrome gives a 1280x800 window at 200%
  zoom (640x400 CSS px), the document must not be wider than the window (`scrollWidth <= clientWidth + 1`; content
  clipped by `overflow-x: hidden` on `html` or on `body` alone still counts, as `scrollWidth` still sees it, but
  with both hidden the clipped content is not seen: the author's probe in Chrome, an unrecorded observation). Zoom is emulated by
  resizing the viewport, not by CSS `zoom` (which media queries and viewport units don't see) and not by a device
  pixel ratio of 2 (Playwright sets that per context; it changes only how sharply pixels are drawn, not any CSS
  width). A real browser zoom also changes the minimum font size and the window's chrome, which this doesn't. The
  widths are recorded (`facts.reflow`); a failure names up to 3 outermost elements sticking out, skipping those
  inside a box that scrolls sideways on its own (a wide table in its panel is allowed). Containment follows the
  containing block, not the DOM (follow-up 910). An element in the top layer (an open modal dialog, a popover, a
  fullscreen element) has none of its ancestors as its containing block. For `position: absolute` it is the
  nearest ancestor with a position other than static, or one that a filter or backdrop-filter makes one, or,
  unless that ancestor is a non-replaced inline box (where these don't apply), a transform, translate, rotate,
  scale, perspective, `transform-style: preserve-3d`, layout, paint, strict or content containment,
  `content-visibility: auto`, or a `will-change` naming transform, translate, rotate, scale, perspective, filter,
  backdrop-filter or contain. `container-type: size` or `inline-size` doesn't count: it applies size and style
  containment, not layout, and Chrome lets an absolute child escape it (an inline-page test pins each rule against
  Chrome's own layout). For `position: fixed` it is the nearest such ancestor (position doesn't count), else the
  viewport; otherwise the parent. An element counts as contained only if a box with `overflow-x` other than
  `visible` that doesn't stick out lies on its chain of containing blocks, so an absolutely positioned `sr-only`
  span in a table cell inside an unpositioned `overflow-x: auto` box escapes it and is named; "outermost" means
  its containing block doesn't stick out too. Chrome leaves boxes positioned against the viewport out of
  `scrollWidth`, so an element whose chain ends at the viewport (a fixed element, a fixed popover or dialog, or
  anything inside one) is never named; an absolutely positioned one in the top layer is. The viewport is put back
  to 1280x800 afterwards. Not seen: content an inner `overflow-x: hidden` or `overflow: clip` box cuts off (lost to
  the reader, but the page doesn't scroll), and 320 px (WCAG's reflow width).
- Text contrast inside `main`, in light and in dark ("text contrast inside main (light)", "(dark)"): every element
  with text of its own, and the value or placeholder of text inputs, selects and textareas (never recorded: they
  may be a document's data). The text colour (or `-webkit-text-fill-color`) and every background up the ancestor
  chain until an opaque one (semi-transparent layers composited; when none is opaque, the canvas: white, or rgb(18, 18, 18), Chrome's
  dark `Canvas` colour, when the root's `color-scheme` is dark; counted as `canvas_assumed`) are read as 8-bit sRGB by drawing them on a
  canvas, so `oklch()`, `lab()` and `color-mix()` are read too. Opacity between the text and its opaque
  background is folded into the text's alpha (with no opaque background, the product up to the root is); opacity
  on that background or on any ancestor above it, and a filter or blend mode anywhere up to the root, would mix
  text and background with an unknown backdrop, so that text is skipped and counted ("opacity on or above its
  background", "under a filter or blend mode"). WCAG AA: 4.5:1, or 3:1 for large text (24 px, or 18.66 px at weight 700). Skipped
  and counted per reason, never measured: text over a background image or gradient, under a filter or blend mode,
  with opacity on or above its background, gradient text, text in SVG, disabled controls (WCAG exempts them) and visually
  hidden text (for screen readers). Recorded (`facts.contrast.<theme>`): the count measured, the lowest ratio and
  where, and up to 20 elements below AA by structural selector (tag and `nth-of-type` from the nearest id, `main`
  or `body`), ratio, large or not, `source` (text, value or placeholder) and `text_length`: **no page text**, since
  document data shows on `/documents/<id>` and `/review` and records are published. Not seen: a background painted by a box
  that is not an ancestor (an overlapping positioned panel, an image beside the text), text shadows, and
  anti-aliasing; text outside `main` (the header) is not measured.

What these checks do NOT prove: this is not an accessibility audit and no screen reader was run. Nothing here says
what a screen reader announces, whether a name or a live region's message makes sense, whether focus moves to
the right place after an action, whether ARIA states (`aria-expanded`, `aria-selected`) match what is shown, or
whether the reading order matches the visual order. Only the page as loaded is read (no dialog or menu opened, no
error state shown), in headless Chrome at three viewport sizes. A pass means no finding under these heuristics.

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
  This runs on whatever task the queue hands out first; the same outlines on the run's own CORD upload are a
  separate check, with `--sign-in --allow-writes` only (the sign-in mode above).
- Add-ons in the review form (follow-ups 974, 995), on the same claimed task, with `--allow-writes` because the
  claim is a write; **Save is never pressed, and any request that could write (not GET or HEAD)
  fails the check**: two add-ons are added under line 1 and every
  line-item input must have its own label ("Line 1 add-on 2 price"); Tab must go name, quantity, price, Remove; the
  line-item table must fit its panel at 1280 px and the page a 375 px window (there the table may scroll in its own
  box); after Remove the focus must be on the next row's Remove, else the one before, else Add add-on; Discard must
  put the focus on Edit fields and leave the rows as they were. Recorded: `facts.add_on_form`, how many lines and
  add-ons under line 1 the receipt had. Saving is the separate check of the sign-in mode above.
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
- Accuracy panel (wave 27), read only, **only when `--api-url` is given** (otherwise a named skip,
  "no --api-url given"): `GET <api-url>/runs/evals?limit=10` and the same with `include_withdrawn=true` (urllib,
  outside the browser, no session, like the provider check; the API answers for the tenant it gives a request
  without a credential, the local-dev tenant on a loopback API, and published results are the same for every
  workspace), then `/runs` (and `/runs?withdrawn=1` when the API has a withdrawn result on its first page), then
  both reads again. Both lists are the first page of 10 (`lib/runs.ts` `EVAL_PAGE_SIZE`), newest run first. On
  `/runs`: every current result is a card (matched by the result's id, `eval-<id>`) whose heading names its run
  id, whose "Field accuracy" shows the percentage as the panel formats it (`evals.ts` `percent`: en-GB, one
  decimal, half away from zero) and the exact mean `(mean num/den)` (or "Undefined: a repeat scored nothing"),
  each read from its own element (the mean's `.font-mono` span and the span after it) and compared whole, so
  "6.7%" never matches inside "66.7%" or a repeat's figure, and
  which shows a visible "Labels unaudited" mark when the API says the labels are unaudited ("Labels audited" when
  audited); a withdrawn result is not shown (the default view's design) or, if shown, is marked "Withdrawn: no
  longer a current result"; no card the API doesn't list, and no result shown twice. With `withdrawn=1`, each
  withdrawn result is shown, marked. Recorded (`facts.accuracy_panel`): the run ids seen (taken from the API's
  items, not the page), `unlisted_cards` (a count of cards the API doesn't list; their text is in neither the
  record nor the failure), the percentage per run id only for runs whose figure matched, the withdrawn run ids
  seen; no page text. The "pass --api-url" hint of an API that doesn't answer is given only when the flag wasn't. Skips: no `--api-url`, the API not answering or refusing (an HTTP 401 from an
  API that wants a credential), items not readable, the list changing between the reads. Not checked: later pages,
  the spread, the repeats and the "Document fully correct" figure.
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
  own upload, never any other document** (with `--sign-in`, in the tenant made for the run: see the sign-in mode
  above). It runs only if that upload's inbox row reached "Needs review" while it was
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

What it misses: anything an accessibility audit would catch beyond the above (ARIA states, screen-reader output,
reading order against the visual layout, contrast outside `main` and over images), Tab stops past the walk's
40 inside `main`, and pages past the inbox's first. Of layout it catches
only the table and key-hint faults above: other text invisible on its background, text
outside tables, other viewports, and whether a panel shows the right values (follow-up 524) still need the
screenshots looked at.

## Output

- `docs/runs/browser-check-<UTC YYYYMMDD-HHMMSS>-<4 hex>.json` (record version 10; 4 added the `sign_in`
  block, null without `--sign-in`, and screens of build `sign-in`; 5 added `api_url` and a screen of build
  `showcase-interaction`; 6 added `web_build`, below; 7 added follow-up 115's checks on each app screen with their
  facts `tab_walk`, `live_regions`, `named_controls`, `reflow` and `contrast`, the accuracy panel check with
  `facts.accuracy_panel` on the interaction screen, and `api_url_given`; version 6's fields unchanged; 8 added
  `facts.focus_indicators`, the kind per stop of the 8-stop focus check, which from 8 judges by the Tab walk's
  rule (a border or background change at 3:1 counts, a transparent outline or shadow doesn't), so a version 7
  "visible focus indicator" result may differ either way, and, with `--sign-in --allow-writes`, the interaction
  screen's `facts.write_tenant` (the run's own tenant's slug) with its "writes: signed in to the run's own tenant"
  check; version 7's fields unchanged; 9 added the check "review outlines drawn (run's own CORD upload)", a named
  skip unless `--sign-in --allow-writes`, and `facts.own_outlines` (follow-up 299, in the sign-in mode above);
  version 8's fields unchanged; 10 added the two "review form: add-ons …" checks with `facts.add_on_form` and
  `facts.add_on_save` (follow-ups 974, 995); version 9's fields unchanged): commit and the working tree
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
the real checks in the local Chrome. A focus style shown by a border alone or a background alone, at 3:1, passes
the 8-stop check, with its kind recorded per stop. Negative tests: a console error, a page error, an unlabeled
input, no focus indicator, and focus shown only by a text colour and underline, a background or a 1 px border from
`#ffffff` to `#fefefe`, a transparent outline, a transparent box-shadow or a `currentColor` border following the
text (each failing both focus checks with the same kind), a stop replaced once focus left it, a missing alt, a broken image, two `h1`s, no `main`, a colour-only status, a 5xx page and a 5xx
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
`tests/test_a11y.py` (follow-up 115, wave 27): a fixture passing every new check (focus shown by a background
only and by a wrapper's ring, one backward jump onto a visible control, a collapsed `aria-controls`, large text at
3.5:1, an `oklch()` colour, a gradient, a disabled control and visually hidden text skipped, a wide table in its own
scroll box), and one negative fixture per fault, each failing only its own check: focus removed inside `main` (and a
colour change alone), a backward Tab jump onto a zero-size element, a zero-size second stop of `main` after 3
header stops with more than 10 stops in all (found because the walk restarts at the first stop; without the restart
the start check fails), an off-page and a clipped stop, a misspelt and an abstract role, a missing
`aria-labelledby` and `aria-describedby` id, a nameless button and link, nameless `aria-pressed` and
`aria-haspopup` buttons, switch, tab and menu item, a 500 px element at 375 px, a box too wide only at 640 px,
a table cell's `sr-only` span escaping an unpositioned scroll box (named; the same box with `position: relative`
passes; inline pages test each containing-block rule against Chrome's layout, and a fixed element past the window,
never named),
low-contrast normal and large text, text failing in dark only, a pale placeholder, and dim text on the assumed dark
canvas (counted); the new checks don't run on the showcase, and one breaking doesn't stop the others. The accuracy
check against a stand-in API and panel: agreeing (withdrawn hidden or marked, a 1/15 figure shown as 6.7%) passes;
a run missing from the panel, another number, 1/15 shown as "66.7%" or as "50.0%" with "6.7%" only in its repeats, a
result shown twice, a missing or hidden "Labels unaudited" mark, a card the API doesn't list, a withdrawn result
unmarked in either view, and cards when nothing is published fail; no `--api-url`, unreadable items and an
API not answering are skips; the percentage format and the copy and markup it reads are tied to `apps/web/src` and
`eval_results.py`.
`tests/test_own_tenant_writes.py` and `tests/test_own_tenant_main.py` (follow-up 95, stand-ins only): with
`--sign-in --allow-writes` the upload and the superseded flow run after the sign-in cases, signed in as the run's
own account in a fresh browser session, and record the tenant's slug; a failed sign-in or an account never made
writes nothing (the write checks are named skips); a break in the sign-in cases leaves them named skips; without
either flag run_interactions keeps its own write checks.
`tests/test_own_outlines.py` (follow-up 299, stand-ins: the result page's Status section in
`fixtures/reprocess.html`, the review task in `fixtures/own_review.html`): the reprocessed generation at review
and its Total outlined passes (fields not printed or on no line passed over, the screenshot saved, counts only
recorded); a generation still parsing or still the old one when `--write-timeout` runs out, one settled as
Accepted, and a failed stage are skips and claim nothing; a task for another document, at another generation,
or none are skips; no field with a value on a line is a skip; an outline outside the image and a Show on page
that names a line but draws nothing fail; no reprocessed generation is "not reached"; without
`--sign-in --allow-writes` (either flag missing) a named skip; the verdict's rules one by one; and the Status
markup and position words it reads, tied to `apps/web/src`.
`tests/test_add_on_form.py` (follow-ups 974, 995, a stand-in for the edit form in `fixtures/add_on_form.html`, one
fault per query): both add-on checks pass on a sound form, with and without lines, the first saving nothing; each
fault (a missing label, Tab order, a wide table or page, a dropped focus, a message or an Edited mark left at its
row number, a price not refused) fails by name; another document's task or generation is a skip with nothing typed;
and the ids and words they rely on, tied to `apps/web/src`.
`tests/test_sign_in*.py` test the sign-in mode without a database or the app (the CLIs faked, the app a
stand-in served by Playwright routes): its arguments (each refused combination exits 2), the accounts' names against
the API's rules, passwords only on stdin, CLI errors cut to their last line without paths, the rows block, the
record holding no secret, a scrubbed or leftover secret failing the run, setup failures (web app down, CLI failed,
an interrupt, a break after the accounts) disabling what was tried, the outcome rules with their negatives (an
"unreachable" review alert, a document shown, a sign-out that leaves the session live, a sign-out failed page
without its alert or with it when signed out), and the app copy and markup
the checks read, tied to `apps/web/src`. pytest is in the `dev` dependency group (installed from the local uv cache).
