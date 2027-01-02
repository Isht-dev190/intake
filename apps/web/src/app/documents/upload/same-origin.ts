/**
 * The upload route's CSRF check (route.ts): the request must come from a page of this site.
 * Browsers send `Origin` on every POST made from script, and `Sec-Fetch-Site` in most cases; a
 * cross-site page can forge neither. A request without `Origin` (curl, a script) is refused too:
 * those call the API's `POST /documents` directly.
 */
export function sameOrigin(headers: Headers): boolean {
  const site = headers.get("sec-fetch-site");
  if (site !== null && site !== "same-origin") return false;
  const origin = headers.get("origin");
  const host = headers.get("host");
  if (origin === null || host === null) return false;
  try {
    return new URL(origin).host === host.trim().toLowerCase();
  } catch {
    return false;
  }
}
