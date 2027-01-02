#!/usr/bin/env node
/**
 * Tests for the Drive folder picker's pure parts (src/app/integrations/drive/folders.ts;
 * decision A3 of 2026-12-27). They import the real TypeScript module (Node strips the types);
 * no API or Google call is involved. Every ID and name is synthetic.
 *
 * Usage: node --test scripts/drive-folders.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import {
  EMPTY_LIST,
  FOLDER_NAME_MAX,
  REVOKE_DEADLINE_CLASS,
  callbackNotice,
  folderIdOf,
  folderLabel,
  parseFolderList,
} from "../src/app/integrations/drive/folders.ts";

describe("parseFolderList", () => {
  test("keeps well-formed folders in the API's order", () => {
    const list = parseFolderList({
      folders: [
        { id: "folderA_1", name: "Archive" },
        { id: "folderB_2", name: "receipts" },
      ],
      truncated: false,
      can_create_folder: false,
    });
    assert.deepEqual(list, {
      folders: [
        { id: "folderA_1", name: "Archive" },
        { id: "folderB_2", name: "receipts" },
      ],
      truncated: false,
      can_create_folder: false,
    });
  });

  test("drops IDs the API would refuse, nameless and repeated entries", () => {
    const list = parseFolderList({
      folders: [
        { id: "bad id'", name: "query injection" },
        { id: "folderA_1", name: "   " },
        { id: "folderB_2", name: "B" },
        { id: "folderB_2", name: "B again" },
        { id: 7, name: "not a string" },
        null,
        "folderC_3",
      ],
      truncated: true,
    });
    assert.deepEqual(list?.folders, [{ id: "folderB_2", name: "B" }]);
    assert.equal(list?.truncated, true);
    assert.equal(list?.can_create_folder, false, "absent means it can't");
  });

  test("cuts an over-long name to the API's bound", () => {
    const list = parseFolderList({
      folders: [{ id: "f_1", name: "x".repeat(500) }],
      truncated: false,
    });
    assert.equal(list?.folders[0].name.length, FOLDER_NAME_MAX);
  });

  test("anything but a folder list is refused, not guessed at", () => {
    for (const body of [null, "folders", [], { folders: "x", truncated: false }, { folders: [] }]) {
      assert.equal(parseFolderList(body), null, JSON.stringify(body));
    }
  });
});

describe("folderIdOf", () => {
  test("an ID or a Drive folder URL gives the ID", () => {
    assert.equal(folderIdOf(" folderA_1 "), "folderA_1");
    assert.equal(
      folderIdOf("https://drive.google.com/drive/u/1/folders/folderA_1?usp=sharing"),
      "folderA_1",
    );
  });

  test("other URLs and query text are refused", () => {
    for (const raw of [
      "https://evil.example/drive/folders/folderA_1",
      "http://drive.google.com/drive/folders/folderA_1",
      "folderA_1' or name contains 'x",
      "",
    ]) {
      assert.equal(folderIdOf(raw), null, raw);
    }
  });
});

describe("folderLabel", () => {
  test("a named folder shows its name and ID; an ID-only folder its ID", () => {
    assert.deepEqual(folderLabel("folderA_1", "Receipts"), {
      name: "Receipts",
      id: "folderA_1",
      text: "Receipts (folderA_1)",
    });
    assert.equal(folderLabel("folderA_1", null).text, "folderA_1");
    assert.equal(folderLabel("folderA_1", "  ").name, null);
    assert.equal(folderLabel(null, "stale name").text, "none chosen");
  });
});

describe("callbackNotice", () => {
  test("connected: only for an active connection", () => {
    assert.match(callbackNotice("connected", undefined, "active", null)?.text ?? "", /Choose the folder/);
    assert.match(callbackNotice("connected", undefined, "active", "f_1")?.text ?? "", /still watched/);
    assert.equal(callbackNotice("connected", undefined, "active", null)?.ok, true);
    assert.equal(callbackNotice("connected", undefined, "reconnect_needed", null), null);
    assert.equal(callbackNotice("connected", undefined, null, null), null);
  });

  test("each failure code the API sends has its own words and is not a success", () => {
    const texts = new Set();
    for (const code of ["refused", "denied", "failed", "busy"]) {
      const notice = callbackNotice(code, undefined, null, null);
      assert.equal(notice?.ok, false, code);
      assert.equal(notice?.reason, null, code);
      texts.add(notice?.text);
    }
    assert.equal(texts.size, 4);
  });

  test("each reason the API pairs with an outcome says what happened and keeps its code", () => {
    // drive.py `_OUTCOME`: every reason with the outcome the API sends it under.
    const pairs = {
      state: "refused",
      browser: "refused",
      expired: "refused",
      access_denied: "denied",
      google: "refused",
      no_code: "refused",
      code_refused: "refused",
      scope: "refused",
      no_refresh_token: "failed",
      unconfigured: "failed",
      unreachable: "failed",
      exchange: "failed",
      conflict: "failed",
      database: "failed",
      rate_limit: "busy",
    };
    const texts = new Set();
    for (const [reason, outcome] of Object.entries(pairs)) {
      const notice = callbackNotice(outcome, reason, null, null);
      assert.equal(notice?.ok, false, reason);
      assert.equal(notice?.reason, reason, reason);
      texts.add(notice?.text);
    }
    assert.ok(texts.size >= Object.keys(pairs).length - 1); // busy and rate_limit may share words
    assert.match(callbackNotice("refused", "expired", null, null)?.text ?? "", /expired/);
    assert.match(callbackNotice("refused", "browser", null, null)?.text ?? "", /another browser/);
  });

  test("an unknown reason, or one under another outcome, shows the outcome's words only", () => {
    const general = callbackNotice("refused", undefined, null, null);
    for (const reason of ["unconfigured", "Expired", "__proto__", "toString", "", ["state"]]) {
      const notice = callbackNotice("refused", reason, null, null);
      assert.deepEqual(notice, general, String(reason));
    }
    // A forged query can't make a failure look like a success, or name a reason on it.
    assert.equal(callbackNotice("connected", "state", "active", null)?.ok, true);
    assert.equal(callbackNotice("connected", "state", "active", null)?.reason, undefined);
  });

  test("anything else in the query shows nothing", () => {
    for (const param of ["Connected", "toString", "__proto__", "", undefined, ["connected"]]) {
      assert.equal(callbackNotice(param, "state", "active", null), null, String(param));
    }
  });
});

test("the revoke deadline class matches the API's", () => {
  assert.equal(REVOKE_DEADLINE_CLASS, "RevokeDeadline");
});

test("the empty list says why there is no create button", () => {
  assert.match(EMPTY_LIST, /read-only/);
  assert.match(EMPTY_LIST, /Create one in Google Drive/);
});
