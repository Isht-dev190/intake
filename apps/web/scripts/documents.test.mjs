#!/usr/bin/env node
/**
 * Tests for the inbox's writes and polls on the server (U1–U3): `src/lib/documents.ts` (upload,
 * retry, reprocess), the upload route `src/app/documents/upload/route.ts`, the Server Actions
 * in `src/app/documents/actions.ts` and the poll route `src/app/documents/poll/route.ts`
 * (follow-up 294). They import the real TypeScript modules and replace
 * only what needs a Next.js request, as scripts/auth.test.mjs does: `next/headers` and
 * `next/navigation` are fakes, `connection()` is a no-op, and `fetch` is stubbed, so no API or
 * network is involved.
 *
 * The negative tests are the point: a cross-site page, a missing or reused key shape, an
 * oversized body or a missing session must never reach the API.
 *
 * Usage: node --test scripts/documents.test.mjs (run by `pnpm lint` and `pnpm test`).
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
    export async function cookies() { return globalThis.__intakeDocsFake.cookies; }
    export async function headers() { return globalThis.__intakeDocsFake.headers; }`,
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

const TOKEN = `ises_${"a".repeat(26)}_${"b".repeat(52)}`;
const ID = "0000000a-0000-4000-8000-00000000000a";
const KEY = "11111111-2222-4333-8444-555555555555";

const MIB = 1024 * 1024;
// `calls` and `answer` are every API call but the upload route's GET /whoami, which has its
// own (`capCalls`, `cap`; follow-up 333).
const fake = {
  cookieValue: undefined,
  host: "localhost:3000",
  calls: [],
  answer: null,
  capCalls: [],
  cap: null,
};

globalThis.__intakeDocsFake = {
  cookies: {
    get: (name) =>
      name === "intake_session" && fake.cookieValue !== undefined
        ? { name, value: fake.cookieValue }
        : undefined,
  },
  headers: { get: (name) => (name === "host" ? fake.host : null) },
};

globalThis.fetch = async (url, init = {}) => {
  if (new URL(String(url)).pathname === "/whoami") {
    fake.capCalls.push({ url: String(url), headers: init.headers });
    return fake.cap();
  }
  fake.calls.push({ url: String(url), method: init.method ?? "GET", headers: init.headers, body: init.body });
  return fake.answer();
};

const documentJson = (overrides = {}) => ({
  id: ID,
  source: "upload",
  filename: "r.pdf",
  content_type: "application/pdf",
  size_bytes: 8,
  sha256: "0".repeat(64),
  position: "received",
  stage_status: "ok",
  failed_stage: null,
  generation: 1,
  rejected_reason: null,
  is_public_sample: false,
  created_at: "2026-12-27T00:00:00Z",
  updated_at: "2026-12-27T00:00:00Z",
  status_label: "Received",
  ...overrides,
});
const answerWith = (status, body, headers = {}) => async () =>
  new Response(body === undefined ? null : JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });

const documents = await import(`${SRC}lib/documents.ts`);
const route = await import(`${SRC}app/documents/upload/route.ts`);
const actions = await import(`${SRC}app/documents/actions.ts`);
const pollRoute = await import(`${SRC}app/documents/poll/route.ts`);
const review = await import(`${SRC}lib/review.ts`);
const reviewActions = await import(`${SRC}app/review/actions.ts`);

// This process listens on 127.0.0.1 throughout, as `pnpm dev` does (follow-up 131).
listenOnLoopbackForTheFile();

const whoamiWith = (cap) => answerWith(200, { tenant_id: ID, upload_max_bytes: cap });

beforeEach(() => {
  fake.cookieValue = undefined;
  fake.host = "localhost:3000";
  fake.calls = [];
  fake.answer = answerWith(200, documentJson());
  fake.capCalls = [];
  fake.cap = whoamiWith(20 * MIB);
  delete process.env.INTAKE_WEB_REQUIRE_SIGN_IN;
  delete process.env.INTAKE_WEB_ALLOWED_HOSTS;
  delete globalThis.__intakeBind;
});

/** A browser's upload request to this server: same origin, one file, one key. */
function uploadRequest({
  origin = "http://localhost:3000",
  host = "localhost:3000",
  site = "same-origin",
  key = KEY,
  file = new File([new Uint8Array([0x25, 0x50, 0x44, 0x46, 0x2d, 1, 2, 3])], "r.pdf"),
  extraField = false,
} = {}) {
  const form = new FormData();
  if (file !== null) form.append("file", file, file.name);
  if (extraField) form.append("note", "x");
  const draft = new Request("http://localhost:3000/documents/upload", { method: "POST", body: form });
  const headers = new Headers(draft.headers);
  headers.set("host", host);
  if (origin !== null) headers.set("origin", origin);
  if (site !== null) headers.set("sec-fetch-site", site);
  if (key !== null) headers.set("idempotency-key", key);
  return { draft, headers };
}

