# 0019 API keys for machine clients

Status: accepted (maintainer decision 2026-12-25; built in 5.4 on 2026-12-24).

## Context
- **D19:** API keys for machines, Better Auth for people (D37: people's sessions are checked by FastAPI later, not
  here). Until now the API acted for one fixed `local-dev` tenant, served only to loopback, same-origin callers.
- **ADR 0017** already fixes the shape: the tenant ID sits inside the key, the API sets that tenant and only then
  looks the key up under normal RLS, alone in its own transaction. No cross-tenant lookup, no bypass role; an unknown
  tenant and a wrong secret get the same answer; no key is ever issued for `public-samples`.
- **CLAUDE.md §8:** least privilege per credential, keys never in logs, validate and rate-limit inputs.
- **No deployed API** (ADR 0003): the only callers today are local scripts, tests and the future web app.

## Options
1. **Do nothing / simplest:** keep the loopback dev tenant as the only way in. No machine client and no second
   tenant can ever use the API.
2. **One static shared token per tenant in config** (an env var). No table, but no revocation without a restart, no
   last-used, and the token sits in plain text in the API's settings.
3. **Opaque random keys looked up by hash across all tenants.** The usual pattern, but the lookup must see every
   tenant's keys, which needs a bypass role or a definer function: against ADR 0017.
4. **Keys carrying the tenant ID, stored as a hash, looked up under RLS** (ADR 0017's shape).
5. Signed tokens (JWT/PASETO) with the tenant as a claim. No lookup per request, but revocation needs a deny list
   anyway, and a signing key becomes a new secret to protect.

## Decision
Option 4.

**Format:** `intk_<tenant>_<secret>`.
- `<tenant>`: the tenant UUID's 16 bytes in lowercase base32 without padding (26 characters; canonical encoding
  only, so one tenant has one spelling).
- `<secret>`: 32 bytes from `secrets.token_bytes`, lowercase base32 (52 characters, 256 bits).
- The first 8 secret characters are the **prefix**: stored in clear, unique per tenant, shown by `intake-keys list`
  so a person can tell keys apart. It costs 40 of the 256 bits; 216 stay secret.
- Sent as `Authorization: Bearer <key>`.

**Storage: SHA-256 of the whole key, no pepper.**
- A slow hash (bcrypt, Argon2) or a pepper protects low-entropy secrets such as passwords. A 256-bit random secret
  can't be guessed from its hash either way, so both would add cost (and, for a pepper, one more secret to hold and
  rotate in the API and the CLI) for no gain. Hashing the whole key also binds the tenant part into the hash.
- The hash is compared with `hmac.compare_digest`. The row is found by `(tenant, prefix)`, never by the hash, and an
  unknown prefix is still compared against a dummy digest.

**Table `api_keys`** (migration 0008): `id`, `tenant_id`, `prefix`, `key_hash` (32 bytes), `scopes`, `name`,
`created_at`, `last_used_at`, `revoked_at`. RLS enabled and forced with the usual tenant policy; a check constraint
refuses the `public-samples` tenant.

**Who can do what (least privilege)**
- `api`: `SELECT` on `api_keys` and `UPDATE (last_used_at)` only. A compromised API can't mint, un-revoke or
  re-scope a key.
- Creating, listing and revoking: the `intake-keys create|list|revoke --tenant <id>` CLI, run by an operator as
  `migrator` (the admin path `intake-db` uses; no service runs as `migrator`). It still sets the tenant per
  transaction, since RLS is forced on the owner too. `create` prints the key once on stdout and never again.
- A definer function executable by no service was considered: the same effect with one more function to audit.

**Scopes:** one, `documents` (read and write documents and their results). A check constraint limits the column to
known scopes; a missing scope is a 403.

**`last_used_at`:** stamped at most once a minute per key, so a busy key isn't a write on every request.

**Coexistence with the dev tenant**
- A request that sends an `Authorization` header is authenticated by it, always. Malformed, wrong secret, unknown
  tenant, revoked, `public-samples`: one 401 response (same body, `WWW-Authenticate: Bearer`). A bad key never falls
  back to the dev tenant.
- With no header, the dev tenant is used only when it is configured (`INTAKE_DEV_TENANT_ID`, empty turns it off),
  the API is bound to loopback (settings check), the client is loopback and any `Origin` is allowed. Otherwise 401.
- The `Origin` check stays on the dev path only: it guards an ambient credential. A bearer key isn't sent by a
  browser on its own, and a cross-origin request carrying one needs a CORS preflight, which the API doesn't answer.

