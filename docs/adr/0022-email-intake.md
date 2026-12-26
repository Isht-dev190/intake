# 0022 Email intake: .eml over the API, keyed by Message-ID and attachment hash

Status: proposed (built in 6.3 on 2026-12-25; awaiting the maintainer's decision).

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