async function post(parts, contentLength) {
  const body = await parts.draft.arrayBuffer();
  parts.headers.set("content-length", String(contentLength ?? body.byteLength));
  // A plain Request keeps the Host and Origin a browser sent (Node's Request forbids neither).
  const request = new Request("http://localhost:3000/documents/upload", {
    method: "POST",
    headers: parts.headers,
    body,
  });
  const res = await route.POST(request);
  return { status: res.status, json: await res.json() };
}

describe("lib/documents.ts", () => {
  test("retry, reprocess and upload forward the session, and only to their API route", async () => {
    fake.cookieValue = TOKEN;
    fake.host = "evil.example:3000"; // a session goes through whatever the Host
    await documents.retryStage(ID, 3);
    await documents.reprocessDocument(ID, 3, "parsed");
    await documents.uploadDocument(new Blob(["%PDF-"]), "r.pdf", KEY);
    assert.deepEqual(
      fake.calls.map((c) => [c.method, new URL(c.url).pathname]),
      [
        ["POST", `/documents/${ID}/retry`],
        ["POST", `/documents/${ID}/reprocess`],
        ["POST", "/documents"],
      ],
    );
    for (const call of fake.calls) assert.equal(call.headers.authorization, `Bearer ${TOKEN}`);
    assert.deepEqual(JSON.parse(fake.calls[0].body), { generation: 3 });
    assert.deepEqual(JSON.parse(fake.calls[1].body), { from_position: "parsed", generation: 3 });
    assert.equal(fake.calls[2].headers["Idempotency-Key"], KEY);
  });

  test("with sign-in required and no session, nothing reaches the API", async () => {
    process.env.INTAKE_WEB_REQUIRE_SIGN_IN = "1";
    await assert.rejects(documents.retryStage(ID, 1), (e) => e.redirectTo === "/sign-in");
    assert.deepEqual(fake.calls, []);
  });

  test("the generation guard's 409s are told apart, in plain words", async () => {
    fake.answer = answerWith(409, { detail: "no failed stage at that generation" });
    const stale = await documents.retryStage(ID, 1);
    assert.equal(stale.ok, false);
    assert.equal(stale.failure.kind, "conflict");
    assert.match(stale.failure.message, /changed since this page loaded/);

    fake.answer = answerWith(409, { detail: "a job for that stage is already queued" });
    const queued = await documents.retryStage(ID, 1);
    assert.match(queued.failure.message, /already queued/);

    fake.answer = answerWith(409, { detail: "stale generation, or nothing to reprocess from" });
    const reprocess = await documents.reprocessDocument(ID, 1, "received");
    assert.match(reprocess.failure.message, /newer generation/);
    assert.equal(reprocess.failure.retryable, false);
  });

  test("a 429 carries Retry-After and may be retried; a replay is reported as one", async () => {
    fake.answer = answerWith(429, { detail: "slow down" }, { "retry-after": "7" });
    const limited = await documents.uploadDocument(new Blob(["%PDF-"]), "r.pdf", KEY);
    assert.equal(limited.failure.kind, "rate_limited");
    assert.equal(limited.failure.retryAfterS, 7);
    assert.equal(limited.failure.retryable, true);

    fake.answer = answerWith(200, documentJson(), { "idempotent-replayed": "true" });
    const replayed = await documents.uploadDocument(new Blob(["%PDF-"]), "r.pdf", KEY);
    assert.equal(replayed.ok, true);
    assert.equal(replayed.replayed, true);
  });

  test("an API that can't be reached is a retryable failure, not an exception", async () => {
    fake.answer = async () => {
      throw new TypeError("fetch failed");
    };
    const outcome = await documents.uploadDocument(new Blob(["%PDF-"]), "r.pdf", KEY);
    assert.equal(outcome.failure.kind, "unreachable");
    assert.equal(outcome.failure.retryable, true);
    // The API may have committed before the connection dropped: never "nothing was created".
    assert.doesNotMatch(outcome.failure.message, /Nothing was created/);
    assert.match(outcome.failure.message, /may or may not have been stored/);
    const retry = await documents.retryStage(ID, 1);
    assert.doesNotMatch(retry.failure.message, /Nothing was retried/);
  });

  test("a 401 or 403 from the API asks to sign in again and isn't retryable", async () => {
    for (const status of [401, 403]) {
      fake.answer = answerWith(status, { detail: "not signed in" });
      const outcome = await documents.uploadDocument(new Blob(["%PDF-"]), "r.pdf", KEY);
      assert.equal(outcome.failure.kind, "signed_out", String(status));
      assert.equal(outcome.failure.retryable, false);
      assert.match(outcome.failure.message, /Sign in again/);
    }
  });
});

