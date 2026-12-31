# User flows (S4.1)

Status: first version, 2026-12-25. Describes the flows **as built** on `s1-vertical-slice`, screen by screen, with the
API calls behind each step. None of the screens has been checked in a browser yet (follow-up 92), so this is what the
code does, not what a person has seen. No mockups with invented data: the screens themselves, built from real
recorded data (CLAUDE.md §9), are what gets reviewed. Open questions for the maintainer are at the end and after each flow.

Conventions:
- Web routes are in `apps/web/src/app/`. Every API call is made by the Next.js server (`apps/web/src/lib/api.ts`,
  `lib/review.ts`, `lib/runs.ts`, `lib/auth.ts`), never by the browser, with the session token forwarded when there is
  one. Without a session the API serves the loopback local-dev tenant (README, ADR 0019).
- Every state is shown as a word plus a text symbol, never by colour alone (`lib/status.ts`).
- Global: a header nav (Intake, Documents, Review, Runs, Design), a skip link, a theme switch, and a command palette
  (Ctrl+K or ⌘K) with the saved inbox views, "Go to documents" (`g d`), "Go to the review queue" (`g r`), "Go to
  runs" (`g u`, U11), go-to commands for Drive intake, sign-in and design tokens (without a `g` shortcut), and theme
  commands (`components/command-palette.tsx`). `?` (or the header's Keys button, or the palette's "Show keyboard
  shortcuts") opens a keyboard help listing every shortcut, global, palette, inbox and review, `g u` among them
  (`components/keyboard-help.tsx`, list in `lib/shortcuts.ts`; follow-up 295): a modal dialog, Escape closes it, Tab
  stays inside, and keys pressed while it is open don't reach the page. Not browser-checked.
- Every route has a loading and an error page of its own that names it (`/review`, `/design`, `/sign-in` got theirs in
  follow-up 304; `/integrations/drive`, `/documents`, `/runs` had them); the root `loading.tsx` and `error.tsx` now
  serve the overview only.

## 1. Upload → result

Upload in the inbox (U1, built 2026-12-27, not browser-checked): a "Choose files…" button (the keyboard path) inside a
drop zone on `/documents` (`documents/upload-panel.tsx`, `lib/upload.ts`). Each file gets its own `Idempotency-Key`
(`crypto.randomUUID`) when it is added and keeps it until an answer settles it, so Retry after a network error, a
timeout, a 429 or a 503 replays the same document instead of creating a second. Before sending, the browser checks the
size and the type by the file's first bytes (the API's `uploads.sniff_content_type` signatures); the API checks both
again. Files go two at a time to this server's `POST /documents/upload` (`documents/upload/route.ts`: same-origin
only, one `file` field, a UUID key), which forwards each with the session to the API. The cap is the API's default
20 MiB: `proxy.ts` leaves the upload route out of its matcher, since Next.js cuts a body over 10 MB for the proxy, and
the route applies the proxy's session and Host rule itself (follow-up 289; a 15 MiB probe on `next start` reached the
API whole on 2026-12-27). Each file has a row: Checking, Queued, Uploading n %, Uploaded or Already uploaded (with an
Open link and its status word), Refused (the reason; final; with a Sign in button when the session was missing or the
API refused it, follow-up 320) or Not uploaded (the reason and a Retry button). A screen reader hears each row's
outcome. The rows live in `lib/upload-store.ts`, outside the panel: moving to another page in the app and back keeps
them, uploads in flight finish into their rows, and a failed row still retries with its key; a reload or a closed tab
loses them (the panel warns first). The rows belong to the account that is signed in (`claim`, from `/whoami`): an
explicit sign-out empties them, another account signing in in the tab drops them before they show, and the same
account signing in again (the Sign in button on a refused row, follow-up 320) gets them back, a refused-for-session row
now retryable with its first key. Not browser-checked.

