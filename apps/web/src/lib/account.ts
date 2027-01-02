/**
 * The header's read of who this browser is signed in as (U9): GET /whoami with the session
 * token, read through `accountState` (lib/whoami.ts). Server-side only; called by
 * components/account-header.tsx.
 *
 * Signed out (no valid token), there is no API call at all: the header offers Sign in. It never
 * calls `sessionHeaders()`, which redirects to /sign-in when sign-in is required, so the sign-in
 * page itself (which renders the header too) can't redirect to itself; and it sends only the
 * session's own token, to /whoami only (scripts/auth.test.mjs checks both).
 */

import { sessionToken } from "@/lib/auth";
import { config } from "@/lib/config";
import { accountState, type AccountState } from "@/lib/whoami";

// Short: the header renders with every page, and a slow API must not hold the page up for long.
const TIMEOUT_MS = 2000;

export async function readAccount(): Promise<AccountState> {
  const token = await sessionToken();
  if (token === null) return { kind: "signed_out" };
  let res: Response;
  try {
    res = await fetch(`${config.apiUrl}/whoami`, {
      cache: "no-store",
      headers: { accept: "application/json", authorization: `Bearer ${token}` },
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch {
    return { kind: "unavailable" };
  }
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    // Not JSON: `accountState` treats it as no answer.
  }
  return accountState(res.status, body);
}