describe("review calls (follow-up 850)", () => {
  test("a 401 or 403 on a review action is signed_out, so the screen offers Sign in", async () => {
    fake.cookieValue = TOKEN;
    for (const status of [401, 403]) {
      fake.answer = answerWith(status, { detail: "session expired" });
      const outcome = await review.claimNext(undefined);
      assert.equal(outcome.ok, false);
      assert.equal(outcome.failure.kind, "signed_out", String(status));
      assert.match(outcome.failure.message, /refused this browser’s session/);
    }
  });

  test("with sign-in required, a review action without a usable session goes to /sign-in", async () => {
    process.env.INTAKE_WEB_REQUIRE_SIGN_IN = "1";
    try {
      for (const cookie of [undefined, "junk"]) {
        fake.cookieValue = cookie;
        fake.calls = [];
        await assert.rejects(reviewActions.nextTaskAction("alex"), (error) => {
          assert.equal(error.redirectTo, "/sign-in");
          return true;
        });
        assert.equal(fake.calls.length, 0, "no API call without a token");
      }
    } finally {
      delete process.env.INTAKE_WEB_REQUIRE_SIGN_IN;
    }
  });

  test("on the dev tenant a review action still asks for a valid name (negative)", async () => {
    fake.cookieValue = undefined;
    fake.host = "localhost:3000";
    fake.calls = [];
    const outcome = await reviewActions.nextTaskAction("not a name!");
    assert.equal(outcome.failure.kind, "invalid");
    assert.equal(fake.calls.length, 0);
  });

  test("a 500 stays an ordinary failure, not a sign-in prompt", async () => {
    fake.cookieValue = TOKEN;
    fake.answer = answerWith(500, {});
    const outcome = await review.claimNext(undefined);
    assert.equal(outcome.failure.kind, "failed");
  });
});

