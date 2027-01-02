#!/usr/bin/env node
/**
 * Tests for the inbox's upload store (src/lib/upload-store.ts; follow-up 316): the rows, their
 * files and their keys live outside the panel, so a panel that unmounts (an in-app move) and
 * mounts again finds them, uploads in flight finish into their rows, and a failed row is retried
 * with its first key. Sending is a fake: no browser, server or API is involved. What a reload
 * loses (everything) can't be shown here.
 *
 * Usage: node --test scripts/upload-store.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const SRC = pathToFileURL(join(ROOT, "src") + "/").href;

// The store imports `@/lib/upload`: point the alias at src/, as tsconfig does.
registerHooks({
  resolve(specifier, context, nextResolve) {
    return specifier.startsWith("@/")
      ? nextResolve(`${SRC}${specifier.slice(2)}.ts`, context)
      : nextResolve(specifier, context);
  },
});

const { createUploadStore } = await import(`${SRC}lib/upload-store.ts`);

const PDF = new Uint8Array([0x25, 0x50, 0x44, 0x46, 0x2d, 0x31, 0x2e, 0x37]);
const ID = "0000000a-0000-4000-8000-00000000000a";
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

/** A store whose sends wait until the test answers them. */
function harness({ concurrency = 2 } = {}) {
  const sends = [];
  let keys = 0;
  const store = createUploadStore({
    send: (file, key) =>
      new Promise((resolve) => {
        sends.push({ name: file.name, key, resolve });
      }),
    head: async () => PDF,
    newKey: () => `0000000${++keys}-0000-4000-8000-000000000000`,
    concurrency,
  });
  return { store, sends };
}

const file = (name, size = 8) => new File([new Uint8Array(size)], name);
const lost = { ok: false, message: "The connection failed.", retryable: true, retryAfterS: null, signIn: false };
const created = { ok: true, documentId: ID, statusLabel: "Received", replayed: false };

