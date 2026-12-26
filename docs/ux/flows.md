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
  (Ctrl+K or ⌘K) with the saved inbox views, "Go to documents" (`g d`), "Go to the review queue" (`g r`), go-to
  commands for design tokens, runs and sign-in (those three without a `g` shortcut), and theme commands
  (`components/command-palette.tsx`; the runs and sign-in commands are being added in the same working tree as this
  document).

## 1. Upload → result

There is no upload screen. Documents arrive through the API only.

| Step | Who | Screen | API call |
|---|---|---|---|
| 1. Send a file | API client (curl, n8n, a script) | none | `POST /documents` (multipart `file`, optional `Idempotency-Key`) → 201 with the document, or 200 `Idempotent-Replayed: true` on a retry |
| 1'. Send an email | API client | none | `POST /emails` (`message/rfc822`) → 201 with one document per accepted attachment and the skipped parts, or 200 when every attachment was already a document |
| 2. See it arrive | person | `/documents` (inbox) | `GET /documents?limit=50` (keyset page, newest first) |
| 3. Open it | person | `/documents/<id>` (result page) | `GET /documents/<id>/result` |
| 4. Read the result | person | same page | none: the page shows the state at load time |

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

States: loading (`documents/[id]/loading.tsx`), not found for this tenant or not a UUID (`not-found.tsx`), API down
(`documents/error.tsx`: "Can't reach the Intake API" with a Try again button and the error digest), no extraction
yet, waiting, failed, needs review, accepted, delivered.

Gaps against the plan: no upload in the UI; no automatic refresh (D17 says polling now; nothing polls, so a person
reloads to see progress); the result page shows neither the page image nor the delivery log
(`GET /documents/<id>/deliveries` exists).

## 2. Review

Route `/review` (`review/page.tsx`, `review-workbench.tsx`, `receipt-panel.tsx`, Server Actions in `review/actions.ts`).
The page itself calls no API, so it loads when the API is down and reports that on the first action.

| Step | Key | Screen | API call |
|---|---|---|---|
| 0. Say who you are | | Signed in: the account is the reviewer and no name is asked. On the local-dev tenant: a name field (1–64 letters, digits or `. _ @ -`), remembered in a cookie scoped to `/review` | none |
| 1. Fetch the next task | `n` | Task view, or the empty state "No documents need review" | `POST /review/next` `{reviewer}` → `{task: TaskDetail | null}`. Claims the oldest open task, skipping ones other reviewers hold |
| 2. Read it | | Header (task, document, claimed by and when, link to the result page), the receipt with each field's state and any earlier edits | (part of step 1) |
| 3. Edit fields | `e`, then `Enter` to save | The receipt becomes a form; an empty field means "not printed on the receipt"; values are kept exactly as typed | `POST /review/tasks/<id>/edit` `{generation, reviewer, edits: [{path, value}]}` → the updated task. A 422 is shown next to the field it names |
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

Gaps against the plan: D16 asks for a split view with the page image beside the form and flagged fields first. The
screen shows no page image (the API serves none to the web app yet) and lists fields in the receipt's fixed order.

## 3. Inbox views

Route `/documents` (`documents/page.tsx`, `inbox-table.tsx`, URL state in `lib/inbox.ts`).

- **Saved views** in a sidebar and in the command palette: All documents, Needs review, Waiting, Retrying, Failed,
  Rejected, Delivered. Each is a link with its filter in the query string, so it can be bookmarked.
- **Filter form**: position and stage status, applied with a button.
- **Table**: File (link to the result page), Position, Stage, Received, SHA-256. Keys: `j`/`k` move between rows,
  `Enter` opens the chosen row, `/` focuses "Find on this page" (filters the loaded rows by filename), Escape leaves it.
- **Pages**: Newest, Newer, Older, by keyset cursor; the trail of earlier cursors lives in the URL.

API call: `GET /documents?limit=50&before=<cursor>`; a filtered view loads `limit=200`. The API has no filter, so the
web app filters the page it loaded and says so ("Filtered in the web app: n of the m documents on this page match").

