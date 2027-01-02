/**
 * People sign-in (S5.2; D19, D37; ADR 0021, proposed). FastAPI owns accounts and sessions and
 * checks the session on every call, then sets the tenant (apps/api/src/intake_api/sessions.py).
 * The web server only keeps the opaque session token in an HttpOnly cookie on its own origin
 * and forwards it to the API as `Authorization: Bearer`. It has no database role and holds no
 * secret: the token is the browser's own credential, and the API URL stays server-side.
 *
 * Server-side only: `signIn` and `signOut` set cookies, so only Server Actions call them.
 */

import { cookies, headers } from "next/headers";
import { redirect } from "next/navigation";

import {
  SESSION_COOKIE,
  SESSION_TOKEN as TOKEN,
  devTenantAllowed,
  revokeThenForget,
} from "@/lib/auth-cookie";
import { config } from "@/lib/config";

export { SESSION_COOKIE };

export type Session = {
  user_id: string;
  email: string;
  tenant_id: string;
  expires_at: string;
};

export type SignInOutcome = { ok: true; session: Session } | { ok: false; message: string };

const TIMEOUT_MS = 5000;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// The API's bounds (sessions.py): longer input can't sign in, so it isn't sent.
export const EMAIL_MAX = 254;
export const PASSWORD_MAX = 1024;

const UNAVAILABLE = "Sign-in is unavailable right now: the Intake API didn’t answer. Try again.";

/** The session token from this request's cookie, if it has the token's shape. */
export async function sessionToken(): Promise<string | null> {
  const value = (await cookies()).get(SESSION_COOKIE)?.value;
  return value !== undefined && TOKEN.test(value) ? value : null;
}

/**
 * Headers that forward this request's session to the API: spread them into every server-side
 * API call, and call it before the request's try/catch (with sign-in required it redirects,
 * which works by throwing). With no session there are none, and the API falls back to the
 * loopback dev tenant when it is configured (ADR 0019), unless `INTAKE_WEB_REQUIRE_SIGN_IN=1`:
 * then there is no API call at all and the request goes to /sign-in (fail closed). The same
 * happens when the browser reached this server under a Host that isn't a local hostname, or
 * this server listens beyond loopback (`devTenantAllowed`): the API only ever sees this server's
 * own loopback call, so the web server applies the API's loopback rule itself before falling
 * back to no credential.
 */
export async function sessionHeaders(): Promise<Record<string, string>> {
  const token = await sessionToken();
  if (token !== null) return { authorization: `Bearer ${token}` };
  if (!devTenantAllowed((await headers()).get("host"))) redirect("/sign-in");
  return {};
}

function isSession(value: unknown): value is Session {
  if (typeof value !== "object" || value === null) return false;
  const v = value as Record<string, unknown>;
  return (
    typeof v.user_id === "string" &&
    typeof v.email === "string" &&
    typeof v.tenant_id === "string" &&
    typeof v.expires_at === "string"
  );
}

async function call(path: string, init: RequestInit): Promise<Response | null> {
  try {
    return await fetch(`${config.apiUrl}${path}`, {
      ...init,
      cache: "no-store",
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch {
    return null; // unreachable or timed out; the message never includes the request body
  }
}

/** Sign in and set the session cookie. The password goes to the API only, never to a log. */
export async function signIn(
  workspace: string,
  email: string,
  password: string,
): Promise<SignInOutcome> {
  if (!UUID.test(workspace) || email.length > EMAIL_MAX || password.length > PASSWORD_MAX) {
    return { ok: false, message: "Wrong workspace, email or password." };
  }
  const res = await call("/auth/sessions", {
    method: "POST",
    headers: { "content-type": "application/json", accept: "application/json" },
    body: JSON.stringify({ workspace, email, password, transport: "token" }),
  });
  if (res === null) return { ok: false, message: UNAVAILABLE };
  if (res.status === 401) return { ok: false, message: "Wrong workspace, email or password." };
  if (res.status !== 201) {
    return { ok: false, message: `Sign-in failed: the Intake API answered ${res.status}.` };
  }
  const body: unknown = await res.json();
  const token = (body as { token?: unknown }).token;
  if (!isSession(body) || typeof token !== "string" || !TOKEN.test(token)) {
    return { ok: false, message: "Sign-in failed: the Intake API sent an unexpected answer." };
  }
  (await cookies()).set(SESSION_COOKIE, token, {
    httpOnly: true,
    // Lax, not Strict: a link from elsewhere opens signed in. Every change is a Server Action
    // (POST, and Next.js checks its Origin against the Host), so Lax doesn't open CSRF.
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    expires: new Date(body.expires_at),
  });
  const session: Session = {
    user_id: body.user_id,
    email: body.email,
    tenant_id: body.tenant_id,
    expires_at: body.expires_at,
  };
  return { ok: true, session };
}

/**
 * The signed-in session, `null` when there is none (or the API refused it: expired, revoked,
 * signed out elsewhere), or `"unavailable"` when the API can't say.
 */
export async function currentSession(): Promise<Session | null | "unavailable"> {
  const token = await sessionToken();
  if (token === null) return null;
  const res = await call("/auth/session", {
    headers: { accept: "application/json", authorization: `Bearer ${token}` },
  });
  if (res === null) return "unavailable";
  if (res.status === 401) return null;
  if (!res.ok) return "unavailable";
  const body: unknown = await res.json();
  return isSession(body) ? body : "unavailable";
}

/**
 * Revoke the session at the API, then clear the cookie. Returns false when the API couldn't be
 * told: the cookie stays, so the person is still signed in here and can retry the sign-out
 * (deleting it first would leave a live session that nobody in the browser can revoke).
 */
export async function signOut(): Promise<boolean> {
  const token = await sessionToken();
  const store = await cookies();
  return revokeThenForget(
    token,
    async (bearer) => {
      const res = await call("/auth/session", {
        method: "DELETE",
        headers: { authorization: `Bearer ${bearer}` },
      });
      return res === null ? null : res.status;
    },
    () => {
      store.delete(SESSION_COOKIE);
    },
  );
}
