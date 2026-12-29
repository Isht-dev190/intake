/**
 * The web session cookie's name and the token's shape, shared by the server-side auth module and
 * the proxy (which can't import `next/headers`). The cookie holds the opaque token FastAPI
 * issued; the web app never decodes or trusts it, it only forwards it (ADR 0021).
 */
import { loopbackBind } from "@/lib/bind";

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

/**
 * Hostnames the browser may use for this server while a request can fall back to the API's
 * loopback dev tenant (no session token, sign-in not required). The web server calls the API from
 * 127.0.0.1 with no Origin, so the API's own loopback, Host and Origin checks (apikeys.dev_tenant,
 * TrustedHostMiddleware) always pass for it, whoever the browser is. This list puts the API's rule
 * back in front of the dev tenant: a DNS-rebinding page (Host evil.example) or a visitor using a
 * LAN or tailnet address is refused. `INTAKE_WEB_ALLOWED_HOSTS` (comma-separated hostnames, no
 * port) replaces the default; a hostname added there acts as the dev tenant from any port.
 */
export const DEFAULT_LOCAL_HOSTS: readonly string[] = ["localhost", "127.0.0.1", "[::1]"];

const LABEL = "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?";
// A DNS name or a bracketed IPv6 literal, lower-case, no port.
const HOSTNAME = new RegExp(`^(?:${LABEL}(?:\\.${LABEL})*|\\[[0-9a-f:.]+\\])$`);
// A Host header: hostname (or [IPv6]) and an optional port.
const HOST_HEADER = /^([^:[\]]+|\[[0-9a-f:.]+\])(?::(\d{1,5}))?$/;

/** The allowed hostnames from `INTAKE_WEB_ALLOWED_HOSTS`; a malformed entry is an error. */
export function localHosts(
  raw: string | undefined = process.env.INTAKE_WEB_ALLOWED_HOSTS,
): Set<string> {
  if (raw === undefined || raw.trim() === "") return new Set(DEFAULT_LOCAL_HOSTS);
  const hosts = raw.split(",").map((entry) => entry.trim().toLowerCase());
  for (const host of hosts) {
    if (!HOSTNAME.test(host)) {
      throw new Error(
        `INTAKE_WEB_ALLOWED_HOSTS must list hostnames without a port, got ${JSON.stringify(host)}`,
      );
    }
  }
  return new Set(hosts);
}

/**
 * Whether a request's Host header names an allowed hostname (any port). A missing or malformed
 * header is not allowed. The client sets Host, so this stops DNS rebinding, not a LAN peer that
 * forges `Host: localhost`: that is what the loopback bind is for (`-H 127.0.0.1` in
 * package.json, checked at run time by `devTenantAllowed`).
 */
export function isLocalHost(
  host: string | null | undefined,
  allowed: ReadonlySet<string> = localHosts(),
): boolean {
  if (host === null || host === undefined) return false;
  const match = HOST_HEADER.exec(host.trim().toLowerCase());
  if (match === null) return false;
  const [, name, port] = match;
  if (port !== undefined && Number(port) > 65535) return false;
  return HOSTNAME.test(name) && allowed.has(name);
}

/**
 * Whether a request with no session token may fall back to the API's loopback dev tenant (no
 * credential sent): sign-in is not required, the browser used a local hostname (`isLocalHost`),
 * and this server listens on loopback only (`loopbackBind`, follow-up 131), so no LAN or tailnet
 * peer can have reached it whatever Host it sends. The proxy, `sessionHeaders()` and the upload
 * and poll routes all ask this one question.
 */
export function devTenantAllowed(
  host: string | null | undefined,
  bound: () => boolean = loopbackBind,
): boolean {
  return !signInRequired() && isLocalHost(host) && bound();
}

/**
 * Sign-out in the safe order: revoke the session at the API first, and forget the token (delete
 * the cookie) only once the API has ended it (204) or no longer knows it (401). If the API can't be
 * told, the browser keeps the token, so the person can retry rather than leave a live session
 * nobody holds. `revoke` returns the API's status, or null when it didn't answer.
 */
export async function revokeThenForget(
  token: string | null,
  revoke: (token: string) => Promise<number | null>,
  forget: () => void | Promise<void>,
): Promise<boolean> {
  if (token !== null) {
    const status = await revoke(token);
    if (status !== 204 && status !== 401) return false;
  }
  await forget();
  return true;
}
