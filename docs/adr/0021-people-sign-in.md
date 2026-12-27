# 0021 People sign-in and web sessions

Status: accepted (2026-12-27, by the maintainer). Previously: proposed (built in S5.2 on 2026-12-25; the maintainer decides at the S5 gate). It departs from D37's wording
("Better Auth in Next.js") while keeping D37's guarantees; see Decision.

## Context
- **D19:** API keys for machines (ADR 0019), Better Auth for people. **D37:** Better Auth in Next.js for login and
  sessions; every data call goes through FastAPI, which checks the session and sets the tenant; no database role for
  the web app.
- **ADR 0017:** the tenant comes from the credential and every lookup runs under RLS for that tenant; no bypass role,
  no cross-tenant lookup. ADR 0019 applied it to API keys (`intk_<tenant>_<secret>`).
- **CLAUDE.md §8:** least privilege per credential; secrets never in the frontend, prompts or logs.
- **Offline constraint (2026-12-25):** `better-auth` is not in the local pnpm store, and this build could not
  download it. What follows about Better Auth is from memory and **unverified**: it is a TypeScript auth framework
  whose server keeps users, sessions, accounts (which hold the email/password credential's hash) and verification
  tokens in a database it reaches through an adapter (Kysely for Postgres, Drizzle, Prisma, or a custom adapter);
  it hashes passwords with scrypt by default; it signs its session cookie with `BETTER_AUTH_SECRET`; it can cache
  the session in a signed cookie (cookie cache) and has a JWT plugin that publishes a JWKS for other services.

## Options
1. **(a) Better Auth with a custom adapter whose storage is FastAPI endpoints.** Keeps Better Auth's flows and UI
   helpers with no database role in Next.js. But the adapter is generic create/find/update/delete over Better Auth's
   models, so FastAPI must expose that CRUD to the Next.js server behind a service secret: the web server can then
   read any account's password hash and mint sessions for anyone, in every tenant. Two systems own sessions.
2. **(b) Better Auth stateless (cookie cache or JWT), FastAPI verifying a signed token.** FastAPI checks a signature
   with a verification key (JWKS). Still needs storage for accounts (back to a database role or option a), puts
   `BETTER_AUTH_SECRET` in the web server, and revocation needs a deny list or short tokens plus a refresh path.
3. **(c) FastAPI owns accounts and sessions; Better Auth only as the Next.js client/UI layer.** Better Auth's client
   expects its own server endpoints, so this is mostly re-implementing its server contract in FastAPI to reuse
   small client helpers.
4. **(d) Simplest: FastAPI-issued opaque session tokens, password sign-in, no Better Auth yet.** FastAPI hashes
   passwords, stores sessions (hash only) under RLS and checks them per request. Next.js keeps the token in an
   HttpOnly cookie on its own origin and forwards it as a bearer token.
5. **Do nothing:** keep the loopback dev tenant and API keys. No person can sign in; S5 doesn't close.

## Decision
Option 4 (d), built now. It is the only option that keeps all of D37's guarantees with no new secret: FastAPI checks
the session and sets the tenant on every call, the web app has no database role and no secret of its own, and
accounts and sessions live in Postgres under the same RLS as every other tenant table. It also needs no download.
**Changing D37's "Better Auth" wording is the maintainer's call**; if Better Auth is wanted later (for social login
or passkeys), option (a) with a narrow adapter is the path, and this ADR is revisited.

**Accounts are per tenant** (`users`, migration 0013): a person names the workspace (the tenant ID), their email and
their password; the account is looked up under that tenant, as API keys are. A person in two tenants has two
accounts. A global identity with memberships was considered: the sign-in lookup by email would be cross-tenant (a
definer function or a non-RLS table holding which tenants a person is in), against ADR 0017. Revisit with OAuth
(S6), which brings a global identity anyway.

**Passwords:** no password-hashing library is installed, so `hashlib.scrypt` from the standard library, N=2^15, r=8,
p=3, 16-byte salt, 32-byte output, stored as `scrypt$n=..,r=..,p=..$<salt>$<hash>` so the cost can rise later. The
setting is meant as one of the equal-cost scrypt rows of OWASP's Password Storage Cheat Sheet, but it is **quoted
from memory offline: the OWASP figures are unverified** (no network on 2026-12-25 or 2026-12-27; follow-up 111).
**Measured cost** (run `scrypt-timing-20261227-105128-377-020d`, `scripts/time_scrypt.py`, at de9ea54 on a dirty
tree, on the development laptop, not a deployment host; other work may have shared the machine; registry row in
`docs/PROJECT.md` §12): one `verify_password` took 676 / 685 / 704 ms (min / median / max of 9), and 4 at once on 4
threads (the sign-in pool) 709 / 1091 / 1148 ms per batch; 32 MiB per hash, computed from the parameters. So one
sign-in costs about 0.7 s of one core here. The batch times are disturbed (the first three 709 to 788 ms, the last
six 1080 to 1148 ms: the machine's state changed during the run), so this run gives no throughput figure and is not
usable for sizing the pool or the 64-in-flight bound. Whether to change the cost stays open until it is measured, with
more repeats on a quiet machine, on the host that serves sign-ins.
Input is NFKC-normalized. Sign-in hashes run on a dedicated pool of 4 threads per process, so a
waiting sign-in holds no thread of asyncio's default executor (which resolves host names for new database and
object-store connections); past 64 sign-ins in flight the next gets 503 with `Retry-After` (both bounds policy
choices, not measurements). The no-account dummy hash is built on that pool, never on the event loop. Stored
parameters are bounded so a tampered row can't ask for unbounded memory. Length 12 to 1024 characters (a policy
choice).

