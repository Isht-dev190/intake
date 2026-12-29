#!/usr/bin/env node
/**
 * Tests for the web server's dev-tenant guard and sign-out order (src/lib/auth.ts, src/proxy.ts,
 * src/lib/auth-cookie.ts), and that every API client forwards the session (follow-up 108). They
 * import the real TypeScript modules (Node strips the types) and replace only what needs a
 * Next.js request: `next/headers` and `next/navigation` become fakes driven by `fake` below,
 * `next/server`'s `connection()` is a no-op for the API clients (proxy.ts gets the real module),
 * and `fetch` is stubbed, so no API or network is involved.
 *
 * Usage: node --test scripts/auth.test.mjs (run by `pnpm lint`).
 */
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { registerHooks, stripTypeScriptTypes } from "node:module";
import { dirname, join } from "node:path";
import { beforeEach, describe, test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import ts from "typescript";

import { listenOnLoopbackForTheFile, whileListeningOn } from "./listening.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const SRC = pathToFileURL(join(ROOT, "src") + "/").href;
const PROXY = `${SRC}proxy.ts`;

const FAKES = {
  // The app's modules get lib/bind.ts with one change: a test may stand in a ProcessView for
  // this process (`globalThis.__intakeBind`), so only one test in the run opens a real listener
  // beyond loopback (follow-up 131; scripts/auth.test.mjs).
  "@/lib/bind": `
    import * as real from "${SRC}lib/bind.ts";
    export * from "${SRC}lib/bind.ts";
    export function loopbackBind(view) {
      return real.loopbackBind(view ?? globalThis.__intakeBind ?? real.processView());
    }`,
  "next/headers": `
    export async function cookies() { return globalThis.__intakeFake.cookies; }
    export async function headers() { return globalThis.__intakeFake.headers; }`,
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
  // `connection()` only marks a render as dynamic; outside a request the real one throws.
  "next/server#client": `export async function connection() {}`,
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
  load(url, context, nextLoad) {
    return url.startsWith(SRC) && url.endsWith(".ts") ? loadTyped(url) : nextLoad(url, context);
  },
});

// Node strips types but refuses TypeScript that needs code generated (lib/api.ts's parameter
// property `readonly status`): such a module is compiled with the project's TypeScript instead.
function loadTyped(url) {
  const source = readFileSync(fileURLToPath(url), "utf8");
  try {
    return { format: "module", source: stripTypeScriptTypes(source), shortCircuit: true };
  } catch (error) {
    if (error?.code !== "ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX") throw error;
  }
  const { outputText } = ts.transpileModule(source, {
    fileName: fileURLToPath(url),
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  });
  return { format: "module", source: outputText, shortCircuit: true };
}

