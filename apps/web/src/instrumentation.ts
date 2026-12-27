import * as Sentry from "@sentry/nextjs";

// Runs once when a Next.js server starts: importing the config validates it, so a bad
// INTAKE_API_URL (or INTAKE_WEB_ALLOWED_HOSTS) stops the server at startup rather than on the
// first request. Then Sentry (S7.1), only if the build was given a web DSN (lib/sentry.ts);
// its trace headers go to the API's origin only (S7.2).
export async function register() {
  const { config } = await import("@/lib/config");
  (await import("@/lib/auth-cookie")).localHosts();
  const options = (await import("@/lib/sentry")).sentryOptions("web-server", config.apiUrl);
  if (options !== null) Sentry.init(options);
}

// Errors in Server Components, route handlers, Server Actions and the proxy; a no-op while
// Sentry is off.
export const onRequestError = Sentry.captureRequestError;
