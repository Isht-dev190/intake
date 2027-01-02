#!/usr/bin/env node
/**
 * Tests for the polls' browser side (src/lib/poll-request.ts; follow-up 294): the poll route's
 * URL, the request guard the route applies, the answer read defensively, and one check from the
 * browser with `fetch` stubbed (a redirect to /sign-in, a non-JSON refusal, a timeout and an
 * abort by the page). No server or API is involved.
 *
 * Usage: node --test scripts/poll-request.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";

import {
  POLL_HEADER,
  askServer,
  parsePollAnswer,
  pollHref,
  pollRequestAllowed,
} from "../src/lib/poll-request.ts";

const ID = "0000000a-0000-4000-8000-00000000000a";
const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
});

describe("pollHref", () => {
  test("names one target, encoded", () => {
    assert.equal(pollHref({ document: ID }), `/documents/poll?document=${ID}`);
    const href = pollHref({ inbox: "position=needs_review&before=x y" });
    assert.equal(new URL(href, "http://h").searchParams.get("inbox"), "position=needs_review&before=x y");
  });
});

describe("pollRequestAllowed (negative cases are the point)", () => {
  const h = (entries) => new Headers(entries);
  test("needs the poll header, exactly 1", () => {
    assert.equal(pollRequestAllowed(h({ [POLL_HEADER]: "1", "sec-fetch-site": "same-origin" })), true);
    assert.equal(pollRequestAllowed(h({ [POLL_HEADER]: "1" })), true);
    assert.equal(pollRequestAllowed(h({ "sec-fetch-site": "same-origin" })), false);
    assert.equal(pollRequestAllowed(h({ [POLL_HEADER]: "yes" })), false);
  });
  test("refuses what the browser marks as from another site", () => {
    for (const site of ["cross-site", "same-site", "none"]) {
      assert.equal(pollRequestAllowed(h({ [POLL_HEADER]: "1", "sec-fetch-site": site })), false, site);
    }
  });
});

describe("parsePollAnswer", () => {
  test("reads an answer and a failure", () => {
    assert.deepEqual(parsePollAnswer({ ok: true, fingerprint: "f", settled: false, resumeInMs: null }), {
      ok: true,
      fingerprint: "f",
      settled: false,
      resumeInMs: null,
    });
    assert.deepEqual(parsePollAnswer({ ok: false, message: "m" }), { ok: false, message: "m" });
  });
  test("anything else is not an answer (negative)", () => {
    for (const bad of [
      null,
      "x",
      {},
      { ok: false },
      { ok: true, fingerprint: 1, settled: false, resumeInMs: null },
      { ok: true, fingerprint: "f", settled: "no", resumeInMs: null },
      { ok: true, fingerprint: "f", settled: false, resumeInMs: -1 },
      { ok: true, fingerprint: "f", settled: false, resumeInMs: Infinity },
      { ok: true, fingerprint: "f", settled: false },
    ]) {
      assert.equal(parsePollAnswer(bad), null, JSON.stringify(bad));
    }
  });
});

describe("askServer", () => {
  test("sends the poll header, never follows a redirect, and reads the answer", async () => {
    let seen = null;
    globalThis.fetch = async (url, init) => {
      seen = { url, init };
      return Response.json({ ok: true, fingerprint: "f", settled: true, resumeInMs: null });
    };
    const answer = await askServer({ document: ID }, new AbortController().signal);
    assert.equal(answer.ok, true);
    assert.equal(seen.url, `/documents/poll?document=${ID}`);
    assert.equal(seen.init.headers[POLL_HEADER], "1");
    assert.equal(seen.init.redirect, "manual");
    assert.equal(seen.init.cache, "no-store");
  });

  test("a redirect (the proxy sending to /sign-in) is a failure in words", async () => {
    globalThis.fetch = async () => new Response(null, { status: 307, headers: { location: "/sign-in" } });
    const answer = await askServer({ inbox: "" }, new AbortController().signal);
    assert.deepEqual(answer, { ok: false, message: "the session ended: sign in again to see changes" });
  });

  test("a refusal that isn't JSON is told by its status", async () => {
    globalThis.fetch = async () => new Response("Forbidden", { status: 403 });
    assert.deepEqual(await askServer({ inbox: "" }, new AbortController().signal), {
      ok: false,
      message: "this web server answered 403",
    });
  });

  test("a network error is a failed check; an abort by the page throws", async () => {
    globalThis.fetch = async () => {
      throw new TypeError("fetch failed");
    };
    assert.equal((await askServer({ inbox: "" }, new AbortController().signal)).ok, false);
    const page = new AbortController();
    globalThis.fetch = async (_url, init) => {
      page.abort();
      init.signal.throwIfAborted();
    };
    await assert.rejects(askServer({ inbox: "" }, page.signal));
  });
});
