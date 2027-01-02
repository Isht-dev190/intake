/**
 * Server-side configuration, validated once when the module loads (and at server start, via
 * `src/instrumentation.ts`). The web app holds no secrets: the API base URL is all it needs.
 */

const DEFAULT_API_URL = "http://127.0.0.1:8000";

export function parseApiUrl(raw: string | undefined): string {
  const value = raw === undefined || raw.trim() === "" ? DEFAULT_API_URL : raw.trim();
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new Error(`INTAKE_API_URL is not a valid URL: ${JSON.stringify(value)}`);
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new Error(`INTAKE_API_URL must be an http(s) URL, got protocol ${url.protocol}`);
  }
  if (url.username !== "" || url.password !== "") {
    throw new Error("INTAKE_API_URL must not carry credentials");
  }
  if (url.search !== "" || url.hash !== "") {
    throw new Error("INTAKE_API_URL must not have a query string or fragment");
  }
  // Base URL without a trailing slash, so paths join as `${apiUrl}/documents`.
  return url.href.replace(/\/+$/, "");
}

export const config = {
  apiUrl: parseApiUrl(process.env.INTAKE_API_URL),
} as const;
