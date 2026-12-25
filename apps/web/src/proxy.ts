/**
 * Optional sign-in gate (ADR 0021). With `INTAKE_WEB_REQUIRE_SIGN_IN=1`, a page request without
 * a session cookie of the token's shape is sent to /sign-in. This is navigation, not access
 * control: the API checks the session on every call and sets the tenant. A forged token of the
 * right shape gets a 401 from the API (a sent credential never falls back to the dev tenant), and
 * any other cookie value is never forwarded: `sessionHeaders()` fails closed in this mode too, so
 * no API call is made without a token. Off by default, so local development keeps the API's
 * loopback dev tenant.
 */

import { NextResponse, type NextRequest } from "next/server";

import { SESSION_COOKIE, isSessionToken, signInRequired } from "@/lib/auth-cookie";

export function proxy(request: NextRequest) {
  if (!signInRequired() || isSessionToken(request.cookies.get(SESSION_COOKIE)?.value)) {
    return NextResponse.next();
  }
  return NextResponse.redirect(new URL("/sign-in", request.url));
}

export const config = {
  // Everything except the sign-in page itself, Next.js assets and the favicon.
  matcher: ["/((?!sign-in|_next/static|_next/image|favicon.ico).*)"],
};
