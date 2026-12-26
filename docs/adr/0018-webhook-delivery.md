# 0018 Webhook delivery: a signed outbox to the Standard Webhooks spec

Status: accepted (maintainer decision 2026-12-25; built in 6.1 on 2026-12-24).

## Context
- **D21** (PROJECT.md §4) is decided: build webhooks to the Standard Webhooks spec rather than use Svix. This ADR
  records how.
- **What leaves:** clean data leaves an accepted document through signed webhooks with a delivery log (PROJECT.md
  §2). The `deliver` stage moves a document from `accepted` to `delivered` (ADR 0012).
- **CLAUDE.md §5 and ADR 0015:** a call to a third party runs through the durable queue, with timeouts, retries with
  backoff and jitter, idempotency keys and a dead letter. No transaction stays open across a network call.
- **CLAUDE.md §8:** webhook signing keys live only in the deliver worker. Each new integration gets a threat model.
- **Standard Webhooks** (general knowledge of the spec at standardwebhooks.com, not re-read for this ADR; no network
  access while it was written): three headers, `webhook-id`, `webhook-timestamp` (Unix seconds) and
  `webhook-signature` (`v1,<base64 HMAC-SHA256>`, several separated by spaces). The signed content is
  `{id}.{timestamp}.{body}`. The secret is `whsec_` plus base64 bytes, and the base64-decoded bytes are the HMAC key.
  Receivers reject old timestamps and deduplicate on `webhook-id`.
- **The URL is the tenant's input.** A webhook sender fetches any URL a user types. Without care it is a server-side
  request forgery (SSRF) tool: it can reach the database, the object store, Ollama over Tailscale (100.64.0.0/10) or
  a cloud metadata address (169.254.169.254).

## Options
1. **Do nothing / simplest:** no webhooks. Receivers poll `GET /documents/{id}/result`. No signing, secrets or SSRF
   surface, but no push delivery either, and no delivery log. The MVP scope names push delivery.
2. **Send inline from validate:** POST to each endpoint at the end of the validate job. One slow receiver holds a
   validate slot, and a failed POST either fails a validation that succeeded or is lost.
3. **Svix** (hosted or self-hosted). Ruled out by D21: the build is the point of the section, and the hosted plan
   adds an account and a third party that holds the payloads.
4. **The deliver stage with a per-endpoint outbox, built to the spec (this decision).**
5. **A separate events table plus a deliveries table** (an event row, then one delivery row per endpoint). Cleaner
   if many event types fan out to many endpoints. One event type exists today.

## Decision
Option 4.

**The outbox.** Validate's finishing transaction moves the document to `accepted` and enqueues the deliver job in
the same commit (`StageRunner._finish`). That job is the transactional outbox entry, so an accepted document always
has a delivery pending. The deliver stage's first run writes one `deliveries` row per endpoint enabled at that moment.
That set is fixed: an endpoint added later does not receive older events, even on a manual retry.

**Payload and idempotency.**
- **Body:** `{"type": "document.accepted", "timestamp", "data": {document_id, generation, sha256, content_type,
  receipt, provenance}}`.
  - `receipt` is the accepted receipt: the validated extraction, or the reviewer's corrected receipt when a reviewer
    accepted the document.
  - `provenance` holds the extraction run ID, provider, model served, input mode, schema and pipeline versions, and
    the validation rules version and decision.
  - The body carries no document bytes, no filename and no parsed text.
- **Stored bytes:** the body is stored as text in the row. Every attempt sends the same bytes.
- **`webhook-id`:** `evt_` plus a UUIDv5 of document, generation and event type. It is stable across retries and
  endpoints, so receivers can deduplicate. A reprocess is a new generation and therefore a new event.
- **`webhook-timestamp`:** the time of each attempt, and the signature is recomputed for it. Receivers then never
  reject an honest retry as too old.

**Secrets.** Each endpoint gets its own secret, `whsec_` plus 32 random bytes in base64. The API returns it once, in
the create response. Three ways to protect it were considered:
- **Chosen: a separate table, `webhook_secrets`.** Only `deliver` can SELECT it. `api` can only INSERT, so it cannot
  read a secret back once created. The database enforces this through grants, and `tests/test_catalog.py` checks the
  grants list.
- *Column grants on `webhook_endpoints`:* the same effect, but the existing catalog check covers only table grants
  and UPDATE columns, so a stray `GRANT SELECT` would go unnoticed.
