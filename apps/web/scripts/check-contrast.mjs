#!/usr/bin/env node
/**
 * WCAG 2.2 contrast check for the colour tokens in src/app/globals.css (CLAUDE.md §9).
 *
 * Reads every `--name: light-dark(<light>, <dark>)` token, computes the contrast ratio of each
 * text/background pair and each UI-component pair the components use, in light and in dark,
 * and exits 1 if any pair is below its WCAG AA minimum:
 *   - text: 4.5:1 (1.4.3). Every text token is also used at small sizes, so the large-text
 *     minimum (3:1) is never relied on.
 *   - UI components and focus indicators: 3:1 against each colour next to them (1.4.11).
 *
 * It also scans src/ for `text-<token>` and `bg-<token>` utilities, so a new colour used as
 * text or as a background fails here until its pairs are listed below.
 *
 * Every `light-dark(` in `:root` must parse as a token, so a token the pattern misses fails
 * here instead of dropping out of the check.
 *
 * Usage: node scripts/check-contrast.mjs [--verbose] [path/to/tokens.css]
 * (the path defaults to src/app/globals.css; another file is for testing the check itself:
 * scripts/check-contrast.test.mjs, run by `pnpm lint`).
 */
import { readFileSync, readdirSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const CSS = process.argv.slice(2).find((a) => !a.startsWith("--")) ?? join(ROOT, "src", "app", "globals.css");
const SRC = join(ROOT, "src");

const TEXT_MIN = 4.5;
const UI_MIN = 3;

/** Text colours, each checked on every surface text sits on. */
const TEXT = ["foreground", "muted", "ok", "warn", "danger"];
/** Surfaces text sits on: the page, panels and tables, the active row or option. */
const SURFACES = ["background", "surface", "selected"];
/** Other text pairs: [text, background, why]. */
const EXTRA_TEXT = [["background", "foreground", "primary button label on its fill"]];
/** UI-component pairs: [colour, next to, why]. */
const UI = [
  ...SURFACES.map((bg) => ["focus", bg, "focus ring (it sits on the parent surface)"]),
  ["control-border", "background", "input and select outline"],
  ["control-border", "surface", "input and select outline"],
];
/** Files that use `bg-<token>` only as colour swatches, never behind text. */
const SWATCH_ONLY = new Set([join("app", "design", "page.tsx")]);

function parseColour(value) {
  const v = value.trim();
  let m = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(v);
  if (m) {
    const hex = m[1].length === 3 ? [...m[1]].map((c) => c + c).join("") : m[1];
    return { r: parseInt(hex.slice(0, 2), 16), g: parseInt(hex.slice(2, 4), 16), b: parseInt(hex.slice(4, 6), 16), a: 1 };
  }
  m = /^rgba?\(\s*(\d+)[\s,]+(\d+)[\s,]+(\d+)\s*(?:[/,]\s*([\d.]+)\s*)?\)$/i.exec(v);
  if (m) return { r: +m[1], g: +m[2], b: +m[3], a: m[4] === undefined ? 1 : +m[4] };
  return null;
}

/** Tokens as { name: { light, dark } }, from `:root` in globals.css. */
function readTokens() {
  const css = readFileSync(CSS, "utf8");
  const root = /:root\s*\{([\s\S]*?)\n\}/.exec(css);
  if (!root) throw new Error(`no :root block in ${CSS}`);
  const tokens = {};
  for (const m of root[1].matchAll(/--([a-z-]+):\s*light-dark\(\s*([^,]+?)\s*,\s*(.+?)\s*\);/g)) {
    const [, name, light, dark] = m;
    tokens[name] = { light: parseColour(light), dark: parseColour(dark), raw: { light, dark } };
  }
  const written = root[1].match(/light-dark\(/g)?.length ?? 0;
  return { tokens, written };
}

function channel(c) {
  const s = c / 255;
  return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
}

function luminance({ r, g, b }) {
  return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
}

/** A translucent colour composited over an opaque one. */
function over(top, bottom) {
  const mix = (t, b) => Math.round(t * top.a + b * (1 - top.a));
  return { r: mix(top.r, bottom.r), g: mix(top.g, bottom.g), b: mix(top.b, bottom.b), a: 1 };
}

function ratio(fg, bg) {
  const a = luminance(fg);
  const b = luminance(bg);
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
}

function* files(dir) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) yield* files(path);
    else if (/\.(tsx?|mjs)$/.test(entry.name)) yield path;
  }
}

