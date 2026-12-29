# 0022 Email intake: .eml over the API, keyed by Message-ID and attachment hash

Status: accepted (2026-12-27, by the maintainer, with the IMAP amendment below; condition: connecting Drive and dropping files must stay seamless for the user, with everything else handled in the backend). Previously: proposed (built in 6.3 on 2026-12-25; awaiting the maintainer's decision).

## Context
- **D22:** `.eml` first, then IMAP on a test mailbox. No test mailbox exists yet, so IMAP is not built. D22's wording
  is "a drop folder"; this ADR builds the primitive a drop folder or an IMAP poller would call.
- **Untrusted input** (CLAUDE.md §8): the whole message is data. The stdlib parser (`email`, `policy.default`) has had
  quadratic-time and header bugs on hostile input, so it must only ever see bounded input.
- **Uploads already solve storage and retries:** `documents.store_document` (shared with `POST /documents`) sniffs
  the type from the bytes, stores under `{tenant}/{sha256}` (ADR 0013), creates the document and its parse job in one
  transaction, and replays a stored `idempotency_key` race-safely (migration 0010).
- **PII:** From, To, Subject and the body name people. Receipts' fields come from the attachments.

## Options
1. **Do nothing (simplest):** people save the attachments and upload them. No new surface, but no email channel and
   no dedupe across resends.
2. **`POST /documents` also accepting `message/rfc822`.** One endpoint, but its response is one document; an email
   gives several and a list of skipped parts, and its limits differ.
3. **`POST /emails` taking the raw message, attachments keyed in `documents.idempotency_key`** as
   `email:m-<sha256(Message-ID)>:<sha256(attachment)>` (`email:r-<sha256(message)>:...` without a usable Message-ID).
   No migration and no new table; provenance is `source = 'email'` plus the key.
4. As 3, with a new `email_messages` / `email_attachments` table holding the Message-ID, part index, sender and
   subject. Richer provenance and a place for IMAP state, but a tenant table (RLS, grants, the public-samples policy)
   storing PII nothing reads yet.
5. Store the whole `.eml` in the object store as well. Full provenance and re-parse later; keeps the body and every
   address, which is exactly the PII to avoid.

## Decision
Option 3.
- **Shape:** `POST /emails`, body `message/rfc822`, the caller's tenant from its API key (ADR 0019). 201 when any
  document was created, 200 when every attachment was already a document; each entry says `created`, and skipped
  parts are listed with a reason (`encrypted`, `signature`, `inline_body_image`, `too_large`, `empty`,
  `unsupported_type`). 422 when nothing is usable, with the skipped list.
- **What is an attachment:** a leaf part with `Content-Disposition: attachment`, a filename, or a non-text type.
  Text parts without either are the body: never stored, logged, rendered or sent to a model. Parts inside
  `multipart/related` without an attachment disposition are the HTML body's images (logos) and are skipped, so a logo
  doesn't cost a parse and a model call. Attachments of attached messages (`message/rfc822`) count.
- **Type:** from the decoded bytes (`uploads.sniff_content_type`), never the declared type or name.
- **Kept:** the attachment bytes, cleaned filename, sniffed type and the key. Not kept: From, To, Subject, Date, body.
- **Key:** Message-ID plus the attachment's hash, so a resend or re-delivery (other trace headers, same Message-ID)
  creates nothing new, and a reused or spoofed Message-ID can't hide a different attachment. Keys are per tenant.
  Client upload keys may not start with `email:`.
- **Limits** (first values, not measured): `INTAKE_EMAIL_MAX_BYTES` (30 MiB) checked against `Content-Length` and
  while reading; before parsing, a 64 KiB top-level header block and counts of boundary lines and container
  Content-Type lines; after parsing, before decoding, 64 MIME parts, 8 levels of nesting, 10 attachments and 64 KiB
  per part's headers (any of these refuses the message, 422); each attachment's encoded size against
  `upload_max_bytes` before it is decoded (skipped). Parsing runs in a worker thread.
- **Each attachment is its own transaction.** A failure part way through (503) leaves the earlier documents; a retry
  of the same message replays them and creates the rest.

## Consequences
- No migration (the reserved 0012 placeholder was removed). The key column's CHECK (1-255
  printable ASCII) fits the 137-character derived key.
