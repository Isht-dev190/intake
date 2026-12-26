/**
 * Sentry options shared by the browser (`src/instrumentation-client.ts`) and the server
 * (`src/instrumentation.ts`): S7.1, D24, runbook docs/runbooks/sentry.md. The values come from
 * `next.config.ts` (`lib/sentry-env.ts`), inlined at build; no DSN and `sentryOptions` is null,
 * so `Sentry.init` is never called.
 *
 * Errors and tracing only: no Session Replay, no user feedback, no logs, no breadcrumbs, no
 * user or IP address, no trace headers on outgoing requests. Every event and span goes through
 * `lib/sentry-scrub.ts`; a scrubber that fails sends nothing.
 */
import type * as Sentry from "@sentry/nextjs";

import { failClosed, NOT_SENT, scrubEvent, scrubSpan } from "@/lib/sentry-scrub";

type InitOptions = NonNullable<Parameters<typeof Sentry.init>[0]>;

export type SentryService = "web-browser" | "web-server";

// What the SDK collects by itself: as little as it allows (the scrubber enforces it again).
const DATA_COLLECTION = {
  userInfo: false,
  cookies: false,
  httpHeaders: {
    request: { allow: ["accept", "content-type", "content-length"] },
    response: false,
  },
  httpBodies: [],
  urlQueryParams: false,
  graphQL: { document: false, variables: false },
  genAI: { inputs: false, outputs: false },
  mcp: { inputs: false, outputs: false },
  databaseQueryData: false,
  queues: false,
  stackFrameVariables: false,
  frameContextLines: 5,
} satisfies Sentry.ExhaustiveDataCollection;

// First value, not measured: error events one page load or server process sends in an hour, at
// most (the Developer plan allows 5,000 a month across all three projects' errors).
const MAX_EVENTS_PER_HOUR = 50;

let hour = -1;
let sent = 0;

function withinBudget(now: number = Date.now()): boolean {
  const current = Math.floor(now / 3_600_000);
  if (current !== hour) {
    hour = current;
    sent = 0;
  }
  if (sent >= MAX_EVENTS_PER_HOUR) return false;
  sent += 1;
  return true;
}

// Integrations the browser SDK may add by default that would record what a person did or saw.
const UNWANTED = /replay|feedback|breadcrumbs|httpcontext/i;

export function sentryOptions(service: SentryService): InitOptions | null {
  // Literal `process.env.NAME` reads: Next.js inlines them at build (`next.config.ts` `env`).
  const dsn = process.env.NEXT_PUBLIC_INTAKE_SENTRY_DSN;
  if (!dsn) return null;
  return {
    dsn,
    environment: process.env.NEXT_PUBLIC_INTAKE_ENVIRONMENT || "local",
    release: process.env.NEXT_PUBLIC_INTAKE_RELEASE || "unknown",
    tracesSampleRate: Number(process.env.NEXT_PUBLIC_INTAKE_SENTRY_TRACES_SAMPLE_RATE || "0.1"),
    tracePropagationTargets: [],
    dataCollection: DATA_COLLECTION,
    maxBreadcrumbs: 0,
    beforeBreadcrumb: () => null,
    integrations: (defaults) => defaults.filter((integration) => !UNWANTED.test(integration.name)),
    initialScope: { tags: { service } },
    beforeSend: (event) => {
      const clean = failClosed(scrubEvent<typeof event>, () => null)(event);
      return clean !== null && withinBudget() ? clean : null;
    },
    // The SDK can't drop a span: one whose scrubbing fails is cut to a bare name.
    beforeSendSpan: (span) => {
      const bare = { ...span, name: NOT_SENT, attributes: {} };
      return failClosed(scrubSpan<typeof span>, () => bare)(span) ?? bare;
    },
  };
}
