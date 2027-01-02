# IMAP mailbox intake: point the poller at a test mailbox (S6.3, ADR 0022 amendment)

The poller (`intake-worker imap`, `intake_api.imap`) reads one mailbox per tenant over IMAPS and turns each receipt
attachment into a document, as `POST /emails` does. It has never been run against a real mail server (follow-up
193): use a **test mailbox** that holds only synthetic or public receipts, never a personal or work inbox. Nothing here
costs money. Never paste the mailbox password into a chat, an issue, a commit or a log.

## 1. A test mailbox

Any provider that offers IMAPS (implicit TLS, usually port 993) and a password login (`LOGIN`). The poller has no
OAuth2 (`XOAUTH2`): Gmail and Microsoft 365 accept a password login only as an app password, where the account allows
one. A local test server (Dovecot, GreenMail) with its own CA also works (section 2, `ca_file`). Create a dedicated
folder for the poller to read (for example `Receipts`) and, if you want processed mail moved, a second one (for
example `Receipts/Done`).

## 2. The config folder (by hand, once)

The poller reads its own folder, `infra/local/credentials/imap/` (gitignored; mounted read-only into the
`imap-poller` container only; the API itself never sees it). In Compose it also mounts three files of the API's
folder, one bind each: the database password and the object-store keys (`devsetup.IMAP_POLLER_FILES`, written by
`uv run intake-dev credentials`), never the Google OAuth client file. Create it with two files:

`infra/local/credentials/imap/mailboxes.json`:

```json
{
  "mailboxes": [
    {
      "name": "test-receipts",
      "tenant_id": "<the tenant's UUID>",
      "host": "imap.example.org",
      "port": 993,
      "username": "<the test account>",
      "password_file": "test-receipts.password",
      "folder": "Receipts",
      "after": "flag",
      "start": "new",
      "allowed_sender_domains": ["example.org"]
    }
  ]
}
```

`infra/local/credentials/imap/test-receipts.password`: the password on one line, nothing else (a trailing newline is
fine). Printable ASCII only; LOGIN can't carry anything else.

Fields: `name` is a slug (`a-z`, `0-9`, `-`) and the mailbox's key in the database; changing `host`, `port`,
`username` or `folder` under the same name resets its cursor (section 5). One mailbox per tenant. `after` is `flag`
(default: set `\Seen`), `move` (needs `move_to`; MOVE if the server has it, else COPY and `\Deleted`, never expunged)
or `none` (the folder is opened read-only). `ca_file` names a CA bundle in the same folder for a test server's own
certificate; the host name is still checked. `tls` stays `implicit`: `plain_loopback_test` is refused for anything
but a loopback IP address and exists for the automated tests only.

`start` says where a new mailbox begins: `new` (default) at the folder's next UID, so mail already in the folder is
never read; `all` from the first message, which takes the folder's whole backlog, 25 messages a pass
(`INTAKE_IMAP_MAX_MESSAGES_PER_PASS`) with no wait between passes, each charged to the mailbox's own write limit
(`INTAKE_IMAP_RATE_LIMIT_WRITES`, 60 writes per `INTAKE_RATE_LIMIT_WINDOW_S`, a first value; 0 turns it off, and any other value below 10, the most writes one message charges, is refused at startup) and then
the tenant's. Over either, the pass stops with nothing created (`rate_limited`) and goes on after the window. Use `all`
only on a folder you know is small. The same applies when `host`, `port`, `username` or `folder` changes under the
same name; a folder the server renumbers (a new UIDVALIDITY) is read again from the first message, skipping the ones
already decided on.

`allowed_sender_domains` (optional, recommended): a list of lowercase domain names (`xn--` form for IDNs). With it, a
message is taken only if its `From` header and its `Return-Path` (the envelope sender the receiving server records)
each name exactly one address in a listed domain (exact match: `mail.example.org` is not `example.org`). Others are
refused as `sender_not_allowed` before any write is charged and left unread. Without it, anyone who knows the address
can create documents in the tenant. Neither header is authenticated by the poller (no SPF, DKIM or DMARC check), so a
sender forging a listed domain still gets through, unless `trusted_authserv_id` is set too.

