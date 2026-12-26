import { readFileSync } from "node:fs";
import { join } from "node:path";

import type { NextConfig } from "next";

import { sentryPublicEnv } from "./src/lib/sentry-env";

const turbopack: NextConfig["turbopack"] = {
  rules: {
    "*.css": {
      loaders: ["@tailwindcss/turbopack"],
      as: "*.css",
    },
  },
};

/**
 * Sentry for the app (S7.1; runbook docs/runbooks/sentry.md): the web DSN from the real
 * environment, else from the gitignored `infra/local/sentry.env` if it exists, passed to the
 * bundles with the environment, release and trace rate. Only these four values; no DSN and the
 * app sets up no Sentry and ships no browser SDK. The showcase gets none of it.
 */
function sentryDsnFile(): string | null {
  try {
    return readFileSync(join(process.cwd(), "..", "..", "infra", "local", "sentry.env"), "utf8");
  } catch {
    return null;
  }
}

/** The app: a Next.js server that reads the Intake API on every request. */
const appConfig = (): NextConfig => {
  const env = sentryPublicEnv(process.env, sentryDsnFile());
  return {
    cacheComponents: true,
    partialPrefetching: true,
    turbopack,
    env,
    // The browser SDK only in a build that has a DSN (src/lib/sentry-client.ts).
    instrumentationClientInject: env.NEXT_PUBLIC_INTAKE_SENTRY_DSN
      ? ["./src/lib/sentry-client.ts"]
      : [],
  };
};

/**
 * The showcase (S8.1; ADR 0003): a static export built from a recorded snapshot, set by
 * `INTAKE_RECORDED_SNAPSHOT` (scripts/build-showcase.mjs sets it; `pnpm build:showcase`).
 *
 * Only route files named `*.showcase.tsx` are routes in this build, so the app's own routes,
 * its proxy (sign-in gate), instrumentation and Server Actions are not part of it: a static
 * export has none of them. The showcase routes share the app's components and tokens.
 * Cache Components and Partial Prefetching aren't supported with `output: "export"` yet.
 * `trailingSlash` writes `documents/index.html`, which any static host serves for /documents/.
 *
 * Next.js generates page route types only for files named `page.tsx`, so this build has none:
 * tsconfig.showcase.json leaves the app's route files out of its type check (they use
 * `PageProps`), and showcase pages type their props by hand. `pnpm typecheck` still checks
 * every file, showcase ones included, against the app's route types.
 */
const showcaseConfig: NextConfig = {
  output: "export",
  pageExtensions: ["showcase.tsx", "showcase.ts"],
  trailingSlash: true,
  images: { unoptimized: true },
  typescript: { tsconfigPath: "tsconfig.showcase.json" },
  turbopack,
};

const snapshot = process.env.INTAKE_RECORDED_SNAPSHOT;

export default snapshot !== undefined && snapshot !== "" ? showcaseConfig : appConfig();