describe("POST /documents/upload", () => {
  test("an API that refuses the session gets a Sign in answer (follow-up 320)", async () => {
    fake.cookieValue = TOKEN;
    fake.answer = answerWith(401, { detail: "session expired" });
    const { status, json } = await post(uploadRequest());
    assert.equal(status, 401);
    assert.equal(json.signIn, true);
    assert.equal(json.retryable, false);
  });

  test("a same-origin upload is forwarded with its key, and the route says what happened", async () => {
    fake.answer = answerWith(201, documentJson());
    const { status, json } = await post(uploadRequest());
    assert.equal(status, 201);
    assert.deepEqual(json, { ok: true, documentId: ID, statusLabel: "Received", replayed: false });
    assert.equal(fake.calls.length, 1);
    assert.equal(fake.calls[0].headers["Idempotency-Key"], KEY);
    const sent = fake.calls[0].body;
    assert.ok(sent instanceof FormData);
    assert.equal(sent.get("file").name, "r.pdf");
  });

  test("a cross-site page can't upload into the dev tenant (negative)", async () => {
    for (const parts of [
      uploadRequest({ origin: "http://evil.example", site: "cross-site" }),
      uploadRequest({ origin: "http://evil.example", site: null }),
      uploadRequest({ origin: null, site: null }),
      uploadRequest({ site: "same-site" }),
    ]) {
      const { status, json } = await post(parts);
      assert.equal(status, 403);
      assert.equal(json.ok, false);
    }
    assert.deepEqual(fake.calls, []);
  });

  test("without a session, only a local hostname may use the dev tenant (negative)", async () => {
    const parts = uploadRequest({ origin: "http://intake.lan:3000", host: "intake.lan:3000" });
    const { status, json } = await post(parts);
    assert.equal(status, 401);
    assert.equal(json.signIn, true, "the row offers Sign in (follow-up 320)");
    process.env.INTAKE_WEB_REQUIRE_SIGN_IN = "1";
    assert.equal((await post(uploadRequest())).status, 401);
    assert.deepEqual(fake.calls, []);
    assert.deepEqual(fake.capCalls, [], "a refused request asks the API nothing at all");
  });

  test("a server listening beyond loopback takes no upload without a session (follow-up 131)", async () => {
    // Negative: a LAN peer that sends `Host: localhost` to `next dev -H 0.0.0.0` (a stood-in
    // ProcessView; scripts/auth.test.mjs opens the run's one real wide listener).
    globalThis.__intakeBind = { listeners: [{ address: "0.0.0.0" }], children: [], argv: [], env: {} };
    const { status, json } = await post(uploadRequest());
    assert.equal(status, 401);
    assert.equal(json.signIn, true);
    assert.deepEqual([fake.calls, fake.capCalls], [[], []]);
    // A session still goes through: the API checks it.
    fake.cookieValue = TOKEN;
    fake.answer = answerWith(201, documentJson());
    assert.equal((await post(uploadRequest())).status, 201);
  });

  test("the bound is the cap the API reports on /whoami, lower or higher (follow-up 333)", async () => {
    fake.cookieValue = TOKEN;
    fake.cap = whoamiWith(1 * MIB);
    const declared = await post(uploadRequest(), 1 * MIB + 64 * 1024 + 1);
    assert.equal(declared.status, 413);
    assert.match(declared.json.message, /1\.0 MiB/);
    const pdf = (size) => {
      const bytes = new Uint8Array(size);
      bytes.set([0x25, 0x50, 0x44, 0x46, 0x2d]);
      return new File([bytes], "r.pdf");
    };
    const over = await post(uploadRequest({ file: pdf(1 * MIB + 1) }));
    assert.equal(over.status, 413, "a file over the cap in a body under the bound");
    assert.deepEqual(fake.calls, [], "nothing reached POST /documents");
    // The cap was asked with the session, like any other call.
    assert.equal(fake.capCalls[0].headers.authorization, `Bearer ${TOKEN}`);

    fake.cap = whoamiWith(30 * MIB);
    fake.answer = answerWith(201, documentJson({ size_bytes: 25 * MIB }));
    const higher = await post(uploadRequest({ file: pdf(25 * MIB) }));
    assert.equal(higher.status, 201, "a 25 MiB file under a 30 MiB API cap is sent");
    assert.equal(fake.calls.length, 1);
    assert.equal(fake.calls[0].body.get("file").size, 25 * MIB);
  });

  test("an API that can't say its cap leaves the 20 MiB default (negative)", async () => {
    const bound = 20 * MIB + 64 * 1024;
    for (const cap of [
      answerWith(500, { detail: "boom" }),
      answerWith(401, { detail: "no" }),
      async () => {
        throw new TypeError("fetch failed");
      },
      async () => new Response("not json", { status: 200 }),
      // A body that never finishes: the read times out, or the connection is cut mid-body
      // (undici's `TypeError: terminated`); neither is an ApiError or a SyntaxError.
      async () => ({ ok: true, status: 200, json: async () => Promise.reject(new DOMException("timed out", "TimeoutError")) }),
      async () => ({ ok: true, status: 200, json: async () => Promise.reject(new TypeError("terminated")) }),
      async () => ({ ok: true, status: 200, json: async () => Promise.reject(new RangeError("odd")) }),
      answerWith(200, { tenant_id: ID }), // an API from before follow-up 333
      whoamiWith("52428800"),
      whoamiWith(0),
      whoamiWith(1.5),
      whoamiWith(101 * MIB), // past the API's own bound: not trusted
    ]) {
      fake.cap = cap;
      fake.capCalls = [];
      const big = await post(uploadRequest(), bound + 1);
      assert.equal(big.status, 413);
      assert.match(big.json.message, /20\.0 MiB/);
      assert.equal(fake.capCalls.length, 1);
    }
    assert.deepEqual(fake.calls, []);
  });

  test("a missing or malformed key, a second field or an oversized body is refused (negative)", async () => {
    assert.equal((await post(uploadRequest({ key: null }))).status, 422);
    assert.equal((await post(uploadRequest({ key: "drive:abc" }))).status, 422);
    assert.equal((await post(uploadRequest({ extraField: true }))).status, 422);
    assert.equal((await post(uploadRequest({ file: null }))).status, 422);
    assert.equal((await post(uploadRequest({ file: new File([], "e.pdf") }))).status, 422);
    // The cap is the API's 20 MiB plus 64 KiB of multipart framing (follow-up 289: proxy.ts no
    // longer runs for this route, so its 10 MB cut no longer applies).
    const big = await post(uploadRequest(), 20 * 1024 * 1024 + 64 * 1024 + 1);
    assert.equal(big.status, 413);
    assert.match(big.json.message, /20\.0 MiB/);
    assert.deepEqual(fake.calls, [], "nothing reached the API");
  });

  test("a file over the old 10 MiB proxy cap reaches the API whole (follow-up 289)", async () => {
    fake.answer = answerWith(201, documentJson({ size_bytes: 15 * 1024 * 1024 }));
    const head = [0x25, 0x50, 0x44, 0x46, 0x2d];
    const bytes = new Uint8Array(15 * 1024 * 1024);
    bytes.set(head);
    const { status, json } = await post(uploadRequest({ file: new File([bytes], "big.pdf") }));
    assert.equal(status, 201);
    assert.equal(json.ok, true);
    assert.equal(fake.calls.length, 1);
    const sent = fake.calls[0].body;
    assert.ok(sent instanceof FormData);
    assert.equal(sent.get("file").size, 15 * 1024 * 1024);
  });

  test("an API refusal comes back in words, with its status", async () => {
    fake.answer = answerWith(415, { detail: "unsupported file type" });
    const { status, json } = await post(uploadRequest());
    assert.equal(status, 415);
    assert.equal(json.retryable, false);
    assert.equal(json.signIn, false);
    assert.match(json.message, /isn’t a PDF, PNG, JPEG, TIFF or WebP/);
  });
});