| Step | Who | Screen | API call |
|---|---|---|---|
| 1. Upload files | person | `/documents`: drop zone or Choose files | `POST /documents/upload` (web) → `POST /documents` with the file's `Idempotency-Key` |
| 1'. Send a file | API client (curl, n8n, a script) | none | `POST /documents` (multipart `file`, optional `Idempotency-Key`) → 201 with the document, or 200 `Idempotent-Replayed: true` on a retry |
| 1''. Send an email | API client | none | `POST /emails` (`message/rfc822`) → 201 with one document per accepted attachment and the skipped parts, or 200 when every attachment was already a document |
| 2. See it arrive | person | `/documents` (inbox) | `GET /documents?limit=50` (keyset page, newest first) |
| 3. Open it | person | `/documents/<id>` (result page) | `GET /documents/<id>/result` |
| 4. Read the result | person | same page | a GET every 3 s to the web route `/documents/poll?document=<id>` (→ `GET /documents/<id>/result`) until the document settles; the page reloads only when what it shows changed |
| 5. Retry or reprocess | person | same page, Actions | `POST /documents/<id>/retry` `{generation}` or `POST /documents/<id>/reprocess` `{from_position, generation}`, through Server Actions |

The result page (`documents/[id]/page.tsx`) has, top to bottom:
- **Status**: position, stage status (and the failed stage), generation, one sentence on what happens next
  (`describeProgress`). While `waiting`: the reason (spend cap, provider quota, provider paused), when it was
  deferred, and when it resumes if known. At `needs_review`: a link to the review queue.
- **Result**, when there is no extraction for the current generation yet: "No extraction yet for generation N", with
  the position.
- **Decision**: accepted or needs review, the rules version, and every rule with pass, fail or not applicable. Shown as
  "Validation hasn't run" when there is an extraction but no verdict.
- **Receipt**: each field with its state (Trusted, Check, Absent, or Not validated), line items in printed order.
  Values are untrusted document data and are rendered as text.
- **Provenance**: provider, model served, input mode, repair attempts, time.
- **Actions** (U2, `documents/[id]/result-actions.tsx`): "Retry the <stage> stage" while a stage is dead;
  "Reprocess…" opens an inline confirm panel (no browser dialog) asking "Parse again" (`from_position=received`) or
  "Extract again" (`parsed`; disabled until the document has a parse output), naming the new generation and that an
  open review task is closed as superseded. The panel sends the generation it was opened on; if the page moved on
  meanwhile it says so, and the API's 409 is shown in words ("the document moved to a newer generation since this
  page loaded"; "a job for that stage is already queued"). 404, 429 (with Retry-After), 503, timeout and unreachable
  each have a sentence. Sits after Provenance, as `DocumentResultView`'s children (follow-up 291).
- **Live updates** (U3): "Checks for changes every 3 seconds", "paused while this tab is hidden", or after a failed
  check "next try in n seconds" (the wait doubles per failure, up to 8 times; `lib/poll.ts`). The polls are GETs to
  the web route `documents/poll/route.ts`, not Server Actions, so Retry and Reprocess never wait behind one
  (follow-up 294); the route answers only same-site requests carrying `x-intake-poll: 1`, and a signed-out check
  is a 401 in words. Hiding the tab aborts the check in flight and schedules none until it shows again, then one
  runs at once (follow-up 313). Every open tab polls on its own.
- **When polling stops** (follow-up 296; `status-word.ts` `isSettled`, `stopReason`): once the document is
  delivered, rejected, at Needs review, or has a dead stage, and the line says which, in words. At Needs review an
  approval or rejection made on `/review` or in another tab shows only after a reload. A retry, a reprocess or a
  reload starts polling again. Before that it slows, never stops: after 10 unchanged answers toward every 15 s, and
  a waiting document is next checked at its `resumes_after`, at most 5 minutes away (first values, `lib/poll.ts`).

States: loading (`documents/[id]/loading.tsx`), not found for this tenant or not a UUID (`not-found.tsx`), API down
(`documents/error.tsx`: "Can't reach the Intake API" with a Try again button and the error digest), no extraction
yet, waiting, failed, needs review, accepted, delivered.

Gaps against the plan: the result page shows neither the page image nor the delivery log
(`GET /documents/<id>/deliveries` exists); uploads over 20 MiB go through the API only, if its cap is raised.
The Actions and the live-update line sit right after Status (follow-up 291); a 401 or 403 on retry or reprocess shows
a Sign in button, which revokes and forgets the refused session before the sign-in form (follow-up 320).

## 2. Review

Route `/review` (`review/page.tsx`, `review-workbench.tsx`, `receipt-panel.tsx`, Server Actions in `review/actions.ts`).
The page itself calls no API, so it loads when the API is down and reports that on the first action.

