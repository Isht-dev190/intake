# 0025 Google Sheets export: drive.file, an outbox row from the deliver stage, an exporter in the deliver service

Status: accepted (2026-12-27, by the maintainer). Previously: proposed (built in 6.5 on 2026-12-26; awaiting the maintainer's decision). No call to Google has been made:
every test uses a scripted transport.

## Context
- **S6.5 (docs/PROJECT.md, S6 row):** accepted receipts, reviewer-approved ones included, become rows in a Google
  Sheet (receipts only, D35).
- **CLAUDE.md §5 and §8:** third-party calls run through a durable queue with timeouts, backoff with jitter,
  idempotency keys and dead letters; OAuth tokens live only in the service that calls the integration (the API or the
  deliver worker); least-privilege scopes; documents and everything extracted from them are untrusted data.
- **Existing parts:** ADR 0018's deliver stage, whose job (enqueued in the commit that accepts a document, by
  validate or by a reviewer's approval) is the outbox entry, and whose `_event_body` builds the accepted receipt and
  its provenance; ADR 0024's OAuth client file, connect and callback flow, `GoogleClient` (code exchange, refresh)
  and its poller pattern (state, lease and dead letter on a row, `RetryPolicy` backoff); `webhook_secrets`, a table
  the API may only insert into.
- **What Google's docs say** (accessed 2026-12-26):
  - [Sheets API scopes](https://developers.google.com/workspace/sheets/api/scopes): `drive.file` is "See, edit,
    create, and delete only the specific Google Drive files you use with this app", recommended and non-sensitive;
    `spreadsheets` (all spreadsheets) is sensitive; `drive` and `drive.readonly` are restricted.
  - [spreadsheets.values.append](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets.values/append):
    `POST .../spreadsheets/{id}/values/{range}:append`; the range finds a table and values go after its last row;
    `insertDataOption=INSERT_ROWS`; it accepts `drive`, `drive.file` or `spreadsheets`.
  - [ValueInputOption](https://developers.google.com/workspace/sheets/api/reference/rest/v4/ValueInputOption): `RAW`:
    "The values the user has entered will not be parsed and will be stored as-is"; `USER_ENTERED` parses them as if
    typed (formulas included).
  - [Usage limits](https://developers.google.com/workspace/sheets/api/limits): 60 read and 60 write requests a minute
    per user per project (300 per project); over that a 429; exponential backoff with jitter; a 2 MB payload is
    recommended; a request running past 180 s times out.
  - [Drive properties](https://developers.google.com/workspace/drive/api/guides/properties) and
    [search](https://developers.google.com/workspace/drive/api/guides/search-files): `appProperties` are private to
    the app, 124 bytes per key plus value; a file is found by
    `appProperties has { key='...' and value='...' }`.
  - [OWASP CSV injection](https://community.owasp.org/attacks/CSV_Injection): cells starting with `=`, `+`, `-`, `@`,
    tab, CR or LF (and full-width forms) can run as formulas when exported; prefix an apostrophe.
- **Confidence / what I could not verify:** that `files.create` (Drive API) of a
  `application/vnd.google-apps.spreadsheet` with `appProperties` works under `drive.file` and that the Sheets API then
  serves that file under the same scope (both follow from "files you use with this app", not from a page that shows
  it); that `files.list` finds a file by its app property immediately after the create (search consistency is not
  documented on the pages read); that a token response leaves out scopes granted earlier when
  `include_granted_scopes` is not sent (if Google merges the Drive intake's `drive.readonly` in, the callback refuses
  the grant, see below: the maintainer's first real connect shows which); that a reconnect after the person removed
  the app's access still reaches the sheet the app made before; the field name `updates.updatedRange` (the append
  page's excerpt names `updates` only); Google's 50,000-character cell limit (from memory). Each has a fallback in
  the code: a missing sheet or lost access dead-letters with "set up a new sheet"; an unknown range is stored empty.

## Options
Scope:
- **S1 `drive.file` (least privilege, non-sensitive):** the app can open only files it made or a person opened with
  it. The export creates its own sheet; it cannot append to a sheet the person already has.
- **S2 `spreadsheets`:** append to any sheet the person names. Sensitive (verification for a public launch) and it can
  read and change every spreadsheet in the account.
- **S3 reuse the Drive intake token:** `drive.readonly` can't write; asking for `drive` instead is restricted and
  broader still.

Where the export runs, and so who holds the token:
- **E1 nothing to build (simplest):** a person points a webhook at n8n (`examples/n8n`) and n8n appends to a sheet.
  No new code or token in Intake, but it needs an n8n with its own Google credential, and Intake keeps no export log.
- **E2 inside the deliver stage's run:** append in the same job that sends webhooks, retried by the queue (ADR 0015).
  One retry layer, but a Sheets outage, a 429 or a reconnect (weekly in Testing) fails every document at deliver, and
  a person would retry each one by hand after reconnecting.
- **E3 an outbox row written by the deliver stage, sent by an exporter in the deliver service:** the deliver job
  writes `sheet_exports` (no Google call) and an `intake-worker sheets` loop, as the `deliver` role, sends it. The
  document's own state never waits on Google, and a reconnect resumes the waiting rows.
- **E4 E3 with a Procrastinate job per row in a `sheets` queue:** the uniform queue path; `queue.enqueue` takes
  stage jobs only (`intake_enqueue_stage`), so it needs a queue change and a new definer function, and per-row jobs
  don't batch appends under the 60-a-minute limit.
- **E5 the API's process, as Drive's poller is:** the API would hold the Sheets token too, beside Drive's; the API is
  the inbound side, and deliver already exists to talk to receivers.

A re-delivery never duplicating a row:
- **I1 trust the outbox:** at least once; a timeout after Google applied the append writes the row twice.
- **I2 a row key in column A, looked for before a retried row is appended again.**
- **I3 write each export to a fixed row number (values.update):** idempotent by position, but breaks as soon as a
  person sorts or inserts rows.

Formula injection:
- **F1 RAW only:** Sheets never parses the value, but a CSV or Excel export of the sheet does.
- **F2 RAW plus a leading apostrophe on formula-looking values.**
- **F3 USER_ENTERED plus the apostrophe:** Sheets hides the apostrophe, but every other value is parsed too (dates,
  numbers, locales), which changes printed values.

## Decision
S1, E3, I2, F2.

- **Connect:** `POST` (optionally with `{"title"}`) or `GET /integrations/google-sheets/connect` and
  `GET .../callback`, the ADR 0024 flow (state hash, PKCE S256, binding cookie, one use, 10 minutes) with its own
  table `sheets_oauth_states`, so a state can't be spent on the Drive callback. Scope `drive.file` alone and no
  `include_granted_scopes`. A grant without `drive.file`, or with any scope beyond it and the sign-in identity scopes,
  stores nothing. The redirect URI `http://127.0.0.1:8000/integrations/google-sheets/callback` must be registered on
  the same OAuth client (runbook).
- **Tokens (CLAUDE.md §8):** the deliver service calls Sheets, so it holds the token. `sheets_tokens` (migration 0021):
  the API may only INSERT (it receives the token in the callback and can never read one back, as `webhook_secrets`);
  `deliver` reads, rotates and deletes. A reconnect inserts a new row and the exporter deletes the older ones. The
  OAuth client file is in the API's folder (code exchange) and the deliver service's (refresh).
- **Outbox:** `DeliverStageWithSheets` (the deliver stage plus one write) inserts the `sheet_exports` row of the
  accepted generation when the tenant has a target, before the webhooks are sent, with the cells built from
  `_event_body` (the receipt as validated or as the reviewer corrected it). Unique per (target, document, generation):
  a second deliver run writes nothing. Documents accepted before the target existed are not exported; a reprocess is
  a new generation, so a new row.
- **Exporter (E3):** `intake-worker sheets`, role `deliver`, every `tick_s` (30 s): `intake_sheets_due` (IDs only,
  callable by `deliver` alone) lists targets that are `creating`, or `active` with a pending row; each is claimed
  with a lease (10 min). It refreshes the access token, creates the sheet if needed (Drive `files.list` by the
  target's private `create_key` app property first, then `files.create`; a timed-out create is found, never repeated),
  names the first tab `Receipts`, freezes row 1 and writes the header, then appends pending rows in batches of 50 with
  `valueInputOption=RAW`.
- **Idempotency (I2):** the first cell is `intake:<document hex>:<generation>`. A row's attempt is counted, under the
  lease, before it is sent; a row with an earlier attempt is looked for in column A before it is appended again.
- **Failures:** per-call timeout 20 s, run deadline lease minus 60 s, at most 20 Google calls per run. A 429, 5xx,
  401, a rate-limit 403, a timeout or a network error backs off with full jitter (`RetryPolicy`, 30 s base, 1 h cap);
  after 8 in a row, or at once for a 404, another 403 or a 400, the target is `failed` (the dead letter) and the
  batch in flight is `dead`. `POST .../retry` re-arms the target and its dead rows. `invalid_grant` sets
  `reconnect_needed` and uses no attempt; a new consent re-arms the same target and sheet. `POST .../sheet` sets up a
  new sheet (rows not yet exported go there). `DELETE` removes the target, its tokens and its log.
- **Cells (F2, rule `sheet-cell-guard-v1`):** a value whose first character after spaces is `=`, `+`, `-`, `@`, tab,
  CR, LF or a full-width `＝＋－＠` gets a leading apostrophe, except a plain signed number (`-5,000`, a printed
  discount), which can't be a formula; cells are bounded to 50,000 characters. The row carries the receipt and its
  provenance, never the filename, the bytes or the parsed text. Follow-up 89's bounds on receipt values apply before.
- **Rate per tenant:** at most 20 calls per run and a run every 30 s, about 40 a minute, under the 60-a-minute per
  user quota. First values, not measured.

## Consequences
- Accepted receipts reach the sheet even when webhooks fail, and a Sheets outage, a 429 or a weekly reconnect never
  marks a document failed: rows wait in the outbox.
- The token can touch only the sheet the app made. A person can't pick an existing sheet (S2 would allow it).
- A third retry mechanism (after the queue's and Drive's poller): the same shape as ADR 0024's, on the target row,
  with no `procrastinate_jobs` row to inspect. Departs from CLAUDE.md §5's "through the durable queue" as ADR 0024
  does, and the callback's code exchange is a Google call inside a request.
- The client secret is in two credentials folders (API and deliver).
- At-least-once delivery holds; no duplicate row as long as Google's key column read sees a write that Google
  acknowledged or applied, and nothing else edits column A. A person who deletes a row and then triggers a retry of
  that row gets it again; one who renames the tab stops the export (`SheetsRequestRefused`, dead letter).
- The key check reads the whole key column on a retry: one read per retried batch, growing with the sheet.
  Update (proposed, waiting for the maintainer; follow-up 169): the whole column is still read first. Only when
  that answer is over its 8 MiB cap (`GoogleResponseTooLarge`, which used to fail every retry until the target
  dead-lettered) is the column read again from `KEY_SCAN_MARGIN_ROWS` (1,000, a first value) above the end of the
  last append recorded before the retried rows existed; with no such append the error stands. On that fallback
  only, a person who deleted, cleared or sorted more rows than the margin above that append can get a second row.
- Disconnect deletes the export log with the target, and does not revoke the grant at Google (as ADR 0024's first
  build; the runbook says where to remove it).
- `intake_sheets_due` lets `deliver` learn which tenants have a due target (IDs only), the class of cross-tenant read
  `intake_drive_due` already makes.
- Migration 0021 fixes S1 (scope in code), the token placement and E3 in the schema; changing them after it reaches
  `main` means new migrations.

## Revisit when
- People need to append to a sheet they already have: S2, or a Picker flow that opens the sheet with the app
  (`drive.file` then covers it).
- The queue grows a non-stage job kind: E4.
- A sheet grows past tens of thousands of rows: keep the keys seen in the database instead of reading column A.
- Drive intake's revoke queue (follow-up 148) is shared: revoke the Sheets grant on disconnect too.

## Review fixes of 2026-12-26 (within the decision, for the maintainer to confirm)
- **Migration number:** the Sheets migration is now 0021; 0020 is Drive's revoke (ADR 0024), split out of the
  pushed 0019.
- **One OAuth client for Drive and Sheets has a cost:** Google's revoke may end the client's whole grant for the
  account, so a Drive disconnect could end this export's grant. Drive's poller therefore skips its revoke while the
  tenant has a Sheets target (ADR 0024's review section, `skipped_shared`), and the Drive screen says so. A separate
  OAuth client for Sheets would remove the coupling (follow-up 172). When this export gets its own revoke on
  disconnect (follow-up 168), it needs the mirror rule while Drive is connected.
- **A run in flight keeps its lease.** Retry and new sheet used to clear `run_lease` and make the target due at
  once, so a second exporter could claim it, read column A before the first one's append landed, and append the
  same rows again. They are now a 409 while a run holds an unexpired lease; a reconnect saves the new token but
  leaves the running lease and `next_run_at` alone. Test:
  `test_retry_or_reconnect_during_a_run_never_lets_a_second_exporter_duplicate_rows`.
- **An unexpected exception in a run** (a bug, or a body of a shape no check expects, such as `"sheets": 5`) is now
  the target's dead letter (`UnexpectedError`), not the end of the exporter process.
- **The callback is rate-limited per client address** as Drive's is (`callback_limit` 20 per `callback_window_s`
  60 s, first values, not measured; follow-up 167), and its refusals have their own negative tests, including a
  Drive state presented to it (`test_the_sheets_callback_refuses_what_the_drive_callback_refuses`).
- **Compose:** `sheets-exporter` behind the profile `sheets`, mounting only the deliver credentials folder
  (follow-up 170). The maintenance queue-age check `maintenance.queue_age` reads the age of the oldest pending
  `sheet_exports` row through `intake_sheets_pending_age` (migration 0025: a count and an age only, callable by
  `maintenance` alone) and warns past 15 minutes (a first value); until the maintenance schedule calls it in place of
  `containment.alert_queue_age`, nothing runs it (follow-ups 173, 257).

## Amendment 2026-12-29 (proposed, for the maintainer to confirm before merge): the Sheets callback limit across API processes

Status: proposed. The Sheets half of follow-up 163; it follows ADR 0024's amendment of 2026-12-28 (proposed), whose
context, options (a)-(d) and caveats apply here unchanged. Built behind `INTAKE_SHEETS_CALLBACK_SHARED`
(`SheetsSettings.callback_shared`), **off by default**, so the review-fix bullet above ("rate-limited per client
address as Drive's is", per API process, before any database work) stands until the maintainer confirms
(`apps/api/tests/test_sheets_callback_limits.py::test_by_default_the_sheets_callback_count_is_per_process_as_adr_0025_says`).

Built, as ADR 0024's option (b), and active only with the setting on:
- The same `drive.CallbackLimiter` with the integration name `sheets`: the per-process count first, before any
  database work; then, once the state parses to a tenant and a binding cookie is present, one `cb:sheets:<digest>`
  row in `rate_limits` under that tenant (migration 0030's CHECK admits it), written before the state is looked up
  (`::test_the_sheets_callback_count_is_shared_by_api_processes`). A callback with no binding cookie writes no row
  (`::test_a_sheets_callback_without_a_binding_cookie_writes_no_counter`).
- Drive and Sheets callbacks are counted apart (`cb:drive:...` and `cb:sheets:...`), so one integration's callbacks
  don't spend the other's count (`::test_sheets_and_drive_callbacks_are_counted_apart`).
- The client is `ratelimit.client_address` (the address uvicorn trusts; it was `request.client.host` directly, the
  same value), grouped by IPv6 /64 only with the setting on
  (`::test_the_sheets_client_is_the_address_the_proxy_config_trusts`). Fail-open, row growth, the unkeyed digest and
  the trusted-proxy caveats are ADR 0024's amendment's (follow-ups 110, 540; the proposed
  `INTAKE_FORWARDED_ALLOW_IPS` default of 2026-12-30, follow-up 543).

For the maintainer: decide together with ADR 0024's amendment; the two settings are separate, so either can be
turned on alone. Threat model: `docs/security/threat-model.md` §8 D and §9 S.

## Amendment 2026-12-30 (proposed, waiting for the maintainer): disconnect queues a revoke at Google

Status: proposed (follow-up 168). The decision above says disconnect "does not revoke the grant at Google"; this
builds the revoke the "Revisit when" line asks for, behind `INTAKE_SHEETS_REVOKE_ON_DISCONNECT`
(`SheetsSettings.revoke_on_disconnect`), **off by default**, so the accepted behaviour stands until the maintainer
confirms (`apps/api/tests/test_sheets_revoke.py::test_off_by_default_a_disconnect_queues_no_revoke`).

Options: (a) keep no revoke (the runbook says where to remove the access); (b) call Google's revoke endpoint inside
the disconnect request (a Google call from a request, and the API would need to read the token, which only
`deliver` may); (c) a queued revoke run by the exporter, as Drive's (ADR 0024, follow-up 148). Built: (c).
- Migration 0033: `sheets_revokes` (tenant-owned, RLS forced) holds the newest refresh token of the disconnected
  target while the revoke is `pending` (a CHECK); it ends `revoked`, `failed`, `superseded` or `skipped_shared`
  and its token is cleared. `intake_sheets_queue_revoke()` (`api` only) moves the token and deletes the target in
  the request's transaction, so the API never reads it; `api` reads the revoke's status columns only and writes
  nothing. `deliver` reads every column but the token: `intake_sheets_claim_revoke(id, lease_s)` leases one due
  revoke of the caller's tenant and is the only way to its token (review M2).
- The exporter (`intake-worker sheets`) runs due revokes after its targets (`intake_sheets_revokes_due`,
  `deliver` only, IDs only) with Drive's rules: transient failures back off with full jitter; a refusal, or
  `max_failures` in a row, ends it `failed` with one dead-letter report, and the status tells the person to remove
  the access by hand. Google's `invalid_token` counts as revoked.
- The mirror of Drive's rule (the "one OAuth client" cost above): while the tenant has a live Drive connection
  (`intake_drive_shares_grant()`, `deliver` only, a boolean; it raises with no tenant set), the revoke is
  `skipped_shared` with no Google call. Connecting Sheets again before the revoke ran supersedes it
  (`intake_sheets_supersede_revokes()`, `api` only); while an exporter holds a live lease on it, the revoke may be
  at Google, so the reconnect is a 409 that keeps nothing of the new grant ("connect again shortly").
- Migration 0033's downgrade is refused while a revoke is pending: it would drop a token whose grant was never
  revoked.
- Tests: `apps/api/tests/test_sheets_revoke.py` (transient, refused, already invalid, shared with Drive,
  superseded, a reconnect during a leased revoke, the claim, token never readable by `api` or directly by
  `deliver`, the definers' refusals, the exporter loop);
  `test_migrations.py::test_the_0033_downgrade_is_refused_while_a_sheets_revoke_is_pending`.

Consequences:
- The setting governs only what a disconnect queues. The exporter's revoke pass runs whatever the setting, so revokes
  queued while it was on are still sent after it is turned off; to stop them, leave the exporter down or end the
  rows by hand. With it off and nothing queued the pass sends nothing.
- A disconnected grant's newest refresh token now stays in the database (in `sheets_revokes`) until the revoke ends,
  instead of being deleted at once: one more place a token is kept at rest (threat model §9).
- Revoking ends the whole grant at Google; with a Drive connection on the same OAuth client and account it would end
  that too, hence `skipped_shared` and the manual removal it leaves.
- A reconnect can briefly be refused (at most one lease, `INTAKE_SHEETS_LEASE_S`) while a revoke is being sent.

Revisit when: the maintainer decides the amendment (on, or dropped with the table); Sheets and Drive move to separate
OAuth clients (then `skipped_shared` is no longer needed); or a first real connect and disconnect against Google
(follow-up 166) shows the revoke endpoint behaving other than the scripted transport does.

For the maintainer: turning it on changes what disconnect does at Google; leave it off to keep ADR 0025 as
accepted. Threat model §9 is unchanged by the default.

## Note 2026-12-31: the grant is shared with the Drive output
A cross-reference, not a change to this decision: the Drive output connector (ADR 0026, migration 0036) writes its
JSON files with this connection's `drive.file` grant and refresh token, in the same exporter process. It asks for no
new scope. Disconnecting Sheets removes the Drive output too (cascade), and a reconnect wakes a Drive output waiting
for it.
