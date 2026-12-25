/**
 * The web session cookie's name and the token's shape, shared by the server-side auth module and
 * the proxy (which can't import `next/headers`). The cookie holds the opaque token FastAPI
 * issued; the web app never decodes or trusts it, it only forwards it (ADR 0021).
 */
export const SESSION_COOKIE = "intake_session";

// The API's token shape (sessions.py `_TOKEN`); anything else in the cookie is never forwarded.
export const SESSION_TOKEN = /^ises_[a-z2-7]{26}_[a-z2-7]{52}$/;

export function isSessionToken(value: string | undefined): value is string {
  return value !== undefined && SESSION_TOKEN.test(value);
}

/**
 * `INTAKE_WEB_REQUIRE_SIGN_IN=1`: every API call needs a session. The web app then fails closed:
 * with no well-formed token it calls no API (so a junk cookie can't reach the API's loopback dev
 * tenant through this server) and sends the request to /sign-in.
 */
export function signInRequired(): boolean {
  return process.env.INTAKE_WEB_REQUIRE_SIGN_IN === "1";
}
