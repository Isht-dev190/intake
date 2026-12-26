#!/usr/bin/env node
/**
 * Negative tests for scripts/check-contrast.mjs: it must exit 1 on a failing pair, on a token
 * not written as light-dark(), and on a light-dark() token its pattern does not parse; and
 * exit 0 on the real tokens. Each case is the real src/app/globals.css with one change, written
 * to a temporary folder, so the cases follow the tokens as they change.
 *
 * Usage: node scripts/check-contrast.test.mjs (run by `pnpm lint`).
 */
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const CHECK = join(ROOT, "scripts", "check-contrast.mjs");
const REAL = readFileSync(join(ROOT, "src", "app", "globals.css"), "utf8");

/** [name, the token's declaration in globals.css, its replacement, expected error text] */
const CASES = [
  [
    "a text colour below 4.5:1",
    /--muted: light-dark\([^;]*\);/,
    "--muted: light-dark(#d6d3d1, #a8a29e);",
    "--muted (#d6d3d1) on --background",
  ],
  [
    "a token not written as light-dark()",
    /--danger: light-dark\([^;]*\);/,
    "--danger: #991b1b;",
    "--danger on --background: token missing from :root",
  ],
  [
    "a light-dark() token the pattern does not parse",
    /--warn: light-dark\(([^;]*)\);/,
    "--warn: light-dark($1) ;",
    "light-dark() value(s) in :root, only",
  ],
];

function run(css) {
  const dir = mkdtempSync(join(tmpdir(), "contrast-"));
  try {
    const path = join(dir, "tokens.css");
    writeFileSync(path, css, "utf8");
    return spawnSync(process.execPath, [CHECK, path], { encoding: "utf8" });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

const real = spawnSync(process.execPath, [CHECK], { encoding: "utf8" });
assert.equal(real.status, 0, `the real tokens must pass:\n${real.stderr}`);

for (const [name, pattern, replacement, expected] of CASES) {
  assert.match(REAL, pattern, `${name}: the token is no longer in globals.css; update this case`);
  const result = run(REAL.replace(pattern, replacement));
  assert.equal(result.status, 1, `${name}: expected exit 1, got ${result.status}\n${result.stdout}`);
  assert.ok(result.stderr.includes(expected), `${name}: expected "${expected}" in:\n${result.stderr}`);
}
console.log(`contrast check: ${CASES.length} failing token files refused, the real tokens pass`);
