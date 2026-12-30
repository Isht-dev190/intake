# 0024 Google Drive intake: drive.readonly, tokens in their own table, a polled folder scan run by the API's poller

Status: accepted (2026-12-27, by the maintainer: scope `drive.readonly`). Previously: proposed (built in 6.2 on 2026-12-26; awaiting the maintainer's decision). No call to Google has been made:
every test uses a scripted transport.

## Context
- **S6.2 (docs/PROJECT.md, S6 row; kept in 6.2 by the 2026-12-21 decision batch):** a tenant picks one Google Drive
  folder and its receipt files become documents (receipts only, D35).
- **Fixed with the maintainer:** a "Web application" OAuth client, redirect URI exactly
  `http://127.0.0.1:8000/integrations/google-drive/callback`, its JSON saved as
  `infra/local/credentials/api/google_oauth_client.json`, the consent screen in Testing with the maintainer as the
  only test user. In Testing, a refresh token expires after 7 days.
- **CLAUDE.md §5 and §8:** third-party calls run through a durable queue with timeouts, backoff with jitter,
  idempotency keys and dead letters; OAuth tokens live only in the service that calls the integration (the API or the
  deliver worker); least-privilege scopes.
- **Existing parts:** `documents.store_document` stores, dedupes by idempotency key and queues the parse job;
  `queue.RetryPolicy` is the backoff; ADR 0018 keeps webhook secrets in a table only `deliver` can read.
- **What Google's docs say** (accessed 2026-12-26):
  - [Choose Google Drive API scopes](https://developers.google.com/workspace/drive/api/guides/api-specific-auth):
    `drive.file` (non-sensitive) covers files the app creates, opens, or that a person shares with it through the
    Google Picker or the app's own picker; `drive.readonly` (restricted) is "View and download all your Drive files";
    `drive.metadata.readonly` (restricted) is metadata of all files, not their content.
  - [Using OAuth 2.0 to access Google APIs](https://developers.google.com/identity/protocols/oauth2): an external app
    in "Testing" "is issued a refresh token expiring in 7 days" unless it asks only for name, email and profile.
  - [OAuth 2.0 for web server apps](https://developers.google.com/identity/protocols/oauth2/web-server):
    `access_type=offline` for a refresh token, `prompt=consent`, `state`; `invalid_grant` means "authenticate the user
    again"; granular consent lets a person grant only some scopes; the revoke endpoint is
    `https://oauth2.googleapis.com/revoke`.
  - [OAuth 2.0 for installed apps](https://developers.google.com/identity/protocols/oauth2/native-app): PKCE
    (`code_challenge`, `code_challenge_method=S256`, `code_verifier` of 43 to 128 unreserved characters).
  - [files.list](https://developers.google.com/workspace/drive/api/reference/rest/v3/files/list): `q`, `pageSize` up
    to 1000, `pageToken`/`nextPageToken`, `supportsAllDrives`, `includeItemsFromAllDrives`, `incompleteSearch`.
  - [Download and export files](https://developers.google.com/workspace/drive/api/guides/manage-downloads):
    `files.get` with `alt=media` for blob files; Google Docs need `files.export`.
  - [Push notifications](https://developers.google.com/workspace/drive/api/guides/push): the receiver must be HTTPS
    with a valid certificate for its hostname; a files channel lasts at most a day, a changes channel a week, and
    channels are renewed by hand.
- **Confidence / what I could not verify:** the web-server page I read does not list `code_verifier` for the token
  exchange of a Web-application client (the installed-app page does); that Google accepts PKCE there is assumed, as
  is common OAuth practice, and is the first thing the maintainer's real connect will show. That an unverified
  Testing app may request the restricted `drive.readonly` scope for its listed test users (with an "unverified app"
  warning) is from memory of Google's verification rules, not from a page read today. Whether picking a folder in the
  Picker under `drive.file` exposes files later added to it: forum reports (not Google docs) say it grants the folder
  object only, not its contents. Whether a file uploaded through the Drive web UI or Drive for desktop keeps its local
  modification time as `modifiedTime` is not verified (it matters for option C3 below).

## Options
Scope:
- **S1 `drive.file` (least privilege, non-sensitive, simplest to verify):** the app sees only files it created or
  that a person picks for it. A watched folder sees nothing a person drops into it from Drive itself; it would need a
  Picker step per file in our UI (a browser Picker integration and a Picker API key). Not a watched folder.
- **S2 `drive.metadata.readonly` plus a per-file grant:** lists the folder, but metadata only; the bytes still need a
  per-file `drive.file` grant through the Picker. Restricted anyway, so no gain over S3 on verification.
- **S3 `drive.readonly`:** read access to every file in the account, so the folder's contents are visible however
  they got there. Restricted: a public launch needs Google's verification and a security assessment, outside the $0
  budget; fine in Testing for listed test users.

Where refresh tokens live:
- **T1 a column on the connection row (simplest).** Every read of a connection reads the token too.
- **T2 a `drive_tokens` table, as ADR 0018's `webhook_secrets`:** only the role that calls Drive has any right on it;
  the connection table holds no secret.
- **T3 T2 plus encryption at rest with a key outside the database.** Protects a stolen dump; needs a key store and
  rotation we don't have.

Which service polls:
- **P1 a task inside the API process.** No new process, but a provider outage or a slow poll shares the API's event
  loop, and several API processes would race.
- **P2 a Procrastinate job (ADR 0011) in a new `drive` queue, run by a worker with its own database role.** The most
  uniform; needs a new role, its credentials folder, Compose service and `intake-worker` wiring, and gives that new
  role the OAuth client secret (CLAUDE.md §8 places OAuth tokens in the API or deliver only).
- **P3 a job in the deliver worker.** Deliver may hold OAuth tokens (§8) but has no right to create documents or write
  uploads, and is the outbound side; it would need both.
- **P4 the API service's own poller process (`python -m intake_api.drive poll`), as the `api` role with the API's
  object-store keys, with the durable state on the connection row:** `next_poll_at`, a lease, failure count, last
  error class and the page token; claimed with one conditional `UPDATE`, fenced by the lease; due connections found
  through a definer function returning tenant and connection IDs only.

Polling vs push, and the cursor:
- **C1 push (`changes.watch`):** needs a public HTTPS receiver with a valid certificate; there is none (loopback,
  $0), and channels expire within a week.
- **C2 `changes.list` with a start page token:** catches moves into the folder; reads every change in the whole
  Drive and filters, so it sees metadata of unrelated files.
- **C3 `files.list` on the folder with a `modifiedTime` cursor:** cheap, but a file moved into the folder, or uploaded
  with an older preserved modification time, is never seen.
- **C4 `files.list` of the whole folder each poll, the page token as the resume cursor, deduped by idempotency key:**
  sees everything in the folder however it got there; costs one list call per 1000 files per poll.

## Decision
S3, T2, P4, C4, each behind configuration where it can be (`INTAKE_DRIVE_SCOPE` also accepts `drive.file`).

- **Connect:** `GET` (a 303 for a browser) or `POST /integrations/google-drive/connect` makes a state
  `<tenant hex>.<32 random bytes>`, a PKCE verifier and a browser binding value; stores the SHA-256 of the state and
  of the binding, the verifier, the caller (`dev`, `key:<prefix>` or `user:<id>`), a 10-minute expiry; sets the
  binding as an HttpOnly, SameSite=Lax cookie on the callback path; at most 10 live authorizations per tenant.
- **Callback:** marks the state used first (one use, even if what follows fails), then checks the binding cookie
  (constant-time) and the expiry, then exchanges the code with the verifier. The exchange is the one Google call in
  a request: the code lives minutes and a person is waiting; a failure answers "connect again" and is never retried.
  A grant without the Drive scope, or without a refresh token, stores nothing.
- **Tokens:** `drive_tokens` (migration 0019): `api` alone can read it. Access tokens are never stored.
- **Poller (P4):** every `tick_s` (30 s), `intake_drive_due` lists due connections; each poll claims its row (lease
  15 min), refreshes the access token, lists the folder from the stored page token, skips files whose metadata rules
  them out (Google Docs, a type outside the upload allow-list, a size over the upload cap, no checksum), skips files a
  document already holds (`drive:<file id>:<md5>`) or that an earlier poll downloaded and refused
  (`drive_skipped_files`), and downloads the rest within the upload cap, verifies the md5, sniffs the type from the
  bytes and calls `store_document`. Migration 0019 makes `drive:` keys never expire, as `email:` keys don't.
- **Failures:** per-call timeout 20 s (a download 60 s), poll deadline lease minus 60 s. A transient failure (timeout,
  429, 5xx, 401, a Drive rate-limit 403, the store unavailable) backs off with full jitter (`RetryPolicy`, 30 s base,
  1 h cap); after 8 in a row, or at once for one that can't succeed (folder gone, other 403, a refused client), the
  connection is `failed` (the dead letter). `invalid_grant` on refresh sets `reconnect_needed`, never retried.
  `POST .../retry` re-arms a failed connection; reconnecting re-arms the same connection.
- **Rate per tenant:** at most `max_calls_per_poll` (40) Google calls per poll and one poll per `poll_interval_s`
  (300 s) per connection, so at most 40 calls per 5 minutes per tenant. First values, not measured.

## Consequences
- A watched folder works however files reach it, and a re-poll, a crash between the store and the cursor, or two
  pollers racing never duplicate a document.
- The API service can read every file in the connected account (`drive.readonly`). The data handled is still only the
  chosen folder's, but the token is broader than the feature: the main reason to revisit.
- The poller is a second process the operator must run (`python -m intake_api.drive poll`); it is not yet an
  `intake-worker` subcommand or a Compose service.
- Scanning the whole folder each poll grows with the folder: one list call per 1000 files.
- Choosing a folder imports what is already in it: the runbook says to use a folder kept for receipts.
- Disconnect deletes our copy of the refresh token but does not revoke the grant at Google (that would be a third
  call from a request, or a queued revoke not built yet); the runbook says where to remove it.
- `intake_drive_due` lets `api` learn which tenants have a due Drive connection (IDs only), the same class of
  cross-tenant read as `intake_model_spend_today`.
- Departs from CLAUDE.md §5's "every third-party call through the durable queue" twice, not once: the code exchange
  is a call inside the callback request (above), and the poll loop does not use the Procrastinate queue (ADR 0011)
  at all. P4 rebuilds what the queue gives on the connection row instead: the claim and lease, `next_poll_at` as the
  schedule, the failure count with `RetryPolicy` backoff and jitter, and `failed` as the dead letter. The reason is
  §8's credential placement (P2 would give a new worker role the OAuth client secret); the cost is a second retry
  mechanism to keep correct, with no `procrastinate_jobs` row to inspect.
- Migration 0019 fixes S3 (the `drive.readonly` CHECK), T2 (plaintext tokens in `drive_tokens`) and P4 (`api` as the
  poller, the `intake_drive_due` definer) in the schema. A shipped migration is never edited (CLAUDE.md §6), so
  choosing T3 or P2 after it reaches `main` means new migrations: decide this ADR before the PR merges.

## Review fixes (2026-12-26; within the decision, for the maintainer to confirm)
- **One bad file no longer stops a folder.** Only the token refresh and the folder listing dead-letter a connection.
  A download Drive refuses for that file (a 403 that is not a rate limit, a 400) is recorded in
  `drive_skipped_files` as `download_refused`, a file the store or database refuses (not transiently) as
  `store_refused`, and bytes that don't match their listed md5 as `checksum_mismatch`; the scan goes on. The status
  route counts the first two (`files_refused`) and says to fix and retry; `POST .../retry` forgets them, so the next
  poll tries those files again (`api` gets DELETE on `drive_skipped_files`, migration 0019, unshipped). A
  rate-limit 403 on a download still backs the whole poll off. Cost: a misconfigured store refuses every file one
  by one instead of stopping the connection; each refusal is an error log line and the status shows the count.
- A listing Drive flags `incompleteSearch` makes the scan `partial`, logged.
- The poller reports to Sentry as a worker (`queue=drive`), once per transition to `failed`.

## Revisit when
- The app is to be used beyond its test users (verification for a restricted scope), or a Picker-based flow is
  built: then S1 (`drive.file`) with per-file grants.
- A folder grows past a few thousand files, or moves need catching cheaply: C2 (`changes.list`).
- A public HTTPS host exists and polling latency matters: C1.
- A key store exists: T3.
- The worker fleet is reorganised (Compose services per worker): P2, a `drive` queue in Procrastinate.

## Completion before the first real connect (2026-12-26; within the decision, for the maintainer to confirm)
- **The poller is `intake-worker drive`** (follow-up 146), still P4: the same `run_poller`, as the `api` role with the
  API's object-store keys and OAuth client file, not a Procrastinate queue. Compose runs it as `drive-poller` behind
  the profile `drive`, mounting from `infra/local/credentials/api` read-only only the files it uses (the database
  password, the object-store keys and `google_oauth_client.json`, one bind each; follow-up 210), so a plain `docker
  compose up` does not start it and no other service's credentials reach it. `python -m intake_api.drive poll` stays as the same command.
- **Disconnect queues a revoke at Google** (follow-up 148). Options considered: (a) call the revoke endpoint inside the
  `DELETE` request (simplest; a third Google call from a request, and lost if Google is down); (b) a Procrastinate
  job (needs a new `intake_enqueue_*` definer, as `api` may not write `procrastinate_jobs`, and a second worker loop
  in the poller); (c) the connection row as the work item, scheduled by the poller's own lease, `next_poll_at`,
  failure count and dead letter. Chosen: (c), consistent with P4. `drive_connections.revoke_status` (`pending`,
  `revoked`, `failed`, `superseded`; disconnected rows only) and `intake_drive_due` also returning pending revokes
  were **added to migration 0019 itself**, which has not reached `main`; a database already at 0019 must re-run it
  (the Drive tables are empty until the first real connect). The token is deleted when the revoke ends, whether
  Google revoked it, said it was already invalid (`invalid_token`), refused it (`RevokeRefused`) or it failed 8 times
  in a row; a failed revoke is reported to Sentry once and the status tells the person to remove the access by hand.
  A reconnect before the revoke ran supersedes it and deletes the old token unrevoked, because Google's revoke may end
  the account's whole grant, the new consent included (Google's page says revoking an access token also revokes its
  refresh token; that revoking one refresh token ends the grant is assumed, not verified).
- **The callback is rate-limited per client address** (follow-up 154), in the API process, before any database work:
  `callback_limit` 20 per `callback_window_s` 60 s (first values, not measured), at most 1024 addresses tracked (a new
  one is refused while that many are live). The address is the TCP peer, the browser itself while the redirect URI is
  the API's own loopback address; behind a proxy it would be the proxy's (follow-up 110's trusted identity). A shared
  count on top of this one is built and proposed in the amendment of 2026-12-28 below.
- **Web screen** (follow-up 149): `/integrations/drive` shows the status, the folder form, poll/retry and a two-step
  disconnect through the Next.js server; connecting is a link the browser opens on the API's own connect route
  (`connect_url` in the status, the redirect URI's origin), because the binding cookie must be set by the host the
  callback returns to. The callback still answers JSON rather than redirecting back to the web app.

## Review fixes of 2026-12-26 (within the decision, for the maintainer to confirm)
- **The revoke is its own migration, 0020.** Migration 0019 had been pushed to the PR branch (76e848a), so editing it
  broke CLAUDE.md §6 and left a database already at 0019 (the dev `intake` was) without `revoke_status` and with
  Alembic calling it current. 0019 is back as pushed; `0020_drive_revoke.py` adds the column, its CHECKs, the column
  grant, the new `intake_drive_due` body and the due index; the Sheets migration became 0021. A database at 0019
  upgrades in place (`test_a_database_at_0019_upgrades_in_place_and_keeps_its_drive_connection`). The "re-run 0019"
  instruction above is replaced by `uv run intake-db setup` (an upgrade), closing follow-up 164.
- **A Drive revoke is skipped while the tenant has a Google Sheets target** (ADR 0025). Both use one OAuth client, and
  Google's revoke may end the client's whole grant for the account, so a Drive disconnect could silently end the
  Sheets export (`reconnect_needed` at its next run). Options: (a) a separate OAuth client for Sheets (cleanest; a
  second Google Cloud client and a second file for the maintainer to set up, and the two consents still show one app
  if both are in one project); (b) skip the revoke while a Sheets target exists, delete the Drive token unrevoked and
  say so (`revoke_status = 'skipped_shared'`, the status's `action` and the screen explain it and how to remove the
  access by hand); (c) revoke anyway and warn. Chosen: (b), with no new Google setup; (a) stays open for the
  maintainer (follow-up 172). The check runs when the poller claims the revoke; a Sheets connect landing between
  that claim and Google's answer is not covered. Sheets' own disconnect revokes nothing yet (follow-up 168), so it
  can't end Drive's grant. Test: `test_a_disconnect_while_a_sheets_target_lives_deletes_the_token_without_a_revoke`.
- **A revoke already sent can't be called back.** A reconnect that lands after the poller sent the revoke supersedes
  it in the database, but Google may still end the new grant; the new connection's first poll then sets
  `reconnect_needed` and the person connects once more. The docstrings no longer say the in-flight revoke "writes
  nothing more" without that caveat.
- **An unexpected exception in a poll or a revoke** (a bug, or a Google answer of a shape no check expects) is now
  the connection's dead letter, error class `UnexpectedError`, instead of ending the poller process; a database
  error still propagates to the loop, which logs it and leaves the lease to lapse.

## Amendment 2026-12-27: picking the folder by name (maintainer decision A3)

Connecting should be a few clicks, with no ID to paste. Within the decision above (scope `drive.readonly`, the poller
as the only importer), built as:
- **A folder list** `GET /integrations/google-drive/folders`: the API refreshes the stored token (keeping a rotated
  one) and lists the top level of the account's My Drive, folders only (`'root' in parents and mimeType =
  'application/vnd.google-apps.folder' and trashed = false`, fields `id,name`, by name), up to two pages; a longer list
  is cut and says so (`truncated`). This is a Google call made inside a request, where the decision above keeps Google
  calls in the poller: a person is waiting for this one, it reads only folder names, and it counts against the tenant's
  rate limit. Names are untrusted display strings: control and format characters are dropped, NFC, at most 200
  characters; an entry whose ID isn't a Drive ID is left out. No connection is a 404, a refused grant or a connection
  marked `reconnect_needed` a 409, a Drive failure a 503 (transient) or 502.
- **The picked folder's name** goes with its ID to `PUT .../folder` and is stored in `drive_connections.folder_name`
  (migration 0026) for the status to show; display only, never checked against Drive, cleared when a folder is given by
  ID. The ID field stays, for a folder inside another folder or on a shared drive (the list shows only the top level).
- **Back to the web screen** (follow-up 162): after the callback a browser (one that asks for `text/html`) gets a 303
  to `INTAKE_DRIVE_RETURN_URL` (default `http://127.0.0.1:3000/integrations/drive`, the local web app) with a fixed
  outcome word, `?drive=connected`, `refused`, `denied` (Google's `access_denied`), `failed` or `busy` (the callback
  limit), never the state, the code or Google's text. After `connected` the screen lists the folders at once; the
  others say what went wrong and that nothing was connected. The URL must be absolute http(s) with no credentials,
  query or fragment, and its origin one of the API's `allowed_origins`, else the callback answers JSON with a warning
  in the log. Empty, the callback answers with the JSON status or error, as it does for an API client.
- **No "create an Intake folder" option:** `drive.readonly` can't create a folder, and creating one would need a write
  scope (`drive.file` would do it, but the poller could then see only files the app created, so receipts a person drops
  in would be invisible). The screen says to create a folder in Drive and list again; the list answer carries
  `can_create_folder: false`.
Tests: `apps/api/tests/test_drive_folders.py` (scripted Google transport). Never run against Google.

## Amendment 2026-12-28 (proposed, for the maintainer to confirm before merge): the callback limit across API processes

Status: proposed. Built in wave 15 (follow-up 163) behind `INTAKE_DRIVE_CALLBACK_SHARED` (`DriveSettings.callback_shared`),
**off by default**, so the accepted decision stands until the maintainer confirms (`::test_by_default_the_callback_count_is_per_process_as_adr_0024_says`); it changes the accepted bullet "The callback
is rate-limited per client address ... in the API process, before any database work ... the TCP peer" above.

Context: the per-process count lets each API process allow `callback_limit` requests per client, so N processes allow
N times the limit, and the TCP peer behind a proxy is the proxy for every client.

Options: (a) keep the per-process count only (the accepted decision; simplest; no database work for an
unauthenticated request); (b) a shared count in Postgres under the tenant the state names, in the tenant-owned
`rate_limits` table (built); (c) a global, non-tenant counter table (an ADR 0017 global-table amendment, follow-up
202); (d) (b) but counted only after the state is looked up and found unused (no row for a forged state, but a
flood of forged states then costs a state lookup each, bounded only per process).

Built, as (b), and active only with the setting on:
- **Two layers.** The per-process count (`CallbackLimiter.check`) still runs first, before any database work. Then,
  once the state parses to a tenant and a binding cookie is present, `CallbackLimiter.check_shared`
  (`ratelimit.check_callback`) counts the request in `rate_limits` as `cb:drive:<digest>` under that tenant,
  **before** the state is looked up and before the binding cookie is compared. A callback with no binding cookie is
  refused before the shared count and costs no database work (`test_a_callback_without_a_binding_cookie_writes_no_counter`).
  A request with a well-formed but forged state and any cookie value costs one counter write.
- **The client key.** An IPv4 address as it is; an IPv6 address by its /64, which one host usually holds whole; an
  IPv4-mapped address as its IPv4 address (`ratelimit.client_key`).
- **The client identity.** uvicorn's client (`ratelimit.client_address`). Built and active since
  2026-12-30 (follow-up 543; stricter than before, not behind a setting; waiting for the maintainer's confirmation,
  and reverted if refused): `intake-api` passes uvicorn the proxies `INTAKE_FORWARDED_ALLOW_IPS`
  lists, none by default, so the client is the TCP peer and uvicorn rewrites it from `X-Forwarded-For` only for a
  listed peer; no process on the API's loopback can name another address. (Before, uvicorn's own default trusted
  127.0.0.1 and ::1.) Behind a proxy that isn't listed every client shares one count, and a listed proxy must be the
  only way in (follow-up 110).
- **Fails open.** A database error in the shared count lets the request through with a log line; the per-process
  count is then the only bound. A state naming a tenant that doesn't exist, or the public-samples tenant, is not
  counted in the table (no row to count it under) and is refused at the state lookup.
- **Row growth and privacy.** One row per client key per tenant that reached the callback with that tenant's
  state within the last window. Since migration 0031 (wave 16) the maintenance worker deletes a row once its window
  started over 3600 s + 600 s ago (`maintenance.prune_rate_limits`, hourly); before that, no role had DELETE on
  `rate_limits` and rows were never deleted. The digest is still an unkeyed SHA-256 prefix, so an IPv4 address can
  be recovered from a row by trying every address until the row is pruned (follow-up 540: a keyed digest before any
  non-loopback deployment). Migration 0030 widens the scope CHECK; its downgrade deletes the new rows
  (`test_the_0030_downgrade_drops_only_read_and_callback_counters`).
- **The Sheets callback** (ADR 0025) gets the same shared count, built behind its own setting
  `INTAKE_SHEETS_CALLBACK_SHARED` (`SheetsSettings.callback_shared`), also **off by default**: ADR 0025's amendment of
  2026-12-29 (proposed). Until the maintainer confirms it, the Sheets callback counts per API process only.

For the maintainer: confirm (b) as built, keep (a) and drop the shared count, or pick (c) or (d). Tests:
`apps/api/tests/test_read_and_callback_limits.py`. Threat model: `docs/security/threat-model.md` §3.13 residual and
§8 D.

## Proposed 2026-12-30 (waiting for the maintainer): an opt-in store-refusal streak (follow-up 159)

The review fixes of 2026-12-26 made one file the store or database refuses a skip (`store_refused`), at the cost that
a misconfigured store refuses every file one by one while the connection stays `active`. Built, off by default:
`INTAKE_DRIVE_MAX_STORE_REFUSALS_IN_A_ROW` (default 0, never). Set to n > 0, the n-th refusal in a row within one poll
fails the connection as `StoreRefused` (the dead letter, reported once); that file is not recorded, so a retry after
the fix imports it, and a stored file in between resets the count. Residual: the count is per poll, so a store that
refuses only the one or two files each poll reaches (a folder that receives a file now and then) never trips it,
and those files are still skipped one by one. For the maintainer: keep 0 (the decision as accepted), or accept the
option with a default. Tests: `apps/api/tests/test_drive.py::test_store_refusals_in_a_row_fail_the_connection`,
`::test_by_default_store_refusals_in_a_row_skip_each_file`, `::test_store_refusals_with_a_stored_file_between_them_skip_each`.
