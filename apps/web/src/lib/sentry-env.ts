/**
 * The web app's Sentry settings, read once by `next.config.ts` at build or dev-server start
 * (S7.1; runbook docs/runbooks/sentry.md). Server side only: the result is what the config
 * passes to the bundles as `env`, so the browser gets the web DSN (a DSN is public by design:
 * it only lets a client send events) and the trace rate, and nothing else from the file.
 *
 * Sources, in order: the real environment (an empty `INTAKE_SENTRY_DSN_WEB` turns Sentry off),
 * then `INTAKE_SENTRY_DSN_WEB` and `INTAKE_SENTRY_TRACES_SAMPLE_RATE` from the gitignored
 * `infra/local/sentry.env` if it exists. No DSN and Sentry stays off; a value that isn't a DSN,
 * or a rate outside 0 to 1, stops the build. Tracing is off at rate 0, the default (S7.2).
 */

export type SentryPublicEnv = {
  NEXT_PUBLIC_INTAKE_SENTRY_DSN: string;
  NEXT_PUBLIC_INTAKE_ENVIRONMENT: string;
  NEXT_PUBLIC_INTAKE_RELEASE: string;
  NEXT_PUBLIC_INTAKE_SENTRY_TRACES_SAMPLE_RATE: string;
};

const DSN = /^https:\/\/[0-9a-f]{16,64}@[A-Za-z0-9.-]+(:\d{1,5})?\/\d{1,20}$/;
const NAME = /^[A-Za-z0-9._-]{1,64}$/;
const RELEASE = /^[A-Za-z0-9._@+-]{1,128}$/;
// Tracing is off unless a rate above 0 is set (S7.2), as for the API and workers.
const DEFAULT_TRACES_SAMPLE_RATE = "0";

// The keys the web build takes from the file; every other key in it is ignored.
type FileKey = "INTAKE_SENTRY_DSN_WEB" | "INTAKE_SENTRY_TRACES_SAMPLE_RATE";

/** One key's value from a `KEY=value` file's text (comments and other keys ignored). */
export function valueFromFile(text: string | null, key: FileKey): string | undefined {
  if (text === null) return undefined;
  let found: string | undefined;
  for (const line of text.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (trimmed === "" || trimmed.startsWith("#")) continue;
    const at = trimmed.indexOf("=");
    if (at < 0) continue;
    if (trimmed.slice(0, at).trim() === key) {
      found = trimmed.slice(at + 1).trim().replace(/^(["'])(.*)\1$/, "$2");
    }
  }
  return found;
}

/** `INTAKE_SENTRY_DSN_WEB` from a `KEY=value` file's text (comments and other keys ignored). */
export function webDsnFromFile(text: string | null): string | undefined {
  return valueFromFile(text, "INTAKE_SENTRY_DSN_WEB");
}

function rate(value: string | undefined): string {
  if (value === undefined || value.trim() === "") return DEFAULT_TRACES_SAMPLE_RATE;
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || parsed < 0 || parsed > 1) {
    throw new Error("INTAKE_SENTRY_TRACES_SAMPLE_RATE must be a number from 0 to 1");
  }
  return String(parsed);
}

function named(value: string | undefined, pattern: RegExp, fallback: string, name: string) {
  if (value === undefined || value === "") return fallback;
  if (!pattern.test(value)) throw new Error(`${name} has characters it may not have`);
  return value;
}

/** What the bundles get. `env` is `process.env`; `fileText` the DSN file's text, or null. */
export function sentryPublicEnv(
  env: Readonly<Record<string, string | undefined>>,
  fileText: string | null,
): SentryPublicEnv {
  const raw = (env.INTAKE_SENTRY_DSN_WEB ?? webDsnFromFile(fileText) ?? "").trim();
  // A typo must not turn reporting off unnoticed (the API refuses a bad DSN at start too). The
  // message leaves the value out.
  if (raw !== "" && !DSN.test(raw)) throw new Error("INTAKE_SENTRY_DSN_WEB is not a Sentry DSN");
  return {
    NEXT_PUBLIC_INTAKE_SENTRY_DSN: raw,
    NEXT_PUBLIC_INTAKE_ENVIRONMENT: named(
      env.INTAKE_ENVIRONMENT,
      NAME,
      "local",
      "INTAKE_ENVIRONMENT",
    ),
    NEXT_PUBLIC_INTAKE_RELEASE: named(env.INTAKE_RELEASE, RELEASE, "unknown", "INTAKE_RELEASE"),
    // The same variable as the API's, the real environment over the file.
    NEXT_PUBLIC_INTAKE_SENTRY_TRACES_SAMPLE_RATE: rate(
      env.INTAKE_SENTRY_TRACES_SAMPLE_RATE ??
        valueFromFile(fileText, "INTAKE_SENTRY_TRACES_SAMPLE_RATE"),
    ),
  };
}