`trusted_authserv_id` (optional, with `allowed_sender_domains` only; follow-up 209): the receiving provider's
authserv-id, the first word of the `Authentication-Results:` header it adds (look at a received message's raw source).
With it, a message is also taken only if the topmost `Authentication-Results` header names that id and says
`dmarc=pass` with `header.from=` the From domain; a forged From then fails. Only the topmost header is read: one lower
down may be the sender's own, claiming the provider's id. Set it only for a provider that adds that header to every
message it receives (RFC 8601 §5). The header is read raw, never RFC 2047-decoded: a value with an encoded word
(`=?`) in it is no verdict. Microsoft 365 writes its header with no authserv-id (`Authentication-Results:
spf=pass ...`), so with M365 this check never passes and every message is refused as `sender_not_allowed` (it fails
closed): leave `trusted_authserv_id` unset there. Not yet checked against a real provider (follow-up 193): with section 5's test
mailbox, record whether a listed sender's receipt is taken and the header's first word. The tenant must exist (an API key's tenant:
`uv run intake-keys`), and can't be `public-samples`.

Check it without connecting (from `apps/api`):

```
INTAKE_IMAP_CONFIG_DIR=../../infra/local/credentials/imap uv run python -m intake_api.imap check
```

It prints each mailbox's name, tenant, host, folder and whether its password file is usable; never the username or
the password. In a repo checkout the folder defaults to `infra/local/credentials/imap`; an installed copy has no
default, so without `INTAKE_IMAP_CONFIG_DIR` the check and the poller exit 2.

## 3. Run it

```
docker compose --profile imap up -d imap-poller
docker compose logs -f imap-poller
```

Or one pass from a shell (`uv run intake-worker imap --once`, with `INTAKE_IMAP_CONFIG_DIR` set as above). Send a test
email with a receipt attachment (PDF, PNG, JPEG, TIFF or WebP) to the mailbox; within `INTAKE_IMAP_POLL_INTERVAL_S`
(300 s) a log line reads `imap poll (test-receipts): ok, 1 taken, ...` and the document is in `/documents` with source
`email`. The message is flagged read (or moved), and only then recorded: if the pass is cut off in between (the
connection drops, the poller stops), the next pass reads the message again, its attachments replay (no second
document) and it is recorded as `replayed`.

A message with nothing usable (no attachment, none of an accepted type, unparseable, over a structural limit, larger
than `INTAKE_IMAP_MAX_MESSAGE_BYTES`, default the email cap of 30 MiB) is recorded as refused with a reason and left
unread in the mailbox, for a person to see. It is never retried.

## 4. Status, dead letters, retry

```
uv run python -m intake_api.imap status            # cursor, counts, last error per mailbox
uv run python -m intake_api.imap retry test-receipts
```

The API serves the same counts and states, without the cursor, server or account, to the tenant's callers:
`GET /integrations/imap` (each mailbox's status, counts, last error, and an `action`), shown read-only on the web
app's **Mail** screen (`/integrations/imap`, header link or Ctrl+K "Go to mail intake"; follow-up 197): no controls,
since adding a mailbox and `retry` stay with this CLI, whose command the screen quotes. An active mailbox due for over
15 minutes is `overdue: true` ("is the IMAP poller running?"): a running poller claims a due mailbox within a tick.
The maintenance worker's queue-age check (`maintenance.queue_age`, every minute) logs a
warning "queue age alert: oldest due IMAP mailbox has waited ..." for the same case, with a count and an age only.

A mailbox goes `failed` (the dead letter, reported to Sentry once) at once when the login is refused (a wrong password
is never retried, so the account isn't locked), the certificate is refused, the folder doesn't exist, the password
file is unusable or the store refuses a file; and after `INTAKE_IMAP_MAX_FAILURES` (8) transient failures in a row
(network, timeouts, a TLS handshake failure, a server abort, the store or database down), with backoff between them.
Fix the cause, then `retry`: the cursor is kept, so a message already recorded is not read again. A message is
flagged or moved before it is recorded (follow-up 196), so a pass cut between the two leaves it unrecorded with the
cursor before it: with `flag` the next pass reads it again and records it as `replayed` (its documents come back by
their idempotency keys, none twice); with `move` it has left the folder, so it is never recorded and the counts miss
it, though its documents exist once.

## 5. What to record after the first real run (follow-up 193)

Whether the login, SELECT, the header-only FETCH and the body FETCH worked against the real server; the UIDVALIDITY
and UIDNEXT it reported (as numbers, not the account); whether `flag` or `move` worked; what a refused message looked
like in the status. A server that renumbers its folder (a new UIDVALIDITY) makes the poller start from UID 1 again:
messages it already decided on are recognised by their Message-ID, size and a hash of their Date and From headers,
and skipped without being fetched (`cursor_resets` counts these). Put the outcome in ADR 0022's amendment section and
close or narrow follow-up 193.

## 6. Stop or remove

`docker compose --profile imap stop imap-poller`. To stop reading a mailbox, remove it from `mailboxes.json` and
restart the poller (the config is read at start); its rows stay as history. Revoke the app password at the provider
and delete the password file.
