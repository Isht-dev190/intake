# 0024 Google Drive intake: drive.readonly, tokens in their own table, a polled folder scan run by the API's poller

Status: proposed (built in 6.2 on 2026-12-26; awaiting the maintainer's decision). No call to Google has been made:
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
