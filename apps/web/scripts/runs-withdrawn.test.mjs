#!/usr/bin/env node
/**
 * Tests for showing withdrawn eval results on /runs (follow-up 204): the URL state and the read
 * in `src/lib/runs.ts` (`withdrawn=1`, `withdrawnHref`, `include_withdrawn=true`). They import the
 * real TypeScript module and replace only what needs a Next.js request, as
 * scripts/documents.test.mjs does: `next/headers` and `next/navigation` are fakes,
 * `connection()` is a no-op and `fetch` is stubbed, so no API or network is involved. The
 * words and marks for a withdrawn result are tested in scripts/eval-results.test.mjs.
 *
 * Usage: node --test scripts/runs-withdrawn.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks, stripTypeScriptTypes } from "node:module";
import { dirname, join } from "node:path";
import { beforeEach, describe, test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import ts from "typescript";

import { listenOnLoopbackForTheFile } from "./listening.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const SRC = pathToFileURL(join(ROOT, "src") + "/").href;

const FAKES = {
  "next/headers": `
    export async function cookies() { return globalThis.__intakeRunsFake.cookies; }
    export async function headers() { return globalThis.__intakeRunsFake.headers; }`,
  "next/navigation": `
    export function redirect(url) {
      const error = new Error("NEXT_REDIRECT");
      error.redirectTo = url;
      throw error;
    }
    // Next.js's own rethrows its control-flow errors (a redirect among them) and nothing else.
    export function unstable_rethrow(error) {
      if (error instanceof Error && error.message === "NEXT_REDIRECT") throw error;
    }`,
  "next/server": `export async function connection() {}`,
};

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier in FAKES) {
      const source = encodeURIComponent(FAKES[specifier]);
      return { url: `data:text/javascript,${source}`, format: "module", shortCircuit: true };
    }
    let resolved;
    if (specifier.startsWith("@/")) {
      resolved = nextResolve(`${SRC}${specifier.slice(2)}.ts`, context);
    } else if (
      (context.parentURL?.startsWith(SRC) ?? false) &&
      specifier.startsWith(".") &&
      !/\.[a-z]+$/.test(specifier)
    ) {
      resolved = nextResolve(`${specifier}.ts`, context);
    } else {
      resolved = nextResolve(specifier, context);
    }
    return resolved.url.startsWith(SRC) && resolved.url.endsWith(".ts")
      ? { ...resolved, format: "module-typescript" }
      : resolved;
  },
  load(url, context, nextLoad) {
    if (!(url.startsWith(SRC) && url.endsWith(".ts"))) return nextLoad(url, context);
    const source = readFileSync(fileURLToPath(url), "utf8");
    try {
      return { format: "module", source: stripTypeScriptTypes(source), shortCircuit: true };
    } catch (error) {
      if (error?.code !== "ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX") throw error;
    }
    // lib/api.ts's parameter property needs code generated: compile it instead.
    const { outputText } = ts.transpileModule(source, {
      fileName: fileURLToPath(url),
      compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
    });
    return { format: "module", source: outputText, shortCircuit: true };
  },
});

const fake = { calls: [], answer: null };

globalThis.__intakeRunsFake = {
  cookies: { get: () => undefined },
  headers: { get: (name) => (name === "host" ? "localhost:3000" : null) },
};

globalThis.fetch = async (url, init = {}) => {
  fake.calls.push({ url: new URL(String(url)), method: init.method ?? "GET" });
  return fake.answer();
};

const page = (body) => async () =>
  new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });

const runs = await import(`${SRC}lib/runs.ts`);

// The dev-tenant fallback needs this process to listen on loopback only, as `pnpm dev` does
// (src/lib/bind.ts, follow-up 131).
listenOnLoopbackForTheFile();

// A cursor shape the URL parser accepts (base64url); not one the API ever issued.
const CURSOR = "MjAyNi0xMi0yOVQwMDowMDowMF8w";

beforeEach(() => {
  fake.calls = [];
  fake.answer = page({ items: [], next_before: null });
  delete process.env.INTAKE_WEB_REQUIRE_SIGN_IN;
});

describe("parseRunsQuery: withdrawn", () => {
  test("hidden by default; `withdrawn=1` shows them", () => {
    assert.equal(runs.parseRunsQuery({}).withdrawn, false);
    assert.equal(runs.parseRunsQuery({ withdrawn: "1" }).withdrawn, true);
  });

  test("anything but `1` leaves them hidden (negative)", () => {
    for (const value of ["true", "0", "", "yes", ["1", "1"], undefined]) {
      assert.equal(runs.parseRunsQuery({ withdrawn: value }).withdrawn, false, String(value));
    }
  });
});

describe("listEvalResults", () => {
  test("asks for withdrawn results only when the view shows them", async () => {
    await runs.listEvalResults(runs.parseRunsQuery({ withdrawn: "1" }));
    await runs.listEvalResults(runs.parseRunsQuery({}));
    assert.equal(fake.calls.length, 2);
    const [shown, hidden] = fake.calls.map((c) => c.url);
    assert.equal(shown.pathname, "/runs/evals");
    assert.equal(shown.searchParams.get("include_withdrawn"), "true");
    assert.equal(hidden.pathname, "/runs/evals");
    assert.equal(hidden.searchParams.has("include_withdrawn"), false);
  });

  test("a junk value never reaches the API (negative)", async () => {
    await runs.listEvalResults(runs.parseRunsQuery({ withdrawn: "true&include_withdrawn=true" }));
    assert.equal(fake.calls[0].url.searchParams.has("include_withdrawn"), false);
  });

  test("the withdrawn pair comes back as the API sent it", async () => {
    const item = { id: "r1", withdrawn_at: "2026-12-30T09:00:00Z", withdrawn_reason: "test reason" };
    fake.answer = page({ items: [item], next_before: null });
    const body = await runs.listEvalResults(runs.parseRunsQuery({ withdrawn: "1" }));
    assert.deepEqual(body.items, [item]);
  });
});

describe("withdrawnHref", () => {
  test("switching goes to the newest eval page and keeps the run tables' pages and filters", () => {
    const query = runs.parseRunsQuery({
      hours: "168",
      stage: "parse",
      before: CURSOR,
      ebefore: CURSOR,
      etrail: "first",
    });
    const shown = new URL(runs.withdrawnHref(query, true), "http://x");
    assert.equal(shown.pathname, "/runs");
    assert.equal(shown.searchParams.get("withdrawn"), "1");
    assert.equal(shown.searchParams.get("hours"), "168");
    assert.equal(shown.searchParams.get("stage"), "parse");
    assert.equal(shown.searchParams.get("before"), CURSOR);
    assert.equal(shown.searchParams.has("ebefore"), false);
    assert.equal(shown.searchParams.has("etrail"), false);
  });

  test("hiding drops the parameter; the plain view is /runs", () => {
    const query = runs.parseRunsQuery({ withdrawn: "1" });
    assert.equal(runs.withdrawnHref(query, false), "/runs");
  });

  test("paging and filtering keep the withdrawn view", () => {
    const query = runs.parseRunsQuery({ withdrawn: "1" });
    for (const href of [
      runs.olderHref(query, "evals", CURSOR),
      runs.olderHref(query, "stages", CURSOR),
      runs.filterHref(query, { stage: "extract" }),
      runs.newestHref(query, "evals"),
    ]) {
      assert.equal(new URL(href, "http://x").searchParams.get("withdrawn"), "1", href);
    }
  });
});
