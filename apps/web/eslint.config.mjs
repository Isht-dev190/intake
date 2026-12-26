import { defineConfig, globalIgnores } from "eslint/config";
import nextVitals from "eslint-config-next/core-web-vitals";
import nextTs from "eslint-config-next/typescript";

const eslintConfig = defineConfig([
  ...nextVitals,
  ...nextTs,
  // Document data is rendered as text only (threat model §3.9): no raw HTML anywhere, except
  // the static theme script in the root layouts (the app's and the showcase's), which is a
  // constant and carries no data.
  { rules: { "react/no-danger": "error" } },
  {
    files: ["src/app/layout.tsx", "src/app/layout.showcase.tsx"],
    rules: { "react/no-danger": "off" },
  },
  // Override default ignores of eslint-config-next.
  globalIgnores([
    // Default ignores of eslint-config-next:
    ".next/**",
    "out/**",
    "build/**",
    "next-env.d.ts",
  ]),
]);

export default eslintConfig;
