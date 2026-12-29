#!/usr/bin/env node
/**
 * Tests for the mail intake screen's data (src/app/integrations/imap/imap-status.ts; follow-up
 * 197): `GET /integrations/imap` read defensively, each mailbox's mark in words, the API's
 * action words with their commands as code. No API is involved.
 *
 * Usage: node --test scripts/imap-status.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, test } from "node:test";

import {
  codeSpans,
  mailboxMark,
  needsAttention,
  parseImapStatus,
  sentence,
  sessionRefused,
} from "../src/app/integrations/imap/imap-status.ts";

const MAILBOX = {
  name: "receipts",
  status: "active",
  consecutive_failures: 0,
  last_error_class: null,
  cursor_resets: 0,
  messages_taken: 3,
  messages_refused: 1,
  documents_created: 2,
  next_poll_at: "2026-12-29T10:00:00Z",
  last_polled_at: "2026-12-29T09:55:00Z",
  last_success_at: "2026-12-29T09:55:00Z",
  created_at: "2026-12-27T09:00:00Z",
  overdue: false,
  action: null,
};

describe("parseImapStatus", () => {
  test("the route's answer, as imap.py's ImapStatus sends it", () => {
    const status = parseImapStatus({ mailboxes: [MAILBOX], action: null });
    assert.deepEqual(status, { mailboxes: [MAILBOX], action: null });
  });
  test("no mailbox: the list is empty and the API's action kept", () => {
    const action = "no mailbox is configured for this tenant (docs/runbooks/imap.md)";
    assert.deepEqual(parseImapStatus({ mailboxes: [], action }), { mailboxes: [], action });
  });
  test("anything without the shape is unreadable, never a made-up state (negative)", () => {
    assert.equal(parseImapStatus(null), null);
    assert.equal(parseImapStatus({ action: null }), null);
    assert.equal(parseImapStatus({ mailboxes: [{ ...MAILBOX, status: "paused" }] }), null);
    assert.equal(parseImapStatus({ mailboxes: [{ ...MAILBOX, messages_taken: -1 }] }), null);
    assert.equal(parseImapStatus({ mailboxes: [{ ...MAILBOX, documents_created: "2" }] }), null);
    assert.equal(parseImapStatus({ mailboxes: [{ ...MAILBOX, name: "" }] }), null);
  });
  test("unknown fields are dropped: a server, account or password never reaches the page", () => {
    const leaky = { ...MAILBOX, server: "imap.example.test", username: "u", password: "p" };
    const [m] = parseImapStatus({ mailboxes: [leaky], action: null }).mailboxes;
    assert.deepEqual(Object.keys(m).sort(), Object.keys(MAILBOX).sort());
  });
  test("the page's fields are the API's MailboxOut fields", () => {
    const py = readFileSync(new URL("../../api/src/intake_api/imap.py", import.meta.url), "utf8");
    const model = py.slice(py.indexOf("class MailboxOut(BaseModel):"), py.indexOf("class ImapStatus"));
    const fields = [...model.matchAll(/^ {4}([a-z_]+): /gm)].map((m) => m[1]).sort();
    assert.deepEqual(fields, Object.keys(MAILBOX).sort());
  });
});

describe("mailbox marks", () => {
  test("each state has its own symbol and words, not only a colour", () => {
    const marks = [
      mailboxMark({ status: "active", overdue: false }),
      mailboxMark({ status: "active", overdue: true }),
      mailboxMark({ status: "failed", overdue: false }),
    ];
    assert.deepEqual(
      marks.map((m) => m.label),
      ["Active", "Overdue: not polled on time", "Polling stopped"],
    );
    assert.equal(new Set(marks.map((m) => m.symbol)).size, 3);
  });
  test("a stopped or overdue mailbox needs a person; an active one doesn't (negative)", () => {
    assert.equal(needsAttention({ status: "failed", overdue: false }), true);
    assert.equal(needsAttention({ status: "active", overdue: true }), true);
    assert.equal(needsAttention({ status: "active", overdue: false }), false);
  });
});

describe("sessionRefused", () => {
  test("401 and 403 offer Sign in; anything else is the error page (negative)", () => {
    assert.equal(sessionRefused(401), true);
    assert.equal(sessionRefused(403), true);
    for (const status of [null, 404, 500, 503]) assert.equal(sessionRefused(status), false);
  });
  test("the page catches only that refusal and rethrows the rest", () => {
    const page = readFileSync(new URL("../src/app/integrations/imap/page.tsx", import.meta.url), "utf8");
    assert.match(page, /if \(!\(error instanceof ApiError\) \|\| !sessionRefused\(error\.status\)\) throw error;/);
    assert.match(page, /<SignInAgain \/>/);
  });
});

describe("action words", () => {
  test("a backticked command is code", () => {
    assert.deepEqual(
      codeSpans("fix it, then run `python -m intake_api.imap retry receipts` (docs/runbooks/imap.md)"),
      [
        { code: false, text: "fix it, then run " },
        { code: true, text: "python -m intake_api.imap retry receipts" },
        { code: false, text: " (docs/runbooks/imap.md)" },
      ],
    );
  });
  test("an unpaired backtick starts no code span (negative)", () => {
    assert.deepEqual(codeSpans("a `b` c `d"), [
      { code: false, text: "a " },
      { code: true, text: "b" },
      { code: false, text: " c `d" },
    ]);
    assert.deepEqual(codeSpans("plain"), [{ code: false, text: "plain" }]);
  });
  test("the API's words read as a sentence", () => {
    assert.equal(sentence("no mailbox is configured (docs/runbooks/imap.md)"), "No mailbox is configured (docs/runbooks/imap.md).");
    assert.equal(sentence("is the poller running?"), "Is the poller running?");
    assert.equal(sentence("  "), "");
  });
});