| Step | Key | Screen | API call |
|---|---|---|---|
| 0. Say who you are | | Signed in: the account is the reviewer and no name is asked. On the local-dev tenant: a name field (1–64 letters, digits or `. _ @ -`), remembered in a cookie scoped to `/review` | none |
| 1. Fetch the next task | `n` | Task view, or the empty state "No documents need review" | `POST /review/next` `{reviewer}` → `{task: TaskDetail | null}`. Claims the oldest open task, skipping ones other reviewers hold |
| 2. Read it | | Header (task, document, claimed by and when, link to the result page), the receipt with each field's state and any earlier edits | (part of step 1) |
| 3. Edit fields | `e`, then `Enter` to save | The receipt becomes a form; an empty field means "not printed on the receipt"; values are kept exactly as typed. Line items, and the add-ons under each, can be edited, removed and added; removing a line takes its add-ons with it | `POST /review/tasks/<id>/edit` `{generation, reviewer, edits: [{path, value}]}` → the updated task. A 422 is shown next to the field it names |
| 4a. Approve | `a` | Outcome "Approved"; the document moves to Accepted and delivery is queued | `POST /review/tasks/<id>/approve` `{generation, reviewer}` |
| 4b. Reject | `r`, type a reason | Outcome "Rejected" with the reason (1–500 characters, required) | `POST /review/tasks/<id>/reject` `{generation, reviewer, reason}` |
| 5. Reload after a timeout or conflict | | The task's current state | `GET /review/tasks/<id>` |

Single-key shortcuts work only when no text field has focus, with no modifier, and not mid-request. Approve and reject
are disabled while there are unsaved edits ("Save or discard your edits before deciding").

Failure and edge states (`NoticeView`), each with what was or wasn't saved:
- **API unreachable or unavailable**: nothing was changed; edits on screen are kept.
- **Timeout**: the change may or may not have been saved; offers Reload.
- **409 conflicts**, in plain words: the document was reprocessed since the task was shown (stale generation);
  another reviewer holds the task; the task was already approved, rejected or superseded. Offers Reload and Next task.
- **404**: the task no longer exists.
- **422**: the change was refused; problems are marked at their fields.
- **Stale task**: an open task whose document was reprocessed shows a warning with the new generation and position
  and can't be decided.
- **Superseded**: "Closed by a reprocess of the document, not decided by a person".
- **Claim lapse**: a claim lapses after 15 minutes without a fetch or edit (`review.CLAIM_TTL`, a first value, not
  measured); the task returns to the queue. If nobody took it, the first reviewer's next action claims it again;
  if another reviewer did, that action gets a 409.