**No oracle:** an unknown workspace, unknown email, disabled account, `public-samples` workspace, malformed input and
wrong password get one 401 (`invalid workspace, email or password`), each after one account lookup (where the input
has the right shape) and one scrypt verification (a dummy hash when there is no account). Request fields are plain
strings with defaults and the password a `SecretStr`, so a validation error can't echo the body.

**Session tokens:** `ises_<tenant>_<secret>` (tenant UUID and 32 random bytes, lowercase base32, canonical only).
Stored as SHA-256 of the whole token (a 256-bit secret needs no slow hash, as ADR 0019). `web_sessions` holds
`expires_at` (absolute, `INTAKE_SESSION_TTL_S`, default 12 h), `last_seen_at` (idle timeout `INTAKE_SESSION_IDLE_S`,
default 2 h, stamped at most once a minute), `revoked_at`. A session is refused when revoked, expired, idle, its
account is disabled, or the account's password changed since its sign-in: the session copies the account's
`password_changed_at` from the row its sign-in verified and must still match it, so a password change racing a
sign-in can't leave a session made with the old password. A trigger keeps `api`'s two column rights to their use:
a revoked session can't be un-revoked and `last_seen_at` can't be set past `now()`. A session is deleted with its
account. Times are the database's. Both defaults are chosen values, not measurements.

**Credential order** (`apikeys.authenticate`): an `Authorization` header decides, always (a bearer API key, or a
bearer session token); then the `intake_session` cookie; then the loopback dev tenant. A bad credential at any step
is a 401 and never falls back to a later one.

**CSRF:**
- Next.js → API: the token travels as a bearer header, which no browser sends on its own. Every change in the web app
  is a Server Action: POST only, and Next.js compares its Origin with the Host. The web cookie is HttpOnly,
  SameSite=Lax (so a link from elsewhere opens signed in), Secure in production.
- Browser → API directly (cookie transport, for later): the API's cookie is HttpOnly, SameSite=Strict, Secure (off
  only by setting, for plain-http local work). A cookie request that changes state must carry an `Origin` in
  `INTAKE_ALLOWED_ORIGINS`, else 403; a missing Origin is refused too. Sign-in refuses a disallowed Origin (login CSRF).

**Least privilege:** `api` may `SELECT` accounts (it verifies passwords), `SELECT`/`INSERT` sessions and `UPDATE`
only `last_seen_at` and `revoked_at`. It can't create, enable or re-password an account. Both tables carry forced RLS,
the tenant policy, the `api_not_public_samples` policy and a check refusing `public-samples`. Accounts are managed by
`intake-users create|set-password|disable|revoke-sessions|list --tenant <id> --email <e>`, run as `migrator`; the
password is read from the terminal without echo or from stdin, never from arguments, and is never printed or logged.

**Rate limiting: not built, a follow-up.** The hash cost and the concurrency cap bound the work per attempt, not the
number of attempts. A per-process limiter is wrong once the API runs more than one process, and no API is deployed
(ADR 0003). Per-account and per-client failure limits (with care not to let anyone lock an account out) land before
any non-loopback deployment.

## Consequences
- **Easier:** people sign in to a tenant from the web app; the same RLS guards their reads as API keys'; sessions
  are revocable from the CLI and end on sign-out, disable or password change.
- **Harder:** the sign-in form asks for a workspace ID (no slug lookup: the `api` role can't read `tenants`); no
  self-service sign-up, password reset or email verification; a person in several tenants keeps several accounts.
- **Review attribution:** a session caller acts on the review queue as `user:<user id>`; a body `reviewer` naming
  anyone else is refused with 403, and `user:` names are reserved as `key:` names are. The web review screen sends no
  self-reported name when signed in.
- **Forwarding is wired but not browser-checked:** `lib/api.ts`, `lib/review.ts` and `lib/runs.ts` forward the
  session through `sessionHeaders()` (follow-up 108). With `INTAKE_WEB_REQUIRE_SIGN_IN=1` the web app fails closed:
  without a well-formed session token it calls no API and sends the request to `/sign-in`, so a junk cookie can't
  reach the API's loopback dev tenant through the web server.
- **Regret risk in 12 months:** if Better Auth is adopted, accounts move or are bridged through an adapter; the
  per-tenant accounts may need merging into a global identity.

## Cost
$0: no service, no new dependency (stdlib scrypt; `better-auth` not added).

## Revisit when
- The maintainer decides D37 at the S5 gate (Better Auth, or this).
- OAuth or SSO arrives (S6): global identities and memberships.
- The API is deployed beyond loopback (rate limiting required; cookie transport, `Secure` and origins reviewed).
- Hash timing is measured on the deployment host (scrypt cost recalibrated from a recorded measurement).

## Amendment 2026-12-26 (stamp interval)
`last_seen_at` is stamped at most every `min(60, INTAKE_SESSION_IDLE_S / 2)` seconds (`sessions.stamp_interval_s`),
not "at most once a minute", and the idle check allows that interval on top of the timeout, so a session ends between
`INTAKE_SESSION_IDLE_S` and `INTAKE_SESSION_IDLE_S` plus the interval after its last request (`sessions.is_idle`).
The decision is unchanged.
