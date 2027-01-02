#!/usr/bin/env node
/**
 * Tests for the header's account (U9; src/lib/whoami.ts): GET /whoami read defensively, the
 * tenant's name shown only when the API sends one, and a refused session told apart from an API
 * that can't answer. They import the real TypeScript module (Node strips the types); no API is
 * involved.
 *
 * Usage: node --test scripts/whoami.test.mjs.
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { accountKey, accountLabel, accountState, parseWhoAmI } from "../src/lib/whoami.ts";

const TENANT = "0000000a-0000-4000-8000-00000000000a";
const SESSION = {
  tenant_id: TENANT,
  credential: "session",
  actor: "user:1234",
  display_name: "reviewer@example.test",
};

describe("parseWhoAmI", () => {
  test("a session names the account; without a tenant name none is shown", () => {
    const who = parseWhoAmI(SESSION);
    assert.equal(who?.displayName, "reviewer@example.test");
    assert.equal(who?.tenantName, null);
    assert.equal(accountLabel(who), "reviewer@example.test");
  });

  test("the tenant's name is shown when the API sends it, in either shape", () => {
    assert.equal(parseWhoAmI({ ...SESSION, tenant_name: "Receipts Ltd" })?.tenantName, "Receipts Ltd");
    assert.equal(parseWhoAmI({ ...SESSION, tenant: { name: "Receipts Ltd" } })?.tenantName, "Receipts Ltd");
  });

  test("a body without a tenant id, or with values of the wrong type, isn't trusted", () => {
    assert.equal(parseWhoAmI({ display_name: "x" }), null);
    assert.equal(parseWhoAmI(null), null);
    assert.equal(parseWhoAmI("tenant"), null);
    const odd = parseWhoAmI({ tenant_id: TENANT, credential: "root", display_name: 7, tenant_name: "" });
    assert.deepEqual(odd, {
      tenantId: TENANT,
      credential: null,
      actor: null,
      displayName: null,
      tenantName: null,
      uploadMaxBytes: null,
    });
    assert.equal(accountLabel(odd), "Account");
  });

  test("an over-long name is cut, so it can't stretch the header", () => {
    assert.equal(parseWhoAmI({ ...SESSION, tenant_name: "x".repeat(1000) })?.tenantName.length, 254);
  });
});

describe("accountState", () => {
  test("a 401 means the session ended: the header offers Sign in, not the account", () => {
    assert.deepEqual(accountState(401, { detail: "session expired" }), { kind: "ended" });
  });

  test("no answer, a 5xx or a body that isn't /whoami is 'unavailable', never signed out", () => {
    assert.deepEqual(accountState(null, null), { kind: "unavailable" });
    assert.deepEqual(accountState(503, { detail: "database unavailable" }), { kind: "unavailable" });
    assert.deepEqual(accountState(200, { hello: "world" }), { kind: "unavailable" });
  });

  test("a 200 with a /whoami body is signed in", () => {
    const state = accountState(200, SESSION);
    assert.equal(state.kind, "signed_in");
    assert.equal(state.who.tenantId, TENANT);
  });
});

describe("accountKey (whose upload rows these are)", () => {
  const who = (actor, displayName) => ({
    kind: "signed_in",
    who: { tenantId: "t1", credential: "session", actor, displayName, tenantName: null },
  });
  test("a signed-in account is its tenant and actor, else its email", () => {
    assert.equal(accountKey(who("u1", "a@example.test")), "tenant:t1/actor:u1");
    assert.equal(accountKey(who(null, "a@example.test")), "tenant:t1/actor:a@example.test");
    assert.notEqual(accountKey(who("u1", null)), accountKey(who("u2", null)));
  });
  test("no session is one fixed key; an ended session or no answer is unknown (negative)", () => {
    assert.equal(accountKey({ kind: "signed_out" }), "signed-out");
    assert.equal(accountKey({ kind: "ended" }), null);
    assert.equal(accountKey({ kind: "unavailable" }), null);
  });
});
