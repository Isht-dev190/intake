#!/usr/bin/env node
/**
 * Tests for the web server's dev-tenant guard and sign-out order (src/lib/auth.ts, src/proxy.ts,
 * src/lib/auth-cookie.ts). They import the real TypeScript modules (Node strips the types) and
 * replace only what needs a Next.js request: `next/headers` and `next/navigation` become fakes
 * driven by `fake` below, and `fetch` is stubbed, so no API or network is involved.
 *
 * Usage: node --test scripts/auth.test.mjs (run by `pnpm lint`).
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { dirname, join } from "node:path";
import { beforeEach, describe, test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const SRC = pathToFileURL(join(ROOT, "src") + "/").href;

const FAKES = {
  "next/headers": `
    export async function cookies() { return globalThis.__intakeFake.cookies; }
    export async function headers() { return globalThis.__intakeFake.headers; }`,
  "next/navigation": `
    export function redirect(url) {
      const error = new Error("NEXT_REDIRECT");
      error.redirectTo = url;
      throw error;
    }`,
};

// The app's .ts files are ES modules (package.json has no "type"): say so, rather than letting
// Node guess and warn.
function typed(resolved) {
  return resolved.url.startsWith(SRC) && resolved.url.endsWith(".ts")
    ? { ...resolved, format: "module-typescript" }
    : resolved;
}

registerHooks({
  resolve(specifier, context, nextResolve) {
    return typed(resolveSpecifier(specifier, context, nextResolve));
  },
});

function resolveSpecifier(specifier, context, nextResolve) {
  if (specifier in FAKES) {
    const source = encodeURIComponent(FAKES[specifier]);
    return { url: `data:text/javascript,${source}`, format: "module", shortCircuit: true };
  }
  // Next.js ships `next/server` as CommonJS without an exports map: name the file.
  if (specifier === "next/server") return nextResolve("next/server.js", context);
  if (specifier.startsWith("@/")) {
    return nextResolve(`${SRC}${specifier.slice(2)}.ts`, context);
  }
  const fromSrc = context.parentURL?.startsWith(SRC) ?? false;
  if (fromSrc && specifier.startsWith(".") && !/\.[a-z]+$/.test(specifier)) {
    return nextResolve(`${specifier}.ts`, context);
  }
  return nextResolve(specifier, context);
}

const TOKEN = `ises_${"a".repeat(26)}_${"b".repeat(52)}`;

const fake = {
  cookieValue: undefined,
  deleted: [],
  host: null,
  calls: [],
  answer: async () => new Response(null, { status: 204 }),
};

globalThis.__intakeFake = {
  cookies: {
    get: (name) =>
      name === "intake_session" && fake.cookieValue !== undefined
        ? { name, value: fake.cookieValue }
        : undefined,
    delete: (name) => {
      fake.deleted.push({ name, afterCalls: fake.calls.length });
    },
    set: () => {
      throw new Error("not expected in these tests");
    },
  },
  headers: { get: (name) => (name === "host" ? fake.host : null) },
};

globalThis.fetch = async (url, init = {}) => {
  fake.calls.push({ url: String(url), method: init.method ?? "GET", headers: init.headers });
  return fake.answer();
};

const { sessionHeaders, signOut } = await import(`${SRC}lib/auth.ts`);
const { proxy } = await import(`${SRC}proxy.ts`);
const { isLocalHost, localHosts } = await import(`${SRC}lib/auth-cookie.ts`);
const { NextRequest } = await import("next/server.js");

beforeEach(() => {
  fake.cookieValue = undefined;
  fake.deleted = [];
  fake.host = null;
  fake.calls = [];
  fake.answer = async () => new Response(null, { status: 204 });
  delete process.env.INTAKE_WEB_REQUIRE_SIGN_IN;
  delete process.env.INTAKE_WEB_ALLOWED_HOSTS;
});

async function redirectOf(promise) {
  try {
    await promise;
  } catch (error) {
    if (error instanceof Error && error.message === "NEXT_REDIRECT") return error.redirectTo;
    throw error;
  }
  return null;
}

describe("isLocalHost", () => {
  test("accepts the loopback hostnames on any port", () => {
    for (const host of ["localhost:3000", "localhost", "127.0.0.1:3000", "[::1]:3000", "LOCALHOST:3000"]) {
      assert.equal(isLocalHost(host), true, host);
    }
  });

  test("refuses rebinding, LAN and malformed hosts", () => {
    for (const host of [
      "evil.example:3000",
      "localhost.evil.example:3000",
      "127.0.0.1.nip.io:3000",
      "192.168.1.20:3000",
      "100.64.0.7:3000",
      "localhost@evil.example",
      "localhost:3000:3000",
      "localhost:99999",
      "[::1",
      "",
      null,
      undefined,
    ]) {
      assert.equal(isLocalHost(host), false, String(host));
    }
  });

  test("INTAKE_WEB_ALLOWED_HOSTS replaces the default and rejects an entry with a port", () => {
    const allowed = localHosts("devbox, Localhost");
    assert.equal(isLocalHost("devbox:3000", allowed), true);
    assert.equal(isLocalHost("localhost:3000", allowed), true);
    assert.equal(isLocalHost("127.0.0.1:3000", allowed), false);
    assert.throws(() => localHosts("localhost:3000"), /without a port/);
    assert.throws(() => localHosts("evil.example/"), /without a port/);
  });
});

describe("sessionHeaders", () => {
  test("forwards a session token whatever the Host", async () => {
    fake.cookieValue = TOKEN;
    fake.host = "evil.example:3000";
    assert.deepEqual(await sessionHeaders(), { authorization: `Bearer ${TOKEN}` });
  });

  test("falls back to the dev tenant (no credential) only under a local Host", async () => {
    fake.host = "localhost:3000";
    assert.deepEqual(await sessionHeaders(), {});
  });

  test("a DNS-rebound or LAN Host without a session goes to /sign-in, not the dev tenant", async () => {
    for (const host of ["evil.example:3000", "192.168.1.20:3000", null]) {
      fake.host = host;
      assert.equal(await redirectOf(sessionHeaders()), "/sign-in", String(host));
    }
  });

  test("a cookie that isn't a token is never forwarded under a foreign Host", async () => {
    fake.cookieValue = "junk";
    fake.host = "evil.example:3000";
    assert.equal(await redirectOf(sessionHeaders()), "/sign-in");
  });

  test("sign-in required still redirects under a local Host", async () => {
    process.env.INTAKE_WEB_REQUIRE_SIGN_IN = "1";
    fake.host = "localhost:3000";
    assert.equal(await redirectOf(sessionHeaders()), "/sign-in");
  });
});

function request(path, { host, method = "GET", origin, cookie } = {}) {
  const headers = new Headers({ host });
  if (origin !== undefined) headers.set("origin", origin);
  if (cookie !== undefined) headers.set("cookie", `intake_session=${cookie}`);
  return new NextRequest(`http://${host}${path}`, { method, headers });
}

const passes = (response) => response.headers.get("x-middleware-next") === "1";

describe("proxy", () => {
  test("refuses a DNS-rebound page and its Server Action POST with 403", async () => {
    const page = proxy(request("/review", { host: "evil.example:3000" }));
    assert.equal(page.status, 403);
    assert.equal(passes(page), false);
    const action = proxy(
      request("/review", {
        host: "evil.example:3000",
        method: "POST",
        origin: "http://evil.example:3000",
      }),
    );
    assert.equal(action.status, 403);
  });

  test("refuses a LAN address without a session", () => {
    assert.equal(proxy(request("/documents", { host: "192.168.1.20:3000" })).status, 403);
  });

  test("passes a local Host, and a session token under any Host", () => {
    assert.equal(passes(proxy(request("/documents", { host: "localhost:3000" }))), true);
    assert.equal(passes(proxy(request("/documents", { host: "127.0.0.1:3000" }))), true);
    const signedIn = proxy(request("/documents", { host: "192.168.1.20:3000", cookie: TOKEN }));
    assert.equal(passes(signedIn), true);
  });

  test("with sign-in required, a request without a session is redirected", () => {
    process.env.INTAKE_WEB_REQUIRE_SIGN_IN = "1";
    const response = proxy(request("/documents", { host: "localhost:3000" }));
    assert.equal(response.status, 307);
    assert.equal(new URL(response.headers.get("location")).pathname, "/sign-in");
  });
});

describe("signOut", () => {
  test("revokes first, then deletes the cookie", async () => {
    fake.cookieValue = TOKEN;
    assert.equal(await signOut(), true);
    assert.equal(fake.calls.length, 1);
    assert.equal(fake.calls[0].method, "DELETE");
    assert.match(fake.calls[0].url, /\/auth\/session$/);
    assert.deepEqual(fake.deleted, [{ name: "intake_session", afterCalls: 1 }]);
  });

  test("a 401 (session already gone) also deletes the cookie", async () => {
    fake.cookieValue = TOKEN;
    fake.answer = async () => new Response(null, { status: 401 });
    assert.equal(await signOut(), true);
    assert.equal(fake.deleted.length, 1);
  });

  test("keeps the cookie when the API answers 503, so the person can retry", async () => {
    fake.cookieValue = TOKEN;
    fake.answer = async () => new Response(null, { status: 503 });
    assert.equal(await signOut(), false);
    assert.deepEqual(fake.deleted, []);
  });

  test("keeps the cookie when the API is unreachable", async () => {
    fake.cookieValue = TOKEN;
    fake.answer = async () => {
      throw new TypeError("fetch failed");
    };
    assert.equal(await signOut(), false);
    assert.deepEqual(fake.deleted, []);
  });

  test("with no token, clears the cookie without calling the API", async () => {
    fake.cookieValue = "junk";
    assert.equal(await signOut(), true);
    assert.equal(fake.calls.length, 0);
    assert.equal(fake.deleted.length, 1);
  });
});

test("package.json binds the dev and production servers to loopback", () => {
  const { scripts } = JSON.parse(readFileSync(join(ROOT, "package.json"), "utf8"));
  assert.match(scripts.dev, /^next dev -H 127\.0\.0\.1(\s|$)/);
  assert.match(scripts.start, /^next start -H 127\.0\.0\.1(\s|$)/);
});
