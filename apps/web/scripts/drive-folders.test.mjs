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
    assert.match(callbackNotice("connected", "active", null)?.text ?? "", /Choose the folder/);
    assert.match(callbackNotice("connected", "active", "f_1")?.text ?? "", /still watched/);
    assert.equal(callbackNotice("connected", "active", null)?.ok, true);
    assert.equal(callbackNotice("connected", "reconnect_needed", null), null);
    assert.equal(callbackNotice("connected", null, null), null);
  });

  test("each failure code the API sends has its own words and is not a success", () => {
    const texts = new Set();
    for (const code of ["refused", "denied", "failed", "busy"]) {
      const notice = callbackNotice(code, null, null);
      assert.equal(notice?.ok, false, code);
      texts.add(notice?.text);
    }
    assert.equal(texts.size, 4);
  });

  test("anything else in the query shows nothing", () => {
    for (const param of ["Connected", "toString", "__proto__", "", undefined, ["connected"]]) {
      assert.equal(callbackNotice(param, "active", null), null, String(param));
    }
  });
});

test("the empty list says why there is no create button", () => {
  assert.match(EMPTY_LIST, /read-only/);
  assert.match(EMPTY_LIST, /Create one in Google Drive/);
});
