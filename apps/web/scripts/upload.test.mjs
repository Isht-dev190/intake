#!/usr/bin/env node
/**
 * Tests for the inbox upload's pure parts (src/lib/upload.ts; U1): one Idempotency-Key per file
 * kept through its retries, the client-side size and type checks against the API's rules, and
 * reading the upload route's answer. No browser or API is involved.
 *
 * Usage: node --test scripts/upload.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, test } from "node:test";

import {
  API_UPLOAD_CAP_LIMIT,
  API_UPLOAD_MAX_BYTES,
  UPLOAD_BODY_MAX_BYTES,
  UPLOAD_MAX_BYTES,
  capForAccount,
  checkFile,
  holdsUnsentWork,
  isUploadKey,
  itemAnswered,
  itemChecked,
  itemRetried,
  itemStarted,
  newItem,
  newUploadKey,
  parseUploadAnswer,
  signOutWarning,
  sniffType,
  uploadBodyMaxBytes,
  uploadCapFrom,
} from "../src/lib/upload.ts";

const bytes = (...b) => new Uint8Array(b);
const PDF = bytes(0x25, 0x50, 0x44, 0x46, 0x2d, 0x31, 0x2e, 0x37);
const ID = "0000000a-0000-4000-8000-00000000000a";

describe("upload keys", () => {
  test("each file gets its own UUID key, the shape the upload route accepts", () => {
    const keys = new Set(Array.from({ length: 50 }, newUploadKey));
    assert.equal(keys.size, 50);
    for (const key of keys) assert.ok(isUploadKey(key), key);
  });

  test("the route refuses anything that isn't one key of that shape", () => {
    assert.equal(isUploadKey(null), false);
    assert.equal(isUploadKey(""), false);
    assert.equal(isUploadKey("email:abc"), false, "the API's reserved prefixes never pass");
    assert.equal(isUploadKey(`${ID}, ${ID}`), false, "two headers joined");
  });

  test("a retry after a network error sends the same key", () => {
    const key = newUploadKey();
    let item = itemChecked(newItem("r1", "a.pdf", 10, key), null);
    item = itemStarted(item);
    item = itemAnswered(item, {
      ok: false,
      message: "The connection to this server failed.",
      retryable: true,
      retryAfterS: null,
    });
    assert.equal(item.state, "failed");
    item = itemRetried(item);
    assert.equal(item.state, "queued");
    assert.equal(item.key, key);
    item = itemStarted(item);
    assert.equal(item.attempts, 2);
    item = itemAnswered(item, { ok: true, documentId: ID, statusLabel: "Received", replayed: true });
    assert.equal(item.state, "done");
    assert.equal(item.key, key);
    assert.equal(item.replayed, true, "the API replayed the first try's document");
  });

  test("a refusal (413, 415, 422) is final: Retry does nothing", () => {
    let item = itemStarted(itemChecked(newItem("r2", "a.txt", 10, newUploadKey()), null));
    item = itemAnswered(item, {
      ok: false,
      message: "not a PDF",
      retryable: false,
      retryAfterS: null,
    });
    assert.equal(item.state, "refused");
    assert.equal(itemRetried(item), item);
  });
});

describe("client-side checks mirror the API's", () => {
  test("the first bytes decide the type, as uploads.sniff_content_type does", () => {
    assert.equal(sniffType(PDF), "application/pdf");
    assert.equal(sniffType(bytes(0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a)), "image/png");
    assert.equal(sniffType(bytes(0xff, 0xd8, 0xff, 0xe0)), "image/jpeg");
    assert.equal(sniffType(bytes(0x49, 0x49, 0x2a, 0x00)), "image/tiff");
    assert.equal(sniffType(bytes(0x4d, 0x4d, 0x00, 0x2a)), "image/tiff");
    const webp = bytes(0x52, 0x49, 0x46, 0x46, 1, 2, 3, 4, 0x57, 0x45, 0x42, 0x50);
    assert.equal(sniffType(webp), "image/webp");
  });

  test("other bytes are refused, whatever the name says", () => {
    assert.equal(sniffType(new TextEncoder().encode("<html>")), null);
    assert.equal(sniffType(bytes(0x52, 0x49, 0x46, 0x46, 1, 2, 3, 4, 0x41, 0x56, 0x49, 0x20)), null);
    assert.equal(sniffType(bytes(0x25, 0x50)), null, "a cut-off signature");
    assert.match(checkFile(100, new TextEncoder().encode("hello")), /Not a PDF, PNG, JPEG/);
  });

  test("empty and oversized files are refused before anything is sent", () => {
    assert.equal(checkFile(0, PDF), "The file is empty.");
    assert.match(checkFile(UPLOAD_MAX_BYTES + 1, PDF), /is over the/);
    assert.equal(checkFile(UPLOAD_MAX_BYTES, PDF), null);
    assert.equal(itemChecked(newItem("r3", "e.pdf", 0, newUploadKey()), "The file is empty.").state, "refused");
  });

  test("the cap is the API's default, no longer the proxy's 10 MB (follow-up 289)", () => {
    assert.equal(API_UPLOAD_MAX_BYTES, 20 * 1024 * 1024);
    assert.equal(UPLOAD_MAX_BYTES, API_UPLOAD_MAX_BYTES);
    assert.equal(UPLOAD_BODY_MAX_BYTES, UPLOAD_MAX_BYTES + 64 * 1024);
    assert.equal(checkFile(15 * 1024 * 1024, PDF), null, "a 15 MiB file is sent");
  });
});

describe("the API's reported cap (follow-up 333)", () => {
  const MIB = 1024 * 1024;

  test("a /whoami cap is used as it is, from 1 byte up to the API's own bound", () => {
    assert.equal(API_UPLOAD_CAP_LIMIT, 100 * MIB);
    for (const cap of [1, 5 * MIB + 7, 20 * MIB, 50 * MIB, 100 * MIB]) {
      assert.equal(uploadCapFrom({ tenant_id: "t", upload_max_bytes: cap }), cap, String(cap));
    }
  });

  test("anything else is the API's 20 MiB default (negative)", () => {
    for (const body of [
      null,
      undefined,
      "20971520",
      [],
      {},
      { tenant_id: "t" }, // an API from before follow-up 333
      { upload_max_bytes: "52428800" },
      { upload_max_bytes: 0 },
      { upload_max_bytes: -1 },
      { upload_max_bytes: 1.5 },
      { upload_max_bytes: Number.NaN },
      { upload_max_bytes: Number.POSITIVE_INFINITY },
      { upload_max_bytes: 100 * MIB + 1 },
      { upload_max_bytes: 2 ** 60 },
    ]) {
      assert.equal(uploadCapFrom(body), API_UPLOAD_MAX_BYTES, JSON.stringify(body));
    }
  });

  test("files are checked against the cap given, and the body bound follows it", () => {
    assert.equal(checkFile(1000, PDF, 1000), null);
    assert.match(checkFile(1001, PDF, 1000), /1001 B is over the 1000 B the inbox can send/);
    assert.equal(checkFile(30 * MIB, PDF, 50 * MIB), null, "a higher API cap lets more through");
    assert.match(checkFile(30 * MIB, PDF), /over the 20\.0 MiB/, "the default without one");
    assert.equal(uploadBodyMaxBytes(50 * MIB), 50 * MIB + 64 * 1024);
    assert.equal(uploadBodyMaxBytes(), UPLOAD_BODY_MAX_BYTES);
  });

  test("the inbox takes the cap from the header's /whoami answer, asking again only without a session", async () => {
    let asked = 0;
    const ask = async () => {
      asked += 1;
      return 7 * MIB;
    };
    const who = (uploadMaxBytes) => ({
      kind: "signed_in",
      who: { tenantId: "t", credential: "session", actor: "user:u", displayName: null, tenantName: null, uploadMaxBytes },
    });
    assert.equal(await capForAccount(who(50 * MIB), ask), 50 * MIB);
    assert.equal(await capForAccount(who(null), ask), API_UPLOAD_MAX_BYTES, "an older API");
    assert.equal(await capForAccount(who(101 * MIB), ask), API_UPLOAD_MAX_BYTES, "past the bound");
    assert.equal(asked, 0, "signed in, the answer the header already has is used");
    // The loopback dev tenant: the header made no /whoami call, so the inbox makes one.
    assert.equal(await capForAccount({ kind: "signed_out" }, ask), 7 * MIB);
    assert.equal(asked, 1);
    // Negative: the API couldn't say who is signed in, so it isn't asked again.
    for (const kind of ["ended", "unavailable"]) {
      assert.equal(await capForAccount({ kind }, ask), API_UPLOAD_MAX_BYTES, kind);
    }
    assert.equal(asked, 1);
  });

  test("the bound and the default are the API's own (apps/api settings.py)", () => {
    const settings = readFileSync(
      new URL("../../api/src/intake_api/settings.py", import.meta.url),
      "utf8",
    );
    const line = settings.split("\n").find((l) => /^\s*upload_max_bytes:\s*int\s*=/.test(l));
    assert.ok(line, "settings.py declares upload_max_bytes");
    // `20 * 1024 * 1024`-style products only: anything else is a change this test must see.
    const value = (name) => {
      const match = new RegExp(`\\b${name}=([0-9 *]+?)\\s*[,)]`).exec(line);
      assert.ok(match, `${name}= in: ${line}`);
      assert.match(match[1].trim(), /^\d+(\s*\*\s*\d+)*$/);
      return match[1].split("*").reduce((product, n) => product * Number(n.trim()), 1);
    };
    assert.equal(value("default"), API_UPLOAD_MAX_BYTES);
    assert.equal(value("le"), API_UPLOAD_CAP_LIMIT);
    assert.equal(value("gt"), 0);
  });
});

describe("parseUploadAnswer", () => {
  test("a created or replayed document", () => {
    const body = JSON.stringify({ ok: true, documentId: ID, statusLabel: "Received", replayed: false });
    assert.deepEqual(parseUploadAnswer(201, body), {
      ok: true,
      documentId: ID,
      statusLabel: "Received",
      replayed: false,
    });
  });

  test("the route's refusal keeps its words and whether a retry may help", () => {
    const body = JSON.stringify({ ok: false, message: "Too many", retryable: true, retryAfterS: 12 });
    assert.deepEqual(parseUploadAnswer(429, body), {
      ok: false,
      message: "Too many",
      retryable: true,
      retryAfterS: 12,
      signIn: false,
    });
  });

  test("a refused session asks to sign in, and the row keeps that (follow-up 320)", () => {
    const body = JSON.stringify({ ok: false, message: "Sign in", retryable: false, signIn: true });
    const answer = parseUploadAnswer(401, body);
    assert.equal(answer.signIn, true);
    const row = itemAnswered(itemStarted(itemChecked(newItem("s1", "a.pdf", 8, newUploadKey()), null)), answer);
    assert.equal(row.state, "refused");
    assert.equal(row.signIn, true);
    // Negative: anything but `true` is no sign-in prompt.
    const odd = JSON.stringify({ ok: false, message: "x", retryable: false, signIn: "yes" });
    assert.equal(parseUploadAnswer(401, odd).signIn, false);
  });

  test("an answer without the route's shape is a retryable failure, never a success", () => {
    for (const [status, body] of [
      [200, "<html>proxy error</html>"],
      [201, JSON.stringify({ ok: true, documentId: "../../etc", statusLabel: "Received" })],
      [500, ""],
    ]) {
      const answer = parseUploadAnswer(status, body);
      assert.equal(answer.ok, false, body);
      assert.equal(answer.retryable, true, body);
    }
  });
});

describe("holdsUnsentWork (review of wave 11)", () => {
  test("rows still moving, or failed with a key only this page holds, keep the page", () => {
    for (const state of ["checking", "queued", "uploading", "failed"]) {
      assert.equal(holdsUnsentWork([{ state: "done" }, { state }]), true, state);
    }
  });
  test("only finished rows, or none, let the page go without a warning", () => {
    assert.equal(holdsUnsentWork([]), false);
    assert.equal(holdsUnsentWork([{ state: "done" }, { state: "refused" }]), false);
  });
});

describe("signOutWarning (follow-up 334)", () => {
  test("names how many unsent rows a sign-out drops, by state, and the keys with them", () => {
    const text = signOutWarning([
      { state: "uploading" },
      { state: "queued" },
      { state: "checking" },
      { state: "failed" },
      { state: "done" },
      { state: "refused" },
    ]);
    assert.equal(
      text,
      "Signing out drops 4 upload rows in this tab that aren’t finished (1 still sending, 2 waiting to send, 1 failed), and the keys a retry would need. An upload still sending may reach the API anyway: it would show in the inbox, not as a row.",
    );
  });
  test("one failed row: singular words, and no note about a late upload", () => {
    assert.equal(
      signOutWarning([{ state: "failed" }]),
      "Signing out drops 1 upload row in this tab that isn’t finished (1 failed), and the keys a retry would need.",
    );
  });
  test("no warning when nothing would be lost (negative)", () => {
    assert.equal(signOutWarning([]), null);
    assert.equal(signOutWarning([{ state: "done" }, { state: "refused" }]), null);
  });
  test("warns exactly when the page's unload warning would (the same rows count)", () => {
    for (const state of ["checking", "queued", "uploading", "failed", "done", "refused"]) {
      assert.equal(signOutWarning([{ state }]) !== null, holdsUnsentWork([{ state }]), state);
    }
  });
});
