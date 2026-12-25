import type { NextConfig } from "next";

const turbopack: NextConfig["turbopack"] = {
  rules: {
    "*.css": {
      loaders: ["@tailwindcss/turbopack"],
      as: "*.css",
    },
  },
};

/** The app: a Next.js server that reads the Intake API on every request. */
const appConfig: NextConfig = {
  cacheComponents: true,
  partialPrefetching: true,
  turbopack,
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

export default snapshot !== undefined && snapshot !== "" ? showcaseConfig : appConfig;
