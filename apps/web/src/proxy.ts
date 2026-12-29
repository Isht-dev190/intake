/**
 * Optional sign-in gate (ADR 0021). With `INTAKE_WEB_REQUIRE_SIGN_IN=1`, a page request without
 * a session cookie of the token's shape is sent to /sign-in. This is navigation, not access
 * control: the API checks the session on every call and sets the tenant. A forged token of the
 * right shape gets a 401 from the API (a sent credential never falls back to the dev tenant), and
 * any other cookie value is never forwarded: `sessionHeaders()` fails closed in this mode too, so
 * no API call is made without a token. Off by default, so local development keeps the API's
 * loopback dev tenant.
 *
 * Without a session token the API serves the dev tenant to this server's own loopback call, so
 * the dev-tenant fallback is only for a browser that reached this server under a local hostname
 * (`isLocalHost`): any other Host (a DNS-rebinding page, a LAN or tailnet address) gets a 403.
 * `sessionHeaders()` applies the same rule, for any request this matcher leaves out.
 *
 * With sign-in required, a Server Action call (a POST carrying Next.js's `next-action` header) is
 * not redirected here: a 307 answer to an action's fetch reaches the screen as "the web server
 * didn't answer" (browser-check-20261229-181855-973d). The action runs instead, and the first API
 * call it makes goes through `sessionHeaders()`, which redirects to /sign-in the way Next.js
 * carries an action's redirect to the client, so no API call is made without a token.
 */

import { NextResponse, type NextRequest } from "next/server";

import { SESSION_COOKIE, isLocalHost, isSessionToken, signInRequired } from "@/lib/auth-cookie";

export function proxy(request: NextRequest) {
  if (isSessionToken(request.cookies.get(SESSION_COOKIE)?.value)) return NextResponse.next();
  if (signInRequired()) {
    if (isServerAction(request)) return NextResponse.next();
    return NextResponse.redirect(new URL("/sign-in", request.url));
  }
  if (!isLocalHost(request.headers.get("host"))) {
    return new NextResponse(
      "Forbidden: without a session this server serves only a local hostname. Sign in at /sign-in.",
      { status: 403, headers: { "content-type": "text/plain; charset=utf-8" } },
    );
  }
  return NextResponse.next();
}

function isServerAction(request: NextRequest): boolean {
  return request.method === "POST" && request.headers.has("next-action");
}

export const config = {
  // Everything except the sign-in page itself, the upload route, Next.js assets and the favicon.
  // The upload route (`app/documents/upload/route.ts`) is left out because Next.js buffers a
  // body for this proxy only up to `proxyClientMaxBodySize` (10 MB) and silently cuts the rest;
  // raising that cap would buffer every matched POST up to it. The route applies the same
  // session and Host rule itself (follow-up 289; scripts/auth.test.mjs checks the matcher).
  matcher: ["/((?!sign-in|documents/upload$|_next/static|_next/image|favicon.ico).*)"],
};