- *Encryption at rest with a key only deliver holds* (D34's envelope encryption, built in S5): protects against
  backups and database admins, which grants alone do not. Adopt it when D34 lands.

The API process sees the secret once, in memory, when it creates it. Nothing else in the API can read it.

**Retries and the dead letter.** Retries use the queue's single retry layer (ADR 0015).
- **Each run sends** every row that is not `delivered`. A row that was delivered is never sent again, so partial
  failure re-sends only the endpoints that failed.
- **Outcomes** follow ADR 0015:
  - 2xx: delivered;
  - timeouts, connection errors, DNS failures, 408, 429 and 5xx: transient. The row is marked `failed` and the stage
    raises a transient error, so the queue retries with exponential backoff and full jitter;
  - 3xx (redirects are never followed), other 4xx, a refused URL, and any other error in an attempt: permanent.
    One endpoint's error never stops the attempts to the others.
- **Run deadline:** a run starts no attempt that could end after 240 s, under the runner's 300 s timeout, so it stops
  and records by itself; rows it did not reach wait for the next run. If a run is cut off anyway (the stage timeout,
  a shutdown), the attempt in flight is recorded as `Interrupted`, and on the last attempt the rows are buried.
- **Dead rows:** when the stage will not retry (a permanent outcome, or the attempts are used up), every row not yet
  delivered becomes `dead`. The stage goes `dead`, and the document shows Failed at deliver. That is the dead letter:
  an operator's manual retry (`POST /documents/{id}/retry`) sends the `dead` rows again.
- **Disabled endpoints:** a row whose endpoint was disabled after the outbox was written becomes `dead` with
  `EndpointDisabled` and does not block the document.
- **No endpoints:** with no enabled endpoints, the document moves to `delivered` with an empty delivery log.

**SSRF protections** (in `intake_api.deliver`, checked again on every attempt):
- **Scheme:** `https` only. Plain `http` is allowed only to a loopback host, and only when
  `INTAKE_WEBHOOK_ALLOW_LOOPBACK` is set (local development; off by default), and then only to a port listed in
  `INTAKE_WEBHOOK_LOOPBACK_PORTS` (comma-separated; required when loopback is allowed; added 2026-12-24).
- **URL:** checked as httpx parses it, since httpx sends it: no user-info, at most 2048 characters, no whitespace
  or control characters, a port in 1-65535, and a host that is an IP literal or a DNS name (IDNA-encoded; no `%`,
  `\` or numeric last label such as `2130706433`).
- **Addresses:** the host is resolved and every address must be global. Private, loopback (unless allowed),
  link-local (metadata), CGNAT and Tailscale, multicast, reserved and unspecified addresses are refused, as are the
  IPv6 forms that carry such an IPv4 address (mapped, NAT64 `64:ff9b::/96`, compatible, translated); local-use
  NAT64, 6to4 and Teredo are refused outright. If any resolved address is refused, the URL is refused.
- **DNS rebinding:** the request connects only to addresses that were checked, in order (the next one only on a
  connect error, so nothing is sent twice), never to a second lookup. The URL host is replaced by that IP; the `Host`
  header and TLS SNI keep the ASCII hostname, so the certificate is still verified against the hostname.
- **Client:** redirects are not followed; proxies and `.netrc` from the environment are ignored (`trust_env=False`);
  connect, read and write timeouts, plus an overall per-attempt deadline. No connection is kept alive: the pool is
  keyed by the pinned IP, so a TLS connection made for one hostname must not carry another hostname's request. httpx's
  own request log line (it prints the URL) is turned down to warnings. The response body is never read. Only the
  status code is kept, and httpcore caps response headers at 100 KiB.
- **API checks:** the API runs the same checks on IP literals and schemes when an endpoint is created, so a bad URL
  fails early, and store the URL normalised (scheme and host in lower case, host IDNA-encoded). Delivery does the
  authoritative check.

**Data kept and logged.**
- **`deliveries`:** tenant, document, generation, endpoint, event ID and type, body, status (`pending`, `delivered`,
  `failed`, `dead`), attempts, last status code, last error class and timestamps.
- **Logs:** the endpoint ID, status code and error class only. Never the URL (it can carry a token), the secret or
  the body.

## Consequences
- **Delivery is at least once.** A stalled worker's job is run again (ADR 0011). Two runs can then both send to the
  same endpoint. Receivers deduplicate on `webhook-id`, as the spec expects.
- **One permanent failure stops automatic retries** for the whole document, including endpoints that only failed
  transiently. Those become `dead` too and go out again on the operator's retry. Per-endpoint independent schedules
  would need one job per delivery, which is more queue machinery than one event type needs.
- **Attempt history:** the delivery log keeps the last attempt per endpoint, not each attempt. The stage's
  `stage_runs` rows keep the per-attempt timing.
- **"Delivered" with no endpoints** means there was nothing to send to, not that a receiver acknowledged the event.
- **Secrets are plaintext at rest** until D34. A database backup or a superuser can read them.
- **New deliver role rights:** read the accepted result (`extraction_runs`, `validation_results` and the review
  tables), the endpoints and their secrets, and write its own delivery rows.
- **Endpoint cap:** at most 10 enabled endpoints per tenant, which bounds one run to 10 attempts of at most 15 s each,
  inside the stage's 300 s timeout. These are first values, not measured.

## Revisit when
- D34's envelope encryption lands (S5): encrypt `webhook_secrets` with a key only deliver holds.
- Secret rotation is needed: the spec allows several signatures in one header, so old and new secrets can overlap.
- A second event type appears (for example `document.rejected`), or per-attempt history is needed: option 5.
- An endpoint's failures start delaying other endpoints, or a tenant needs more than 10 endpoints: one job per
  delivery.
- A deployed backend is planned: egress through a proxy with an allowlist, on top of these checks.