describe("upload store", () => {
  test("rows outlive a panel that unmounts, and an upload in flight finishes into its row", async () => {
    const { store, sends } = harness();
    let seen = 0;
    const unsubscribe = store.subscribe(() => seen++); // the panel, mounted
    assert.equal(store.add([file("a.pdf")]), 1);
    await flush();
    assert.equal(store.getSnapshot()[0].state, "uploading");
    unsubscribe(); // an in-app move unmounts the panel
    sends[0].resolve(created);
    await flush();
    // Mounted again: the row is there, finished, with its document.
    const [row] = store.getSnapshot();
    assert.equal(row.state, "done");
    assert.equal(row.documentId, ID);
    assert.ok(seen > 0);
  });

  test("a failed row is retried with the key it was given first", async () => {
    const { store, sends } = harness();
    store.add([file("b.pdf")]);
    await flush();
    const key = sends[0].key;
    sends[0].resolve(lost);
    await flush();
    const [failed] = store.getSnapshot();
    assert.equal(failed.state, "failed");
    store.retry(failed.id);
    await flush();
    assert.equal(sends.length, 2);
    assert.equal(sends[1].key, key, "the same Idempotency-Key");
    assert.equal(store.getSnapshot()[0].key, key);
  });

  test("files are checked against the cap the API reported, else its default (follow-up 333)", async () => {
    const { store, sends } = harness();
    store.add([file("big.pdf", 101), file("ok.pdf", 100)], 100);
    await flush();
    const [big, ok] = store.getSnapshot();
    assert.equal(big.state, "refused");
    assert.match(big.message, /101 B is over the 100 B/);
    assert.equal(ok.state, "uploading");
    assert.deepEqual(sends.map((s) => s.name), ["ok.pdf"]);
    // Without a cap, the API's 20 MiB default (a file-like row: only its name and size are read).
    store.add([{ name: "huge.pdf", size: 20 * 1024 * 1024 + 1 }]);
    await flush();
    assert.equal(store.getSnapshot()[2].state, "refused");
    assert.deepEqual(sends.map((s) => s.name), ["ok.pdf"], "nothing over a cap is sent (negative)");
  });

  test("no more than `concurrency` uploads run at once", async () => {
    const { store, sends } = harness({ concurrency: 2 });
    store.add([file("1.pdf"), file("2.pdf"), file("3.pdf")]);
    await flush();
    assert.equal(sends.length, 2);
    sends[0].resolve(created);
    await flush();
    assert.equal(sends.length, 3);
  });

  test("a refused row isn't retried, and clearing drops only finished rows (negative)", async () => {
    const { store, sends } = harness();
    store.add([file("c.pdf"), file("empty.pdf", 0)]);
    await flush();
    const rows = store.getSnapshot();
    assert.equal(rows[1].state, "refused", "an empty file never leaves the browser");
    store.retry(rows[1].id);
    await flush();
    assert.equal(sends.length, 1);
    store.clearFinished();
    assert.deepEqual(
      store.getSnapshot().map((r) => r.name),
      ["c.pdf"],
    );
  });

  test("forget empties the rows, and a late answer can't bring one back", async () => {
    const { store, sends } = harness();
    const answers = [];
    store.onAnswer((event) => answers.push(event));
    store.add([file("d.pdf")]);
    await flush();
    store.forget();
    assert.deepEqual(store.getSnapshot(), []);
    sends[0].resolve(created);
    await flush();
    assert.deepEqual(store.getSnapshot(), []);
    assert.deepEqual(answers, [], "no announcement for a forgotten row");
  });

  test("uploads still in flight after forget keep their slots (follow-up 334)", async () => {
    const { store, sends } = harness({ concurrency: 2 });
    store.add([file("k1.pdf"), file("k2.pdf")]);
    await flush();
    assert.equal(sends.length, 2);
    store.forget(); // an explicit sign-out: both requests are still on their way
    assert.equal(store.inFlight(), 2);
    store.add([file("k3.pdf"), file("k4.pdf")]);
    await flush();
    assert.equal(sends.length, 2, "no third request while the two old ones run (negative)");
    assert.deepEqual(
      store.getSnapshot().map((r) => r.state),
      ["queued", "queued"],
    );
    sends[0].resolve(created); // an old one ends: its slot goes to a new row, its answer nowhere
    await flush();
    assert.equal(sends.length, 3);
    assert.equal(sends[2].name, "k3.pdf");
    assert.deepEqual(
      store.getSnapshot().map((r) => [r.name, r.state]),
      [
        ["k3.pdf", "uploading"],
        ["k4.pdf", "queued"],
      ],
    );
    sends[1].resolve(lost);
    await flush();
    assert.equal(sends.length, 4);
    assert.equal(store.inFlight(), 2);
    sends[2].resolve(created);
    sends[3].resolve(created);
    await flush();
    assert.equal(store.inFlight(), 0);
  });

  test("a listener that throws can't stall the queue (review of wave 23)", async () => {
    const { store, sends } = harness({ concurrency: 1 });
    const thrown = [];
    const logged = console.error;
    console.error = (...args) => thrown.push(args);
    try {
      store.onAnswer(() => {
        throw new Error("listener broke");
      });
      store.add([file("m1.pdf"), file("m2.pdf")]);
      await flush();
      assert.equal(sends.length, 1);
      sends[0].resolve(created);
      await flush();
      await flush();
      assert.equal(sends.length, 2, "the next row still started");
      assert.equal(store.getSnapshot()[0].state, "done");
      assert.equal(thrown.length, 1, "logged once, not thrown");
    } finally {
      console.error = logged;
    }
  });

  test("a send that rejects gives its slot back and leaves a retryable row", async () => {
    let calls = 0;
    const store = createUploadStore({
      send: () => (++calls === 1 ? Promise.reject(new Error("boom")) : Promise.resolve(created)),
      head: async () => PDF,
      newKey: () => "00000009-0000-4000-8000-000000000000",
      concurrency: 1,
    });
    store.add([file("l1.pdf"), file("l2.pdf")]);
    await flush();
    await flush();
    const [first, second] = store.getSnapshot();
    assert.equal(first.state, "failed");
    assert.equal(second.state, "done", "the next row got the slot");
    assert.equal(store.inFlight(), 0);
    store.retry(first.id);
    await flush();
    assert.equal(store.getSnapshot()[0].state, "done");
  });

  test("signing in again as the same account keeps the rows, files and keys (follow-up 320)", async () => {
    const { store, sends } = harness();
    store.claim("tenant:t1/actor:u1");
    store.add([file("f.pdf")]);
    await flush();
    sends[0].resolve({ ...lost, message: "Sign in again.", retryable: false, signIn: true });
    await flush();
    const [row] = store.getSnapshot();
    assert.equal(row.state, "refused");
    assert.equal(row.signIn, true);
    store.retry(row.id);
    await flush();
    assert.equal(sends.length, 1, "no retry before signing in again");
    // The "Sign in" button's round trip: the sign-in page (no explicit sign-out), then the inbox.
    store.claim("tenant:t1/actor:u1");
    const [back] = store.rowsFor("tenant:t1/actor:u1");
    assert.equal(back.state, "failed");
    assert.equal(back.signIn, false);
    store.retry(row.id);
    await flush();
    assert.equal(sends.length, 2);
    assert.equal(sends[1].key, sends[0].key, "the retry reuses the first key");
  });

  test("another account never sees the rows, and they are dropped when it claims (negative)", async () => {
    const { store, sends } = harness();
    store.claim("tenant:t1/actor:u1");
    store.add([file("g.pdf")]);
    await flush();
    assert.deepEqual(store.rowsFor("tenant:t1/actor:u2"), [], "hidden before the claim drops them");
    assert.deepEqual(store.rowsFor(null), [], "hidden when it isn't known who is signed in");
    store.claim("tenant:t1/actor:u2");
    assert.deepEqual(store.getSnapshot(), []);
    sends[0].resolve(created);
    await flush();
    assert.deepEqual(store.getSnapshot(), [], "a late answer can't bring a row back");
    store.add([file("h.pdf")]);
    assert.deepEqual(
      store.rowsFor("tenant:t1/actor:u2").map((r) => r.name),
      ["h.pdf"],
    );
  });

  test("rows added before anyone claimed them go to the first account that does", () => {
    const { store } = harness();
    store.add([file("i.pdf")]);
    assert.equal(store.rowsFor("tenant:t1/actor:u1").length, 1);
    store.claim("tenant:t1/actor:u1");
    assert.equal(store.getSnapshot().length, 1);
    store.forget(); // an explicit sign-out: the next claim starts afresh
    store.add([file("j.pdf")]);
    store.claim("tenant:t1/actor:u3");
    assert.equal(store.getSnapshot().length, 1);
  });

  test("the server render never has rows", () => {
    const { store } = harness();
    store.add([file("e.pdf")]);
    assert.deepEqual(store.getServerSnapshot(), []);
  });
});