Split view (U4, U5; built 2026-12-27, not browser-checked): on a wide screen the task shows the page image on the left
and the form on the right. The image comes from `/review/page-image/<document>/<page>?generation=<n>`, a web route
that forwards the session to `GET /documents/<id>/pages/<n>/image` (`intake_api.page_images`: one tenant check,
the type from the artefact's kind, `private` caching, no presigned URL); the page list is `GET /documents/<id>/pages`
through a Server Action. Zoom with `+` / `-` / `0` (when no text field has focus) or the buttons; the zoomed image
scrolls in a focusable frame. States: loading, no image stored for the generation, list or image failed (Try again;
the form works without it). The header fields are ordered Check, then Absent, then Trusted (then not validated); line
items stay in printed order, since their numbers are the receipt's lines.

Field outlines (U4, follow-up 299; built 2026-12-28, not browser-checked, and not yet drawn anywhere: the API serves no
layout, follow-up 410): "Show on page" beside a printed value (a toggle, `aria-pressed`), or focusing a field while
editing, outlines the lines of the parse's layout whose visible text holds that value, matched in the browser the
way validate grounds a value (`lib/field-boxes.ts`; not the line validate checked, which it doesn't record). Each
outline is a double line with a number; under the image the same lines are listed by number with their text, other
pages' matches have "Go to page N", and "Clear outlines" removes them, so nothing depends on colour or on seeing the
box. Text the parser marked as unseen is never outlined. States: layout loading, no layout served ("No field
outlines: …", the form and image work without it), layout read failed (Try again), no field chosen, the value not
printed, and the value on no visible line ("check it against the image"). The layout comes from
`GET /documents/<id>/layout?generation=<n>` through a Server Action; that API route does not exist yet.

## 3. Inbox views

Route `/documents` (`documents/page.tsx`, `inbox-table.tsx`, URL state in `lib/inbox.ts`).

- **Saved views** in a sidebar and in the command palette: All documents, Needs review, Waiting, Retrying, Failed,
  Rejected, Delivered. Each is a link with its filter in the query string, so it can be bookmarked.
- **Filter form**: position and stage status, applied with a button.
- **Upload** above the filter (§1).
- **Table**: File (link to the result page), Status, Source, Received, SHA-256. Status is the API's single
  `status_label` word with its symbol (U6); the stage is the detail, in the cell's tooltip and screen-reader text and
  in the peek panel. Source is Upload, API, Email, Drive or Dataset (U7). Keys: `j`/`k` move between rows, `Enter`
  opens the chosen row, `/` focuses "Find on this page" (filters the loaded rows by filename), Escape leaves it.
- **Peek panel** under the table (sticky at the bottom of the window): the chosen row's file, status word, stage,
  position, stage status (with the waiting reason and resume time), source and generation. The table scrolls under
  it, so a row chosen with `j`/`k` (or Tab) is scrolled clear of the panel, never left beneath it (seen in
  `browser-check-20261228-160147-5f5d`, clean `6c55695`).
- **Live updates** (U3): the page polls every 15 s (a GET to `/documents/poll?inbox=<query>` reading the same page and
  filter), paused while the tab is hidden (the check in flight aborted), slower after failures; it reloads only when a
  row changed or a row arrived. It stops only on a refused cursor.
- **Pages**: Newest, Newer, Older, by keyset cursor; the trail of earlier cursors lives in the URL.

API call: `GET /documents?limit=50&before=<cursor>&position=&stage_status=`: the API filters before it cuts the page
(follow-up 91), so a view's pages hold only that view's documents.

States: loading, API down (`error.tsx`), no documents yet (points to the upload control), no older documents, nothing
in this view, and a refused cursor (422: "That page link isn't valid",
link to the newest page).

## 4. Sign-in

Route `/sign-in` (`sign-in/page.tsx`, `sign-in-form.tsx`, `sign-in/actions.ts`, `lib/auth.ts`; ADR 0021, proposed).

| Step | Screen | API call |
|---|---|---|
| 1. Open `/sign-in` | Signed out: a form with Workspace (the tenant ID), Email, Password. Signed in: email, workspace, session end, Sign out | `GET /auth/session` (Bearer token) when a session cookie is present |
| 2. Sign in | On success, redirect to `/documents` | `POST /auth/sessions` `{workspace, email, password, transport: "token"}` → 201 with the token, kept in an HttpOnly cookie |
| 3. Sign out | `/sign-in?signed-out=1` "You're signed out", or `?signed-out=local` when the API couldn't be told (the session stays valid on the server until it expires) | `DELETE /auth/session` |

Errors: empty fields; one message for an unknown workspace, an unknown email, a disabled account or a wrong password
("Wrong workspace, email or password"); the API unreachable ("Sign-in is unavailable right now"); the API unable to
check a session. Accounts are created by an operator with `intake-users`; there is no sign-up or password reset in
the UI.

With `INTAKE_WEB_REQUIRE_SIGN_IN=1`, every page without a session cookie redirects to `/sign-in` (`src/proxy.ts`), and
no API call is made without a token. Off by default, so local development uses the loopback tenant.

## 5. Runs dashboard

Route `/runs` (`runs/page.tsx`, `summary-panel.tsx`, `tables.tsx`, `accuracy-panel.tsx`, `lib/runs.ts`).

- **Filters**: summary window (last hour, 24 hours, 7, 30 or 90 days), stage, outcome; Clear filters. Stage and
  outcome apply to the stage-runs table only.
- **Summary**: per stage, runs by outcome and the p50 and p95 duration of succeeded runs, each with the number of rows
  behind it; model calls per provider and model with token, cost and latency totals. Computed by Postgres from the rows
  in the window. API: `GET /runs/summary?hours=<h>`.
- **Stage runs**: every stage attempt, newest first, keyset pages. API: `GET /runs/stages?stage=&outcome=&before=`.
- **Model calls**: every recorded extraction run without the model's output. API: `GET /runs/models?before=`.
  Identifiers (model names, hashes, document IDs, error classes) never break inside themselves; requested and served
  wrap only at the arrow between them, and file names wrap only when one is longer than its column (seen in
  `browser-check-20261228-160147-5f5d`, clean `6c55695`).
- **Accuracy**: always the empty state "No eval run recorded yet". Eval results are run records in `docs/runs/`, not
  database rows, and no API serves them (follow-up 97).

States: each panel loads on its own and shows its own error or bad-cursor message; when all three reads fail the page
shows `runs/error.tsx`; empty states for no stage run, no model call, and no match for the filters.

## 6. Failure states across the flows

| What failed | Where a person sees it | What they can do today |
|---|---|---|
| API down | Home page ("API unreachable"), inbox and result pages (`error.tsx`), runs (`runs/error.tsx`), review (notice on the first action), sign-in ("unavailable") | Start the API and press Try again or reload |
| A stage is `retrying` | Inbox status "Retrying"; result page: "failed and is being retried automatically" | Wait |
| A stage is `waiting` (spend cap, provider quota, provider paused) | Inbox "Waiting" view; result page: reason, since when, resume time when known | Wait; it resumes on its own. A wait that outlasts the runner's limit stops and needs a manual retry |
| A stage is `dead` | Inbox "Failed" view; result page "Failed at <stage>" | "Retry the <stage> stage" on the result page (or `POST /documents/<id>/retry`) |
| Wrong result wants a fresh run | result page | "Reprocess…", then Parse again or Extract again, then confirm |
| Rejected in review | Inbox "Rejected" view; task outcome with reason | None (final) |
| Webhook delivery failed | Not shown in the UI | `GET /documents/<id>/deliveries`; a dead deliver stage is retried like any stage |
| Upload refused (411, 413, 415, 422, 429, 503) | The file's row in the inbox upload list, in words; the API client for API uploads | A refusal (413, 415, 422): fix the file. 429, 503 or a lost connection: Retry, with the same key |
| A poll fails | "Couldn't check for changes … next try in n seconds" under the filter or the actions | Nothing: it backs off and keeps trying; the page keeps its last state |

## 7. Overview and header

Route `/` (`app/page.tsx`, `loading.tsx`, `error.tsx`; U13, built 2026-12-27, not browser-checked):
- **API line**: ready, up with the database unreachable, or unreachable (`GET /healthz/ready`).
- **Documents**: one figure per inbox view (Needs review, Failed, Waiting, Retrying, Rejected, Delivered, All), each
  a link to that view, from `GET /overview` (`intake_api.overview`: the tenant's documents counted by position and
  stage status in one query, with the database's count time).
- **Review queue** (follow-up 340): `review_tasks` of the same answer, in words under the figures: how many tasks the
  queue offers and how many are free to claim now (`lib/overview.ts` `reviewQueue`), with a link to `/review` when one
  is free. States: no task open; every open task held by a reviewer (a claim lapses after 15 minutes); some free; an
  older API that sends no task counts (only the document figure shows); and, as a second line, documents at Needs
  review that no offered task covers (the figure counts documents, the queue counts tasks), linked to that view.
  Empty state: no documents yet.
- **Recent stage runs**: the newest 5 from `GET /runs/stages?limit=5`, each linked to its document; link to `/runs`.
- **Model providers**: `providers` of `GET /runs/summary?hours=24` (global, not the workspace's).
Each panel loads and fails on its own (a role="alert" line naming the API); the page's error boundary covers the rest.

Header (U9): signed in, a button with the account's email (and the workspace's name when `/whoami` sends
`tenant_name`, follow-up 273) opens a panel with the account, the workspace ID, Sign out and a link to the session
details; Escape or a click outside closes it. A refused session shows "Your session ended" and Sign in; signed out,
a Sign in link. Without a session cookie the header makes no API call (`lib/account.ts`, read by
`components/account-header.tsx`).

## Open UX questions for the maintainer

"Built" in the decisions below means built and tested in code. Since 2026-12-28 the screens have been seen in
browser smoke runs (latest `browser-check-20261229-225811-6116`; 92 and 302 closed), which are not an accessibility
audit (115); what is still unseen is listed in follow-ups 292, 95 and 299.

1. **Upload in the UI.** Should the inbox get an upload control (drag and drop, with an `Idempotency-Key` per file),
   or does upload stay API-only for the MVP?
   **Decided 2026-12-27 (U1):** drag and drop in the inbox, a key per file. Built (§1); not browser-checked.
2. **Retry and reprocess buttons.** Both exist in the API with a generation guard. Add them to the result page? If
   so, should reprocess ask "parse again" or "extract again" (`from_position`), and confirm first?
   **Decided 2026-12-27 (U2):** both buttons; reprocess asks parse again or extract again, with a confirm first. Built
   (§1) with an inline confirm panel.
3. **Live updates.** D17 decided polling now; nothing polls. Which screens should poll (result page until a final
   state, inbox, review empty state), and how often?
   **Decided 2026-12-27 (U3):** the result page every 3 s until a final state, the inbox every 15 s, paused while the
   tab is hidden. Built (§1, §3); the review empty state doesn't poll. A waiting (deferred) document is next checked
   at its `resumes_after`, at most 5 minutes away, and a result whose answer stops changing slows to the inbox's 15 s
   (`lib/poll.ts` `answerDelay`; review of wave 11), so a day-long quota pause doesn't poll every 3 s. The polls moved
   from Server Actions to a GET route (follow-up 294), a hidden tab aborts its check in flight (313), and the result
   page says why it stopped (296; §1).
4. **Page image in review.** D16's split view needs the page image beside the form. Serving artefacts to the web app
   means presigned URLs after a tenant check (ADR 0013) or a proxied read through the API. Which, and should field
   boxes from the layout artefact be drawn on the image?
   **Decided 2026-12-27 (U4):** the image beside the form, served through the API (one access check), field boxes
   later. Built (§2); field outlines built in the web app (§2), waiting on an API layout route (follow-up 410).
5. **Flagged fields first.** Should review order fields Check first, then Absent, then Trusted, as D16 says, or keep
   the receipt's printed order and only mark them?
   **Decided 2026-12-27 (U5):** flagged fields first: Check, then Absent, then Trusted. Built for the header fields;
   line items keep printed order (§2).
6. **One status word or two columns.** The API returns ADR 0012's single `status_label` (Received, Processing, Needs
   review, Accepted, Rejected, Delivered, Retrying, Waiting, Failed); the inbox shows Position and Stage as two
   columns instead. Which should the inbox lead with?
   **Decided 2026-12-27 (U6):** the single status word; the stage as detail. Built (§3).
7. **Source column.** Email and dataset documents are not told apart from uploads in the inbox (`source` is in the
   API response but not shown). Add it?
   **Decided 2026-12-27 (U7):** yes, a Source column. Built (§3).
8. **Server-side filters.** Inbox filters work on one loaded page only. Should the API get `position` and
   `stage_status` filters before more views are added?
9. **Sign-in placement.** `/sign-in` is reachable from the palette but has no link in the header, and the header
   doesn't show who is signed in or offer sign-out. Add both?
   **Decided 2026-12-27 (U9):** the header shows the signed-in name and tenant, with a menu holding Sign out; a Sign
   in link when signed out. Built (§7); the tenant name shows once `/whoami` sends it.
10. **Settings screen.** PROJECT.md §9 lists a settings screen for API keys and webhooks with a delivery log; today
    these are CLIs and API calls only. In scope for S4, or later?
11. **Shortcuts for runs.** `g d` and `g r` exist; runs has a palette command but no `g` shortcut. Add one (`g u` or
    similar)?
    **Decided 2026-12-27 (U11):** `g u` goes to Runs. Built (palette, the inbox's key list and the `?` help).
12. **Reviewer identity on the local tenant.** Without sign-in the reviewer name is self-reported. Keep that for local
    development, or require sign-in for review?
    **Decided 2026-12-27 (U12):** no change: no sign-in required to review locally.
13. **Home page.** `/` shows only the API status and a link to documents, with "Screens arrive with the S1 prototype"
    copy that is now stale. Redirect `/` to `/documents`, or make it an overview?
    **Decided 2026-12-27 (U13):** an overview: counts needing review, failures, recent runs and provider status.
    Built (§7).