- An operator traces a document to its message by hashing the Message-ID they hold; the system can't list "the emails
  we received" or show a sender. That is the point, and also a limit for a future review UI.
- A photo that a mail client sends as an inline image of an HTML body is reported as skipped, not processed.
- Two identical attachments in one message are one document.
- The `email:` key prefix is reserved: a client that already sent such upload keys would now get 422 (none exist).

## Revisit when
IMAP lands (it needs a mailbox cursor, likely option 4's table without the PII columns); the review UI needs message
context; tenants report skipped inline photos; idempotency keys get an expiry (follow-up 90); or a drop-folder client
is built (D22).

## Amendment 2026-12-27: IMAP polling (accepted 2026-12-27 by the maintainer)

**Context.** The revisit trigger above: IMAP is built (S6.3, `intake_api.imap`, migration 0023,
`docs/runbooks/imap.md`), tested with a scripted session and a scripted server on 127.0.0.1 only; it has never
reached a real mail server (follow-up 193). Mail is untrusted data, and so is everything a server answers.

**Options.**
1. **No poller (simplest):** a person exports `.eml` files and runs `scripts/email_drop.py`. Nothing new to run, but
   no unattended channel.
2. **A poller posting to `POST /emails` with an API key.** Reuses the route whole, but needs a key in the poller,
   an HTTP hop per message, and a per-mailbox cursor that the API can't see.
3. **A poller in the API service calling `plan_message` and `store_attachments` directly** (the functions the route
   uses, extracted for it), with the cursor and the per-message decisions in two tenant tables.
4. As 3, with mailbox credentials in the database, encrypted like no other secret here (no key-management exists).
5. IMAP IDLE (push) instead of polling. Lower latency, but a held connection per mailbox and a reconnect loop; a
   receipt arriving minutes later costs nothing.

**Decision: option 3.**
- **Process and credentials:** `intake-worker imap` (Compose profile `imap`), the API service's second process as
  the Drive poller is (role `api`, the API's object-store keys; in Compose only those three files of the API's
  folder are mounted, one bind each, not the OAuth client file: follow-up 210). The server, account and password live in its own
  folder (`INTAKE_IMAP_CONFIG_DIR`: `mailboxes.json` and one password file per mailbox), mounted into that container
  only: neither the database nor the API process holds them. One mailbox per tenant.
- **Transport:** IMAPS only (implicit TLS; certificate and host name verified, TLS 1.2 or later; imaplib's own default
  context verifies neither, so it is never used). No STARTTLS. Plain IMAP only as a test mode refused for anything but
  a loopback IP literal. `LOGIN` only (no OAuth2). Every command has a byte budget for its whole answer (a literal
  announced over it is refused before a byte is read), lines are capped, and a watchdog shuts the socket at the pass
  deadline (a server dripping bytes can't hold a pass open).
- **Cursor:** UIDVALIDITY and the last UID decided on, plus a hash of (host, port, account, folder). A change of either
  resets the cursor to 0; a message already decided on is recognised by its message key (as in the documents' keys:
  `m-<sha256 of the Message-ID>`, or `r-<sha256 of the message>` without one), its RFC822.SIZE and a SHA-256 of its
  Date and From headers (`header_hash`, migration 0025, follow-up 212; the headers are not stored), from a header-only
  fetch, and skipped unfetched. Size and hash are part of the match, so a reused Message-ID hides a different message
  only if it also has exactly the same size, Date and From (it is then skipped unread, as a copy); a row recorded
  before migration 0025 has no hash and matches on key and size. The hash is a column of its own: the message key, and
  with it the documents' idempotency keys, are unchanged. A new source starts at the folder's
  UIDNEXT (`start: new`, the default), so mail already in the folder is never read; `start: all` reads it.
- **Per message:** RFC822.SIZE checked against `max_message_bytes` (default the email cap) before the body is fetched
  (`BODY.PEEK`, so fetching marks nothing read); then `plan_message`, the same write charge (all or nothing, against
  the mailbox's own counter `imap:<name>` and then the tenant's: migration 0025, follow-up 200), `store_attachments`
  with the same keys, so a message that arrives
  by both `POST /emails` and IMAP is one document. The flag or move comes first, then the decision and the cursor
  move in one transaction, fenced by the pass's lease (follow-up 196, 2026-12-27; it was the other way round): a pass
  cut off between the two leaves the message ahead of the cursor, so the next pass reads it again, replays its
  attachments by their keys, and flags and records it. Refused messages are recorded once with a reason and left
  unread. At most `max_messages_per_pass` per pass; UIDs are searched in bounded windows.
- **Senders:** unlike `POST /emails` (which needs a key), a mailbox takes mail from anyone who knows its address. An
  optional `allowed_sender_domains` per mailbox takes a message only if its `From` and `Return-Path` each name one
  address in a listed domain; others are refused (`sender_not_allowed`) before any write is charged. Neither header is
  authenticated by the poller, so a forged listed domain passes (follow-up 209). Threat model: section 3.14.
- **Failures:** as the Drive poller: backoff with full jitter, a dead letter after `max_failures` in a row or at once
  for what can't succeed (a refused login is never retried, so a wrong password can't lock the account), reported to
  Sentry once, re-armed by `python -m intake_api.imap retry`. One mailbox's failure never stops another's pass.

**Consequences.**
- Migration 0023 adds `imap_mailboxes` and `imap_messages`, holding no address, subject or body: hashes, sizes, UIDs,
  counts and outcomes. `imap_messages` grows by a row per message and is never pruned (follow-up 199).
- An IMAP mailbox has a write limit of its own (`INTAKE_IMAP_RATE_LIMIT_WRITES`, 60 per window, a first value),
  taken before the tenant's, as an API key's is, so one busy mailbox can't use the tenant's whole budget (migration
  0025, follow-up 200).
- A pass cut off after the flag and before the record leaves the message to the next pass, which records it as
  `replayed` (its documents exist), so `messages_taken` and `documents_created` can undercount; a message moved before
  the cut is out of the folder and is never recorded. A flag or move the server refuses (a NO) is counted and logged,
  and the message is recorded unflagged.
- Status: `python -m intake_api.imap status` and `GET /integrations/imap` (counts and states, no server or account;
  an active mailbox due for over 15 minutes is marked `overdue`); no screen yet (follow-up 197). The maintenance
  queue-age check `maintenance.queue_age` reads the oldest due mailbox's age through `intake_imap_due_age` (migration
  0025: a count and an age, nothing else) and warns past 15 minutes; the maintenance worker's `queue_age` task runs it
  every minute (`worker.register_maintenance`).