/** Colour tokens the source uses as text or as a background, with where. */
function usedTokens(colourNames) {
  const used = { text: new Map(), bg: new Map() };
  const pattern = /(?<![\w-])(?:[a-z0-9-]+:)*(text|bg)-([a-z]+(?:-[a-z]+)*)(?![\w-])/g;
  for (const path of files(SRC)) {
    const rel = relative(SRC, path);
    const source = readFileSync(path, "utf8");
    for (const m of source.matchAll(pattern)) {
      const [, kind, name] = m;
      if (!colourNames.has(name)) continue;
      if (kind === "bg" && SWATCH_ONLY.has(rel)) continue;
      const where = used[kind].get(name) ?? new Set();
      where.add(rel);
      used[kind].set(name, where);
    }
  }
  return used;
}

const verbose = process.argv.includes("--verbose");
const { tokens, written } = readTokens();
const failures = [];
const rows = [];

const parsed = Object.keys(tokens).length;
if (parsed === 0 || parsed < written) {
  failures.push(`${written} light-dark() value(s) in :root, only ${parsed} parsed as tokens`);
}

for (const [name, token] of Object.entries(tokens)) {
  if (!token.light || !token.dark) {
    failures.push(`--${name}: can't parse "${token.raw.light}" / "${token.raw.dark}"`);
  }
}

const textPairs = [
  ...TEXT.flatMap((fg) => SURFACES.map((bg) => [fg, bg, "text"])),
  ...EXTRA_TEXT.map(([fg, bg, why]) => [fg, bg, why]),
];
const pairs = [
  ...textPairs.map(([fg, bg, why]) => ({ fg, bg, why, min: TEXT_MIN })),
  ...UI.map(([fg, bg, why]) => ({ fg, bg, why, min: UI_MIN })),
];

for (const theme of ["light", "dark"]) {
  for (const { fg, bg, why, min } of pairs) {
    const top = tokens[fg]?.[theme];
    const bottom = tokens[bg]?.[theme];
    if (!top || !bottom) {
      failures.push(`${theme}: --${fg} on --${bg}: token missing from :root`);
      continue;
    }
    const value = ratio(over(top, bottom), bottom);
    const ok = value >= min;
    rows.push({ theme, fg, bg, value, min, ok, why });
    if (!ok) {
      failures.push(
        `${theme}: --${fg} (${tokens[fg].raw[theme]}) on --${bg} (${tokens[bg].raw[theme]}) is ${value.toFixed(2)}:1, needs ${min}:1 (${why})`,
      );
    }
  }
}

// Coverage: every colour used as text or as a background must be in a checked pair.
const names = new Set(Object.keys(tokens));
const used = usedTokens(names);
const checkedText = new Set(textPairs.map(([fg]) => fg));
const checkedBg = new Set(textPairs.map(([, bg]) => bg));
for (const [name, where] of used.text) {
  if (!checkedText.has(name)) {
    failures.push(`text-${name} is used (${[...where].join(", ")}) but no pair checks it`);
  }
}
for (const [name, where] of used.bg) {
  if (!checkedBg.has(name)) {
    failures.push(`bg-${name} is used (${[...where].join(", ")}) but no pair checks text on it`);
  }
}

if (verbose) {
  for (const r of rows) {
    console.log(
      `${r.ok ? "ok  " : "FAIL"} ${r.theme.padEnd(5)} --${r.fg} on --${r.bg}: ${r.value.toFixed(2)}:1 (min ${r.min}:1, ${r.why})`,
    );
  }
}

if (failures.length > 0) {
  console.error(`contrast: ${failures.length} failure(s)`);
  for (const f of failures) console.error(`  ${f}`);
  process.exit(1);
}
const lowest = rows.reduce((low, r) => (r.value / r.min < low.value / low.min ? r : low));
console.log(
  `contrast: ${rows.length} pairs pass WCAG AA in light and dark (closest: ${lowest.theme} --${lowest.fg} on --${lowest.bg}, ${lowest.value.toFixed(2)}:1 against ${lowest.min}:1)`,
);