function resolveSpecifier(specifier, context, nextResolve) {
  if (specifier in FAKES) {
    const source = encodeURIComponent(FAKES[specifier]);
    return { url: `data:text/javascript,${source}`, format: "module", shortCircuit: true };
  }
  // Next.js ships `next/server` as CommonJS without an exports map: name the file. The API
  // clients only call `connection()`, which needs a request: they get the fake.
  if (specifier === "next/server") {
    const parent = context.parentURL ?? "";
    if (parent.startsWith(SRC) && parent !== PROXY) {
      const source = encodeURIComponent(FAKES["next/server#client"]);
      return { url: `data:text/javascript,${source}`, format: "module", shortCircuit: true };
    }
    return nextResolve("next/server.js", context);
  }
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
const { proxy, config: proxyConfig } = await import(`${SRC}proxy.ts`);
const { devTenantAllowed, isLocalHost, localHosts } = await import(`${SRC}lib/auth-cookie.ts`);
const { isLoopbackAddress, loopbackBind, processView, switchyardMayBeOn } = await import(
  `${SRC}lib/bind.ts`
);
const WIDE_BIND = { listeners: [{ address: "0.0.0.0" }], children: [], argv: [], env: {} };

// This process listens on 127.0.0.1 throughout, as `pnpm dev` does (follow-up 131).
listenOnLoopbackForTheFile();
const { NextRequest } = await import("next/server.js");

beforeEach(() => {
  fake.cookieValue = undefined;
  fake.deleted = [];
  fake.host = null;
  fake.calls = [];
  fake.answer = async () => new Response(null, { status: 204 });
  delete process.env.INTAKE_WEB_REQUIRE_SIGN_IN;
  delete process.env.INTAKE_WEB_ALLOWED_HOSTS;
  delete globalThis.__intakeBind;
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

  test("a server listening beyond loopback sends a local Host to /sign-in (follow-up 131)", async () => {
    // Negative: a LAN or tailnet peer can send `Host: localhost` to `next dev -H 0.0.0.0`.
    fake.host = "localhost:3000";
    globalThis.__intakeBind = WIDE_BIND;
    assert.equal(await redirectOf(sessionHeaders()), "/sign-in");
    // A session still goes through: the API checks it.
    fake.cookieValue = TOKEN;
    assert.deepEqual(await sessionHeaders(), { authorization: `Bearer ${TOKEN}` });
    fake.cookieValue = undefined;
    delete globalThis.__intakeBind;
    assert.deepEqual(await sessionHeaders(), {}, "loopback only again: the dev tenant is back");
  });
});

describe("the loopback bind (lib/bind.ts, follow-up 131)", () => {
  const at = (address) => ({ address });
  const view = (listeners, more = {}) => ({ listeners, children: [], argv: [], env: {}, ...more });

  test("names loopback addresses only", () => {
    for (const address of ["127.0.0.1", "127.8.9.10", "::1", "::ffff:127.0.0.1", "0:0:0:0:0:0:0:1"]) {
      assert.equal(isLoopbackAddress(address), true, address);
    }
    for (const address of ["0.0.0.0", "::", "192.168.1.20", "100.64.0.7", "128.0.0.1", "127.0.0.256", "::ffff:10.0.0.1", "localhost", ""]) {
      assert.equal(isLoopbackAddress(address), false, address);
    }
  });

  test("is loopback only when every TCP listener is, and there is one", () => {
    assert.equal(loopbackBind(view([at("127.0.0.1")])), true);
    assert.equal(loopbackBind(view([at("127.0.0.1"), at("::1")])), true);
    // A pipe or Unix socket is local and doesn't count either way.
    assert.equal(loopbackBind(view(["\\\\.\\pipe\\next", at("127.0.0.1")])), true);
    // Negative: any wider listener, no TCP listener, or no answer from Node.
    assert.equal(loopbackBind(view([at("0.0.0.0")])), false);
    assert.equal(loopbackBind(view([at("::")])), false);
    assert.equal(loopbackBind(view([at("127.0.0.1"), at("0.0.0.0")])), false);
    assert.equal(loopbackBind(view([at("100.64.0.7")])), false);
    assert.equal(loopbackBind(view([])), false);
    assert.equal(loopbackBind(view(["/tmp/next.sock"])), false);
    assert.equal(loopbackBind(view(null)), false);
  });

  test("Switchyard's front listener can't be read, so whenever it may be on the answer is no (negative)", () => {
    const loopback = [at("127.0.0.1")];
    // `next start --experimental-new-server` (Next.js 16.5.3 cli/next-start.js): the flag alone
    // turns it on, and the Node server it starts is bound to 127.0.0.1:0.
    const flagged = view(loopback, { argv: ["node", "next", "start", "--experimental-new-server"] });
    assert.equal(switchyardMayBeOn(flagged), true);
    assert.equal(loopbackBind(flagged), false);
    // A binary override (__NEXT_EXPERIMENTAL_SWITCHYARD_BINARY) means it is meant to run.
    const binary = view(loopback, { env: { __NEXT_EXPERIMENTAL_SWITCHYARD_BINARY: "/opt/sy" } });
    assert.equal(loopbackBind(binary), false);
    assert.equal(loopbackBind(view(loopback, { env: { __NEXT_EXPERIMENTAL_SWITCHYARD: "1" } })), false);
    // Belt and braces: Next gives the token to the Switchyard child only.
    assert.equal(loopbackBind(view(loopback, { env: { __NEXT_PRIVATE_SWITCHYARD_TOKEN: "ab12" } })), false);
    // A child process running the Switchyard binary, whatever its folder.
    for (const file of ["/app/node_modules/next/dist/server/switchyard/switchyard-linux-amd64", "C:\\sy\\Switchyard.exe"]) {
      assert.equal(loopbackBind(view(loopback, { children: [file] })), false, file);
    }
    // Not on: the switch at "0", an empty override, other children, other flags.
    const off = view(loopback, {
      argv: ["node", "next", "start", "-H", "127.0.0.1"],
      env: { __NEXT_EXPERIMENTAL_SWITCHYARD: "0", __NEXT_EXPERIMENTAL_SWITCHYARD_BINARY: "" },
      children: ["C:\\Program Files\\nodejs\\node.exe", "/usr/bin/switchyard-notes/git"],
    });
    assert.equal(loopbackBind(off), true);
  });

  test("reads listening servers and child processes from Node's handles, and fails closed without them", () => {
    const server = (address) => ({ listening: true, address: () => address });
    const handles = [
      server({ address: "127.0.0.1", family: "IPv4", port: 3000 }),
      server("\\\\.\\pipe\\x"),
      { listening: false, address: () => ({ address: "0.0.0.0" }) }, // closed
      { address: () => ({ address: "192.168.1.20" }) }, // a connected socket, not a server
      { spawnfile: "/opt/next/switchyard-linux-amd64", pid: 41 }, // a child process
      null,
      42,
    ];
    const seen = processView(() => handles);
    assert.deepEqual(seen.listeners, [at("127.0.0.1"), "\\\\.\\pipe\\x"]);
    assert.deepEqual(seen.children, ["/opt/next/switchyard-linux-amd64"]);
    assert.equal(loopbackBind(seen), false, "the Switchyard child alone says no");
    assert.equal(processView(() => undefined).listeners, null);
    assert.equal(loopbackBind({ ...processView(() => undefined), argv: [], env: {} }), false);
  });

  test("this process's real sockets: loopback now, not while it also listens on 0.0.0.0", async () => {
    // The run's one real listener beyond loopback: every other test stands in a ProcessView.
    assert.equal(loopbackBind(), true);
    await whileListeningOn("0.0.0.0", async () => {
      assert.equal(loopbackBind(), false);
      assert.equal(devTenantAllowed("localhost:3000"), false);
    });
    assert.equal(loopbackBind(), true);
    assert.equal(devTenantAllowed("localhost:3000"), true);
  });

  test("devTenantAllowed needs a local Host, no sign-in requirement and the loopback bind", () => {
    const yes = () => true;
    const no = () => false;
    assert.equal(devTenantAllowed("localhost:3000", yes), true);
    assert.equal(devTenantAllowed("localhost:3000", no), false);
    assert.equal(devTenantAllowed("evil.example:3000", yes), false);
    process.env.INTAKE_WEB_REQUIRE_SIGN_IN = "1";
    assert.equal(devTenantAllowed("localhost:3000", yes), false);
  });
});

function request(path, { host, method = "GET", origin, cookie, action } = {}) {
  const headers = new Headers({ host });
  if (action !== undefined) headers.set("next-action", action);
  if (origin !== undefined) headers.set("origin", origin);
  if (cookie !== undefined) headers.set("cookie", `intake_session=${cookie}`);
  return new NextRequest(`http://${host}${path}`, { method, headers });
}

const passes = (response) => response.headers.get("x-middleware-next") === "1";

describe("proxy", () => {
  test("its matcher leaves out the upload route only, not the pages around it (follow-up 289)", () => {
    // Each source read as a plain anchored regex. Next.js's own compiler
    // (`getMiddlewareMatchers`, next/dist/build/analysis) gave the same answers for these paths on
    // 2026-12-27; it isn't loaded here because it breaks the test runner's AsyncLocalStorage.
    const matchers = proxyConfig.matcher.map((source) => new RegExp(`^${source}$`));
    const runs = (path) => matchers.some((re) => re.test(path));
    // Next.js cuts a body over 10 MB for the proxy, so the upload route must not pass through it.
    assert.equal(runs("/documents/upload"), false);
    assert.equal(runs("/sign-in"), false);
    // Negative: every page, the Server Action POSTs on them and lookalike paths still run it.
    for (const path of ["/", "/documents", "/documents/uploads", "/documents/0000000a-0000-4000-8000-00000000000a", "/review", "/runs", "/design", "/integrations/drive"]) {
      assert.equal(runs(path), true, path);
    }
  });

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

  test("refuses a local Host while the server listens beyond loopback (follow-up 131)", async () => {
    globalThis.__intakeBind = WIDE_BIND;
    for (const host of ["localhost:3000", "127.0.0.1:3000", "[::1]:3000"]) {
      const response = proxy(request("/documents", { host }));
      assert.equal(response.status, 403, host);
      assert.match(await response.text(), /listens beyond loopback/);
    }
    const action = { host: "localhost:3000", method: "POST", origin: "http://localhost:3000", action: "7f00aa" };
    assert.equal(proxy(request("/review", action)).status, 403);
    // A session token still passes: the API checks it.
    assert.equal(passes(proxy(request("/documents", { host: "localhost:3000", cookie: TOKEN }))), true);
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

  test("with sign-in required, a Server Action call runs and fails closed in the action", () => {
    process.env.INTAKE_WEB_REQUIRE_SIGN_IN = "1";
    const call = { host: "localhost:3000", method: "POST", origin: "http://localhost:3000" };
    // A junk cookie or none: the action runs; sessionHeaders() then redirects it to /sign-in.
    assert.equal(passes(proxy(request("/review", { ...call, action: "7f00aa" }))), true);
    assert.equal(passes(proxy(request("/review", { ...call, action: "7f00aa", cookie: "junk" }))), true);
    // Negative: a plain POST and a page load without a session are still redirected.
    assert.equal(proxy(request("/review", call)).status, 307);
    assert.equal(proxy(request("/review", { host: "localhost:3000", action: "7f00aa" })).status, 307);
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

describe("signInAgainAction (follow-up 320)", () => {
  const redirectOf = async () => {
    const { signInAgainAction } = await import(`${SRC}app/sign-in/actions.ts`);
    try {
      await signInAgainAction();
    } catch (error) {
      return error.redirectTo;
    }
    assert.fail("expected a redirect");
  };

  test("a session the API refused is revoked and forgotten, then the form says it ended", async () => {
    fake.cookieValue = TOKEN;
    fake.answer = async () => new Response(null, { status: 401 });
    assert.equal(await redirectOf(), "/sign-in?session=ended");
    assert.equal(fake.calls[0].method, "DELETE");
    assert.deepEqual(fake.deleted, [{ name: "intake_session", afterCalls: 1 }]);
  });

  test("without a session it goes to the plain sign-in form", async () => {
    assert.equal(await redirectOf(), "/sign-in");
    assert.equal(fake.calls.length, 0);
  });

  test("a revoke that fails keeps the cookie and says so (negative)", async () => {
    fake.cookieValue = TOKEN;
    fake.answer = async () => new Response(null, { status: 503 });
    assert.equal(await redirectOf(), "/sign-in?signed-out=failed");
    assert.deepEqual(fake.deleted, []);
  });
});

// Every module that calls the API with tenant data, and one call of each of its exported calls.
// A new client must be added here, and a new export of a client called here or named in
// NOT_CALLS: the source scan and the export check below fail until it is.
const ID = "0000000a-0000-4000-8000-00000000000a";
const CLIENTS = {
  "lib/api.ts": async (m) => {
    await m.get("/documents"); // the shared helper lib/runs.ts calls through
    await m.listDocuments();
    await m.listDocumentsWith(new URLSearchParams({ position: "needs_review" }));
    await m.getResult(ID);
    await m.getUploadCap();
  },
  "lib/runs.ts": async (m) => {
    const query = m.parseRunsQuery({});
    await m.listStageRuns(query);
    await m.getRunSummary(query);
    await m.listModelCalls(query);
    await m.listEvalResults(query);
  },
  "lib/review.ts": async (m) => {
    await m.claimNext(undefined);
    await m.getTask(ID);
    await m.editTask(ID, 1, undefined, [{ path: "total", value: "1.00" }]);
    await m.approveTask(ID, 1, undefined);
    await m.rejectTask(ID, 1, undefined, "not a receipt");
  },
  "app/integrations/drive/drive-api.ts": async (m) => {
    await m.getDriveStatus();
    await m.listFolders();
    await m.chooseFolder("folder1", "Receipts");
    await m.retryDrive();
    await m.disconnectDrive();
  },
  "lib/documents.ts": async (m) => {
    await m.retryStage(ID, 1);
    await m.reprocessDocument(ID, 1, "received");
    await m.uploadDocument(new Blob(["%PDF-"]), "r.pdf", "11111111-2222-4333-8444-555555555555");
  },
  "app/review/page-images-api.ts": async (m) => {
    await m.listPages(ID, 1);
    await m.fetchPageImage({ documentId: ID, page: 1, generation: 1 }, null);
    await m.fetchLayout(ID, 1);
  },
};
const CALLS_PER_CLIENT = {
  "lib/api.ts": 5,
  "lib/runs.ts": 4,
  "lib/review.ts": 5,
  "app/integrations/drive/drive-api.ts": 5,
  "lib/documents.ts": 3,
  "app/review/page-images-api.ts": 3,
};
// Exported functions of a client that make no API call (helpers, an error class), so CLIENTS
// doesn't call them. Every other exported function must be called in CLIENTS.
const NOT_CALLS = {
  "lib/api.ts": ["ApiError"],
  "lib/runs.ts": [
    "isFiltered",
    "filterHref",
    "newestHref",
    "olderHref",
    "newerHref",
    "withdrawnHref",
    "outcomeMark",
    "formatCount",
    "formatMs",
    "formatUsd",
    "formatRate",
    "windowLabel",
    "shortHash",
  ],
  "lib/documents.ts": ["failureFor"],
};
// Modules that fetch from the API without `sessionHeaders()`, and why.
const EXEMPT = {
  "lib/auth.ts": "the sign-in calls: it sends the session it manages itself, to /auth only",
  "app/page.tsx": "the readiness probe /healthz/ready, which holds no tenant data",
  "lib/account.ts":
    "the header's GET /whoami: it sends only the session's own token, makes no call without one, " +
    "and must not redirect, since the sign-in page renders the header (checked below)",
  "lib/poll-request.ts":
    "the browser's poll (follow-up 294): a same-origin fetch to this web server's own " +
    "/documents/poll route, never the API; the route reads through lib/api.ts, which forwards the session",
};
const json = () =>
  new Response(JSON.stringify({ items: [], next_before: null, task: null }), {
    status: 200,
    headers: { "content-type": "application/json" },
  });

// The module with every property read recorded, so the export check sees what CLIENTS calls.
function recording(client, used) {
  return new Proxy(client, {
    get(target, name) {
      used.add(name);
      return target[name];
    },
  });
}

function sourceFiles(dir, base = "") {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const rel = base === "" ? entry.name : `${base}/${entry.name}`;
    if (entry.isDirectory()) return sourceFiles(join(dir, entry.name), rel);
    return /\.tsx?$/.test(entry.name) ? [rel] : [];
  });
}

describe("API clients forward the session (follow-up 108)", () => {
  test("every call of every client sends the session as a bearer token", async () => {
    fake.cookieValue = TOKEN;
    fake.host = "evil.example:3000"; // a session goes through whatever the Host
    fake.answer = async () => json();
    for (const [file, run] of Object.entries(CLIENTS)) {
      fake.calls = [];
      await run(await import(`${SRC}${file}`));
      assert.equal(fake.calls.length, CALLS_PER_CLIENT[file], file);
      for (const call of fake.calls) {
        assert.equal(call.headers?.authorization, `Bearer ${TOKEN}`, `${file} ${call.url}`);
      }
    }
  });

  test("with sign-in required and no session, no client calls the API", async () => {
    process.env.INTAKE_WEB_REQUIRE_SIGN_IN = "1";
    fake.host = "localhost:3000";
    fake.answer = async () => json();
    for (const [file, run] of Object.entries(CLIENTS)) {
      assert.equal(await redirectOf(run(await import(`${SRC}${file}`))), "/sign-in", file);
    }
    assert.deepEqual(fake.calls, []);
  });

  test("every exported function of a client is called above or named in NOT_CALLS", async () => {
    // Fixer review of 2026-12-27: a new export of a listed client must not skip the call test.
    fake.cookieValue = TOKEN;
    fake.answer = async () => json();
    for (const [file, run] of Object.entries(CLIENTS)) {
      const client = await import(`${SRC}${file}`);
      const used = new Set();
      fake.calls = [];
      await run(recording(client, used));
      const exempt = NOT_CALLS[file] ?? [];
      const functions = Object.keys(client).filter((name) => typeof client[name] === "function");
      assert.deepEqual(
        functions.filter((name) => !used.has(name) && !exempt.includes(name)),
        [],
        `${file}: an exported function is neither called in CLIENTS nor named in NOT_CALLS`,
      );
      for (const name of exempt) assert.ok(functions.includes(name), `stale: ${file} ${name}`);
    }
  });

  test("no module outside the listed clients and exemptions calls fetch at all", () => {
    // Any `fetch(` counts, whatever builds its URL (fixer review of 2026-12-27: the earlier scan
    // matched only fetch(`${config.apiUrl}...`), so a URL built in a variable slipped past).
    const fetching = sourceFiles(join(ROOT, "src")).filter((file) =>
      /\bfetch\s*\(/.test(readFileSync(join(ROOT, "src", file), "utf8")),
    );
    assert.deepEqual(
      fetching.filter((file) => !(file in CLIENTS) && !(file in EXEMPT)),
      [],
      "a module calls fetch but is neither in CLIENTS nor EXEMPT",
    );
    for (const file of Object.keys(EXEMPT)) assert.ok(fetching.includes(file), `stale: ${file}`);
    // The clients that fetch themselves take the session first; lib/runs.ts goes through
    // lib/api.ts's `get`, and the call test above checks both.
    for (const file of fetching.filter((f) => f in CLIENTS)) {
      const source = readFileSync(join(ROOT, "src", file), "utf8");
      assert.match(source, /await sessionHeaders\(\)/, file);
    }
    const page = readFileSync(join(ROOT, "src", "app", "page.tsx"), "utf8");
    assert.deepEqual(
      [...page.matchAll(/fetch\(\s*`\$\{config\.apiUrl\}([^`]*)`/g)].map((m) => m[1]),
      ["/healthz/ready"],
    );
  });
});

describe("the header's account read (lib/account.ts, exempt above)", () => {
  test("with no session token it makes no API call, even with sign-in required", async () => {
    process.env.INTAKE_WEB_REQUIRE_SIGN_IN = "1";
    fake.cookieValue = "junk"; // a cookie that isn't a token counts as none
    const { readAccount } = await import(`${SRC}lib/account.ts`);
    assert.deepEqual(await redirectOf(readAccount()), null); // never redirects
    assert.deepEqual(await readAccount(), { kind: "signed_out" });
    assert.deepEqual(fake.calls, []);
  });

  test("with a session it sends only the bearer token, to /whoami only", async () => {
    fake.cookieValue = TOKEN;
    fake.host = "evil.example:3000";
    fake.answer = async () => new Response(null, { status: 401 });
    const { readAccount } = await import(`${SRC}lib/account.ts`);
    assert.deepEqual(await readAccount(), { kind: "ended" });
    assert.equal(fake.calls.length, 1);
    assert.match(fake.calls[0].url, /\/whoami$/);
    assert.equal(fake.calls[0].method, "GET");
    assert.deepEqual(fake.calls[0].headers, {
      accept: "application/json",
      authorization: `Bearer ${TOKEN}`,
    });
  });

  test("the header component itself calls no fetch", () => {
    const source = readFileSync(join(ROOT, "src", "components", "account-header.tsx"), "utf8");
    assert.doesNotMatch(source, /\bfetch\s*\(/);
    assert.match(source, /readAccount\(\)/);
  });
});

test("package.json binds the dev and production servers to loopback", () => {
  const { scripts } = JSON.parse(readFileSync(join(ROOT, "package.json"), "utf8"));
  assert.match(scripts.dev, /^next dev -H 127\.0\.0\.1(\s|$)/);
  assert.match(scripts.start, /^next start -H 127\.0\.0\.1(\s|$)/);
});
