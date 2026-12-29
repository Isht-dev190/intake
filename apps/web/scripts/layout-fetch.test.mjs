#!/usr/bin/env node
/**
 * Tests for the server side of the layout fetch (follow-up 542; src/app/review/page-images-api.ts
 * `fetchLayout`): the ETag the browser holds is sent as If-None-Match only when the API could
 * have sent it, a 304 is `notModified`, a 200 comes back with its ETag, and a 429 says how long
 * to wait. They import the real TypeScript module (Node strips the types); `@/lib/auth` and
 * `@/lib/config` are fakes and `fetch` is stubbed, so no API or network is involved.
 *
 * Usage: node --test scripts/layout-fetch.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { dirname, join } from "node:path";
import { beforeEach, describe, test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const SRC = pathToFileURL(join(ROOT, "src") + "/").href;

const FAKES = {
  "@/lib/auth": `export async function sessionHeaders() { return { authorization: "Bearer t" }; }`,
  "@/lib/config": `export const config = { apiUrl: "http://api.test" };`,
};

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier in FAKES) {
      const source = encodeURIComponent(FAKES[specifier]);
      return { url: `data:text/javascript,${source}`, format: "module", shortCircuit: true };
    }
    if (specifier.startsWith("@/")) {
      return { ...nextResolve(`${SRC}${specifier.slice(2)}.ts`, context), format: "module-typescript" };
    }
    const resolved = nextResolve(specifier, context);
    return resolved.url.startsWith(SRC) && resolved.url.endsWith(".ts")
      ? { ...resolved, format: "module-typescript" }
      : resolved;
  },
});

const DOC = "0000000a-0000-4000-8000-00000000000a";
const ETAG = `"layout-v1-2-${"b".repeat(64)}"`;
const BODY = {
  document_id: DOC,
  generation: 2,
  pages: [{ page: 1, width: 10, height: 10, lines: [{ text: "TOTAL 4.50", bbox: [0, 0, 5, 1] }] }],
};

let calls = [];
let answer = async () => new Response(null, { status: 204 });
globalThis.fetch = async (url, init = {}) => {
  calls.push({ url: String(url), headers: init.headers ?? {} });
  return answer();
};

const { fetchLayout } = await import(`${SRC}app/review/page-images-api.ts`);

beforeEach(() => {
  calls = [];
});

describe("fetchLayout", () => {
  test("without an ETag held, sends none; a 200 comes back with the API's ETag", async () => {
    answer = async () =>
      new Response(JSON.stringify(BODY), {
        status: 200,
        headers: { "content-type": "application/json", etag: ETAG },
      });
    const out = await fetchLayout(DOC, 2, null);
    assert.equal(out.ok, true);
    assert.equal(out.etag, ETAG);
    assert.equal(out.data.pages[0].lines[0].text, "TOTAL 4.50");
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, `http://api.test/documents/${DOC}/layout?generation=2`);
    assert.equal(calls[0].headers["if-none-match"], undefined);
    assert.equal(calls[0].headers.authorization, "Bearer t");
  });

  test("the ETag held is sent, and a 304 is notModified", async () => {
    answer = async () => new Response(null, { status: 304, headers: { etag: ETAG } });
    assert.deepEqual(await fetchLayout(DOC, 2, ETAG), { ok: true, notModified: true });
    assert.equal(calls[0].headers["if-none-match"], ETAG);
  });

  test("an ETag the API couldn't have sent is not forwarded (negative)", async () => {
    answer = async () => new Response(null, { status: 304 });
    for (const bad of [`"x"`, `${ETAG}\r\nx-evil: 1`, `${ETAG}, *`, "*"]) {
      calls = [];
      const out = await fetchLayout(DOC, 2, bad);
      assert.equal(calls[0].headers["if-none-match"], undefined, bad);
      // A 304 to a request without an ETag is unexpected, never a cached layout.
      assert.equal(out.ok, false, bad);
    }
  });

  test("a 200 without a usable ETag is shown without one", async () => {
    answer = async () =>
      new Response(JSON.stringify(BODY), { status: 200, headers: { etag: `W/${ETAG}` } });
    const out = await fetchLayout(DOC, 2, null);
    assert.equal(out.ok, true);
    assert.equal(out.etag, null);
  });

  test("a 429 says how long to wait", async () => {
    answer = async () => new Response("{}", { status: 429, headers: { "retry-after": "17" } });
    const out = await fetchLayout(DOC, 2, ETAG);
    assert.equal(out.ok, false);
    assert.equal(out.absent, false);
    assert.match(out.message, /read limit.*17 s/);
    answer = async () => new Response("{}", { status: 429, headers: { "retry-after": "soon" } });
    assert.match((await fetchLayout(DOC, 2, null)).message, /read limit.*shortly/);
  });

  test("a 404 and a 409 stay absent", async () => {
    for (const status of [404, 409]) {
      answer = async () => new Response("{}", { status });
      const out = await fetchLayout(DOC, 2, ETAG);
      assert.equal(out.ok, false);
      assert.equal(out.absent, true, String(status));
    }
  });
});
