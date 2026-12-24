// Runs once when a Next.js server starts: importing the config validates it, so a bad
// INTAKE_API_URL stops the server at startup rather than on the first request.
export async function register() {
  await import("@/lib/config");
}
