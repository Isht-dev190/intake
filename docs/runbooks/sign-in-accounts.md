# Runbook: revoke sign-in sessions, reset a password

People sign in to the web app with a per-tenant account (S5.2, ADR 0021 proposed). Accounts are managed only by the
operator CLI `intake-users` (`apps/api/src/intake_api/sessions.py`, `main`), which connects as `migrator` and sets
the tenant on every transaction. Run it from `apps/api`. Passwords are read from the terminal without echo (asked
twice) or from the first line of piped stdin, never from an argument (`_read_password`).

## Look

`uv run intake-users list --tenant <tenant id>` prints one line per account: `id  email  created ...
active|disabled ...  sessions <live count>` (live = not revoked and not expired; an idle session still counts
until it is used and refused).

## Sign an account out everywhere

`uv run intake-users revoke-sessions --tenant <tenant id> --email <email>` prints `revoked <n> session(s)`; exit 1
with `no such account in that tenant`. Every session of that account is refused on its next request
(`authenticate_session` checks `revoked_at` each time). There is no command to revoke one session of an account;
the person can end their own with sign-out (`DELETE /auth/session`).

## Reset a password

`uv run intake-users set-password --tenant <tenant id> --email <email>`, then type the new password twice. It must
have 12 to 1024 characters (`PASSWORD_MIN`, `PASSWORD_MAX`). It prints `password set; the account's sessions are
revoked`: the account's sessions are revoked in the same transaction, and any session signed in before the change
is refused anyway because its `password_changed_at` no longer matches. Give the new password to the person over a
channel other than the one the request came in on; there is no self-service reset and no email flow.

## Lock an account

`uv run intake-users disable --tenant <tenant id> --email <email>` prints `account disabled; its sessions are
revoked`. A disabled account's sign-in gets the same 401 as a wrong password. There is no `enable` command: undoing
a disable needs a new account (`create`) or a change by hand in the database.

## A suspected compromise

1. `disable` the account (stops new sign-ins and every session at once).
2. Check what the account did: review decisions made with a web session record the reviewer as
   `user:<user id>` (`review.py`), the `id` that `list` prints. API keys are separate from accounts and are rotated
   with `docs/runbooks/key-rotation.md`.
3. Once it is safe, create a new account or re-enable by hand, and `set-password`.

## Not covered

- No audit log of sign-ins beyond the server log lines (`signed out: session <id>` and the refusal reasons, never
  a token or password).
- Session lifetime and idle timeout are settings (`INTAKE_SESSION_TTL_S`, default 12 h; `INTAKE_SESSION_IDLE_S`,
  default 2 h; `settings.py`): chosen defaults, not measured.
