#!/usr/bin/env node
/**
 * Tests for the web app's one setting, the API base URL (src/lib/config.ts `parseApiUrl`;
 * follow-up 49). They import the real TypeScript module (Node strips the types). The module also
 * reads `INTAKE_API_URL` when it loads, so the variable is cleared first and the import is
 * dynamic.
 *
 * Usage: node --test scripts/config.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

delete process.env.INTAKE_API_URL;
const { config, parseApiUrl } = await import("../src/lib/config.ts");

describe("parseApiUrl", () => {
  test("unset or blank means the loopback default", () => {
    for (const raw of [undefined, "", "   "]) {
      assert.equal(parseApiUrl(raw), "http://127.0.0.1:8000");
    }
    assert.equal(config.apiUrl, "http://127.0.0.1:8000");
  });

  test("a base URL loses its trailing slashes and surrounding spaces", () => {
    assert.equal(parseApiUrl(" http://api:8000/ "), "http://api:8000");
    assert.equal(parseApiUrl("https://api.example.test/base//"), "https://api.example.test/base");
    assert.equal(parseApiUrl("http://[::1]:8000"), "http://[::1]:8000");
  });

  test("refuses what is not a URL", () => {
    assert.throws(() => parseApiUrl("not a url"), /INTAKE_API_URL is not a valid URL/);
    assert.throws(() => parseApiUrl("127.0.0.1:8000/x y"), /INTAKE_API_URL/);
  });

  test("refuses a scheme other than http(s)", () => {
    for (const raw of ["ftp://api:21", "file:///etc/passwd", "javascript:alert(1)"]) {
      assert.throws(() => parseApiUrl(raw), /must be an http\(s\) URL/, raw);
    }
  });

  test("refuses credentials in the URL", () => {
    assert.throws(() => parseApiUrl("http://user:pass@api:8000"), /must not carry credentials/);
    assert.throws(() => parseApiUrl("http://user@api:8000"), /must not carry credentials/);
  });

  test("refuses a query string or fragment", () => {
    assert.throws(() => parseApiUrl("http://api:8000/?k=v"), /query string or fragment/);
    assert.throws(() => parseApiUrl("http://api:8000/#top"), /query string or fragment/);
  });
});