**Rate limiting: deferred, recorded as a follow-up.** Guessing a 256-bit key isn't a risk a limiter changes, and
upload size and model-spend caps already bound what one key costs. A per-process in-memory limiter would be wrong as
soon as the API runs more than one process, and no API is deployed (ADR 0003). A per-key limit lands before any
non-loopback deployment.

## Consequences
- **Easier:** any tenant can use the API from a script; keys are revocable and attributable (prefix, last use);
  tenant isolation stays entirely in RLS.
- **Harder:** an operator step (the CLI, with `migrator`'s credentials) to issue a key; no self-service until S5's
  web sign-in.
- **Regret risk in 12 months:** one coarse scope. Adding scopes is a constraint change plus a check per router.

## Cost
$0: no service, no new dependency.

## Revisit when
- The API is deployed beyond loopback (rate limiting becomes required).
- People sign in (D37) and need to create keys themselves.
- A second scope is needed (for example read-only keys for integrations).

## Update 2026-12-29: rate limiting is built
Waiting for the maintainer's approval (follow-up 119 stays open until then). It describes what was built, including
choices the decision above never made (a fixed window, failing open, a per-process write slot); the decision above is
unchanged and this note decides nothing. The per-key limit the decision deferred is `intake_api.ratelimit`
(follow-ups 17, 66, 461, 540):
- **Shared, not per process:** fixed windows counted in Postgres (`rate_limits`, migration 0015), so a limit holds
  across API processes; not the in-memory limiter rejected above. At most two single-row UPSERTs per request.
- **Writes:** requests that create documents (an upload, an email and each further attachment that will create one)
  or queue work on one (retry, reprocess), counted per caller (an API key by its prefix, a signed-in account, the
  loopback dev tenant, an IMAP mailbox) and per tenant. The caller's counter is taken first, so one noisy key can't
  use up its tenant's budget. A refusal is a 429 with `Retry-After`; refused requests still count against the caller.
- **Reads** of stored page data (`GET /documents/{id}/layout`, `GET /documents/{id}/pages/{n}/image`) under their own
  `read:` counters (migration 0030). No other read route is limited.
- **Known weakness:** a fixed window lets a caller send up to twice its limit across a window boundary; accepted for a
  coarse abuse guard. The limits are `INTAKE_RATE_LIMIT_*` settings: first values, not measured.
- **Fails open:** if the limiter's own database work fails, the request goes through with a log line, a warning for
  a transient error and an error for a refusal (a misconfiguration that would otherwise turn limits off unseen).
- **Prune:** counters whose window ended are deleted by the maintenance worker (`maintenance.prune_rate_limits`,
  migration 0031).
- **One process-local cap, on purpose:** concurrent writes per API process (`write_slot`, `INTAKE_WRITE_CONCURRENCY`;
  a 503 with `Retry-After: 1`). It is a memory bulkhead (each write may hold a whole file), not a rate limit.
- **Not covered here:** the OAuth callbacks' count across processes is built behind `INTAKE_DRIVE_CALLBACK_SHARED`
  and `INTAKE_SHEETS_CALLBACK_SHARED`, off by default until the ADR 0024 and 0025 amendments are decided (follow-up
  163); sign-in attempts have no limit yet (ADR 0021, follow-up 110).
- **Revisit:** the first "Revisit when" item still holds: before the API is deployed beyond loopback, set the limits
  from measured traffic and alert on the limiter's error line (today it is a log line only: Sentry receives no
  log lines, `default_integrations=False`).

## Amendment 2026-12-31: key scopes (amended 2026-12-31 by the maintainer)
Answers the "a second scope is needed" revisit item. A key carries one of two scopes (migration 0037 widens the
column's CHECK; `intake_api.apikeys`):
- **`documents`**, the default: every route of the key's tenant, as before. Keys made before keep it unchanged.
- **`mcp`**, for the MCP server (ADR 0026): only the read routes the server calls and the push route
  (`POST /documents/{id}/exports`), listed in `apikeys.MCP_ROUTES` and matched on the route's path template, never
  the raw path. Every other route answers it 403 ("key lacks scope documents"): upload, email, retry, reprocess,
  every review action (fetching a single task too, since that refreshes a claim), webhook and integration settings,
  the runs summary. A route added later is closed to `mcp` keys until it is added to the list; a test checks every
  listed route exists.
- Made with `intake-keys create --scope mcp`; `intake-keys list` shows each key's scopes. Keys are still created
  only by the CLI: there are no key-management HTTP routes for any key to reach.
- Rate limits are unchanged: an `mcp` key is a caller like any other key.