- Every number (budgets, the per-pass bound, the search window, the intervals) is a first value, not measured.

**Revisit when** the first real run (follow-up 193) shows a server answering differently; a tenant needs OAuth2
(Gmail, Microsoft 365 without app passwords); more than one mailbox per tenant is wanted; or latency matters (IDLE).

## Proposed 2026-12-30 (waiting for the maintainer): the receiving provider's DMARC verdict (follow-up 209)

The sender allow-list matches `From` and `Return-Path` as written, so a forged From of a listed domain passes. Built,
opt-in per mailbox: `trusted_authserv_id` (only with `allowed_sender_domains`). With it, a message is also taken only
if the topmost `Authentication-Results` header names that authserv-id and says `dmarc=pass` with `header.from` equal
to the From domain (`intake_api.authresults`, an RFC 8601 subset). The header is read raw, never RFC 2047-decoded,
and a value holding an encoded word, an unclosed comment or quote, or two DMARC results is no verdict. Limits: it
trusts the provider to add that header to every message and to drop copies claiming its id (RFC 8601 §5); a
provider that adds none leaves the sender's own on top. Microsoft 365 writes no authserv-id, so there it never
passes (fails closed). Unchecked against a real provider (follow-up 193). For the maintainer: accept it as an
option, and decide whether the allow-list (and this check) becomes required.