describe("the sign-in page", () => {
  test("every Sign out button is the one that warns about unsent rows (follow-up 334)", async () => {
    const { readFile } = await import("node:fs/promises");
    const button = await readFile(join(ROOT, "src/components/sign-out-button.tsx"), "utf8");
    assert.match(button, /signOutWarning\(owner === null \? rows : uploadStore\.rowsFor\(owner\)\)/);
    assert.match(button, /if \(warning === null\) \{/);
    for (const path of ["src/app/sign-in/page.tsx", "src/components/account-menu.tsx"]) {
      const source = await readFile(join(ROOT, path), "utf8");
      assert.match(source, /<SignOutButton\b/, path);
      assert.doesNotMatch(source, /signOutAction/, `${path} has its own sign-out form (negative)`);
    }
  });

  test("empties the store only after an explicit sign-out, not on the sign-in-again path", async () => {
    const { readFile } = await import("node:fs/promises");
    const page = await readFile(join(ROOT, "src/app/sign-in/page.tsx"), "utf8");
    assert.match(page, /\{signedOut === "1" \? <ForgetUploads \/> : null\}/);
    assert.equal(page.match(/<ForgetUploads/g).length, 1);
    const again = await readFile(join(ROOT, "src/app/sign-in/actions.ts"), "utf8");
    const action = again.slice(again.indexOf("export async function signInAgainAction"));
    assert.doesNotMatch(action.slice(0, action.indexOf("\n}\n")), /signed-out=1/);
  });
});
