// Runs once when a Next.js server starts: importing the config validates it, so a bad
// INTAKE_API_URL (or INTAKE_WEB_ALLOWED_HOSTS) stops the server at startup rather than on the
// first request.
export async function register() {
  await import("@/lib/config");
  (await import("@/lib/auth-cookie")).localHosts();
}