States: loading, API down (`error.tsx`), no documents yet (points to `POST /documents`), no older documents, nothing
in this view on this page (says whether older pages exist), and a refused cursor (422: "That page link isn't valid",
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
- **Accuracy**: always the empty state "No eval run recorded yet". Eval results are run records in `docs/runs/`, not
  database rows, and no API serves them (follow-up 97).

States: each panel loads on its own and shows its own error or bad-cursor message; when all three reads fail the page
shows `runs/error.tsx`; empty states for no stage run, no model call, and no match for the filters.

## 6. Failure states across the flows

| What failed | Where a person sees it | What they can do today |
|---|---|---|
| API down | Home page ("API unreachable"), inbox and result pages (`error.tsx`), runs (`runs/error.tsx`), review (notice on the first action), sign-in ("unavailable") | Start the API and press Try again or reload |
| A stage is `retrying` | Inbox Stage column "Retrying"; result page: "failed and is being retried automatically" | Wait |
| A stage is `waiting` (spend cap, provider quota, provider paused) | Inbox "Waiting" view; result page: reason, since when, resume time when known | Wait; it resumes on its own. A wait that outlasts the runner's limit stops and needs a manual retry |
| A stage is `dead` | Inbox "Failed" view; result page "Failed at <stage>" | Nothing in the UI: `POST /documents/<id>/retry` `{generation}` from an API client |
| Wrong result wants a fresh run | result page | Nothing in the UI: `POST /documents/<id>/reprocess` `{from_position, generation}` |
| Rejected in review | Inbox "Rejected" view; task outcome with reason | None (final) |
| Webhook delivery failed | Not shown in the UI | `GET /documents/<id>/deliveries`; a dead deliver stage is retried like any stage |
| Upload refused (411, 413, 415, 422, 503) | The API client only | Fix and resend; nothing was created |

## Open UX questions for the maintainer

1. **Upload in the UI.** Should the inbox get an upload control (drag and drop, with an `Idempotency-Key` per file),
   or does upload stay API-only for the MVP?
2. **Retry and reprocess buttons.** Both exist in the API with a generation guard. Add them to the result page? If
   so, should reprocess ask "parse again" or "extract again" (`from_position`), and confirm first?
3. **Live updates.** D17 decided polling now; nothing polls. Which screens should poll (result page until a final
   state, inbox, review empty state), and how often?
4. **Page image in review.** D16's split view needs the page image beside the form. Serving artefacts to the web app
   means presigned URLs after a tenant check (ADR 0013) or a proxied read through the API. Which, and should field
   boxes from the layout artefact be drawn on the image?
5. **Flagged fields first.** Should review order fields Check first, then Absent, then Trusted, as D16 says, or keep
   the receipt's printed order and only mark them?
6. **One status word or two columns.** The API returns ADR 0012's single `status_label` (Received, Processing, Needs
   review, Accepted, Rejected, Delivered, Retrying, Waiting, Failed); the inbox shows Position and Stage as two
   columns instead. Which should the inbox lead with?
7. **Source column.** Email and dataset documents are not told apart from uploads in the inbox (`source` is in the
   API response but not shown). Add it?
8. **Server-side filters.** Inbox filters work on one loaded page only. Should the API get `position` and
   `stage_status` filters before more views are added?
9. **Sign-in placement.** `/sign-in` is reachable from the palette but has no link in the header, and the header
   doesn't show who is signed in or offer sign-out. Add both?
10. **Settings screen.** PROJECT.md §9 lists a settings screen for API keys and webhooks with a delivery log; today
    these are CLIs and API calls only. In scope for S4, or later?
11. **Shortcuts for runs.** `g d` and `g r` exist; runs has a palette command but no `g` shortcut. Add one (`g u` or
    similar)?
12. **Reviewer identity on the local tenant.** Without sign-in the reviewer name is self-reported. Keep that for local
    development, or require sign-in for review?
13. **Home page.** `/` shows only the API status and a link to documents, with "Screens arrive with the S1 prototype"
    copy that is now stale. Redirect `/` to `/documents`, or make it an overview?