describe("Server Actions", () => {
  test("refuse a bad ID, generation or position before calling the API (negative)", async () => {
    for (const outcome of [
      await actions.retryDocument("../../admin", 1),
      await actions.retryDocument(ID, 1.5),
      await actions.retryDocument(ID, "1"),
      await actions.reprocessFrom(ID, 1, "validated"),
      await actions.reprocessFrom(ID, -1, "received"),
    ]) {
      assert.equal(outcome.ok, false);
    }
    assert.deepEqual(fake.calls, []);
  });

  test("the polls are no longer Server Actions (follow-up 294)", () => {
    assert.equal(actions.pollResult, undefined);
    assert.equal(actions.pollInbox, undefined);
  });
});

/** A browser's poll: a same-origin GET with the poll header. */
async function poll(query, { header = "1", site = "same-origin", host = "localhost:3000" } = {}) {
  const headers = new Headers({ host });
  if (header !== null) headers.set("x-intake-poll", header);
  if (site !== null) headers.set("sec-fetch-site", site);
  const res = await pollRoute.GET(new Request(`http://localhost:3000/documents/poll?${query}`, { headers }));
  assert.equal(res.headers.get("cache-control"), "no-store");
  return { status: res.status, json: await res.json() };
}

describe("the poll route (follow-up 294)", () => {
  test("refuses a cross-site or header-less request and a bad query before the API (negative)", async () => {
    assert.equal((await poll(`document=${ID}`, { header: null })).status, 403);
    assert.equal((await poll(`document=${ID}`, { header: "true" })).status, 403);
    assert.equal((await poll(`document=${ID}`, { site: "cross-site" })).status, 403);
    assert.equal((await poll(`document=${ID}`, { site: "same-site" })).status, 403);
    assert.equal((await poll("")).status, 422);
    assert.equal((await poll(`document=${ID}&inbox=`)).status, 422);
    assert.equal((await poll(`document=${ID}&document=${ID}`)).status, 422);
    const bad = await poll("document=..%2F..%2Fadmin");
    assert.equal(bad.status, 200);
    assert.equal(bad.json.ok, false);
    const long = await poll(`inbox=${"a".repeat(8193)}`);
    assert.equal(long.json.ok, false);
    assert.deepEqual(fake.calls, []);
  });

  test("without a session, a foreign Host or required sign-in is a 401 in words, not a redirect (negative)", async () => {
    const foreign = await poll(`document=${ID}`, { host: "evil.example:3000" });
    assert.equal(foreign.status, 401);
    assert.match(foreign.json.message, /sign in/);
    process.env.INTAKE_WEB_REQUIRE_SIGN_IN = "1";
    assert.equal((await poll(`document=${ID}`)).status, 401);
    assert.deepEqual(fake.calls, []);
    fake.cookieValue = TOKEN;
    fake.answer = answerWith(200, { items: [], next_before: null });
    assert.equal((await poll("inbox=")).status, 200);
    assert.equal(fake.calls[0].headers.authorization, `Bearer ${TOKEN}`);
  });

  test("a browser without Sec-Fetch-Site is answered when it sends the poll header", async () => {
    fake.answer = answerWith(200, { items: [], next_before: null });
    assert.equal((await poll("inbox=", { site: null })).json.ok, true);
  });

  test("the inbox poll passes on only known filters to the API", async () => {
    fake.answer = answerWith(200, { items: [], next_before: null });
    const { json: answer } = await poll(
      `inbox=${encodeURIComponent("position=needs_review&status=x;drop&limit=100000")}`,
    );
    assert.equal(answer.ok, true);
    const url = new URL(fake.calls[0].url);
    assert.equal(url.searchParams.get("position"), "needs_review");
    assert.equal(url.searchParams.get("stage_status"), null);
    assert.equal(url.searchParams.get("limit"), "50");
  });

  test("the result poll reports settled for a dead stage and keeps polling a queued one", async () => {
    const result = (overrides) => ({
      document_id: ID,
      filename: "r.pdf",
      generation: 1,
      position: "parsed",
      stage_status: "ok",
      failed_stage: null,
      waiting_reason: null,
      waiting_since: null,
      resumes_after: null,
      extraction: null,
      validation: null,
      ...overrides,
    });
    fake.answer = answerWith(200, result({}));
    assert.equal((await poll(`document=${ID}`)).json.settled, false);
    fake.answer = answerWith(200, result({ stage_status: "dead", failed_stage: "extract" }));
    assert.equal((await poll(`document=${ID}`)).json.settled, true);
    fake.answer = answerWith(503, { detail: "database unavailable" });
    const { json: down } = await poll(`document=${ID}`);
    assert.equal(down.ok, false);
    assert.match(down.message, /503/);
  });
});
