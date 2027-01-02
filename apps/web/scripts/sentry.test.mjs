#!/usr/bin/env node
/**
 * Tests for what the web app may send to Sentry (src/lib/sentry-scrub.ts) and where its DSN
 * comes from (src/lib/sentry-env.ts). They import the real TypeScript modules (Node strips the
 * types); no Sentry SDK, no network. Secrets and document text are built at run time, so no
 * source line quotes them.
 *
 * Usage: node --test scripts/sentry.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { randomBytes, randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { describe, test } from "node:test";

import {
  NOT_SENT,
  cleanName,
  cleanText,
  failClosed,
  redactSecrets,
  scrubEvent,
  scrubSpan,
} from "../src/lib/sentry-scrub.ts";
import { sentryPublicEnv, valueFromFile, webDsnFromFile } from "../src/lib/sentry-env.ts";
import {
  apiPropagationTargets,
  hourlyBudget,
  tracesRate,
  tracesSamplerFor,
} from "../src/lib/sentry-trace.ts";

const hex = (n) => randomBytes(n).toString("hex");
const fakeDsn = () => `https://${hex(16)}@o0.ingest.invalid/${Date.now() % 100000}`;

describe("scrubEvent", () => {
  const secret = `intk_${hex(8)}`;
  const docText = `TOTAL ${randomUUID()}`;
  const fileName = `receipt-${randomUUID()}.pdf`;
  const event = {
    event_id: "e1",
    level: "error",
    transaction: "/documents/[id]",
    tags: { digest: "123" },
    user: { id: "u", email: "a@b.invalid", ip_address: "{{auto}}" },
    extra: { fileName },
    breadcrumbs: [{ message: docText }],
    request: {
      method: "POST",
      url: `http://127.0.0.1:3000/documents?q=${fileName}&token=${secret}`,
      query_string: `q=${fileName}`,
      cookies: { intake_session: secret },
      data: docText,
      headers: {
        "Content-Type": "text/plain",
        Authorization: `Bearer ${secret}`,
        Cookie: `s=${secret}`,
        "User-Agent": "test",
      },
    },
    exception: {
      values: [
        {
          type: "TypeError",
          value: `cannot read ${docText} from ${fileName}`,
          mechanism: { type: "onerror", handled: false, data: { fileName } },
          stacktrace: {
            frames: [{ filename: "app.js", lineno: 3, vars: { text: docText }, function: "f" }],
          },
        },
      ],
    },
    contexts: {
      trace: { trace_id: "t", span_id: "s", data: { fileName } },
      nextjs: { request_path: `/documents?q=${fileName}`, router_path: "/documents/[id]" },
      custom: { docText },
    },
  };

  test("drops bodies, cookies, queries, messages, user, extra and breadcrumbs", () => {
    const clean = scrubEvent(structuredClone(event));
    const sent = JSON.stringify(clean);
    for (const value of [secret, docText, fileName, "User-Agent", "Authorization", "test"]) {
      assert.equal(sent.includes(value), false, `${value} must not be sent`);
    }
    assert.deepEqual(clean.request, {
      method: "POST",
      url: "http://127.0.0.1:3000",
      headers: { "Content-Type": "text/plain" },
    });
    assert.equal(clean.exception.values[0].value, NOT_SENT);
    assert.equal(clean.exception.values[0].type, "TypeError");
    assert.deepEqual(clean.exception.values[0].stacktrace.frames[0], {
      filename: "app.js",
      lineno: 3,
      function: "f",
    });
    assert.deepEqual(clean.user, { ip_address: null });
    assert.deepEqual(Object.keys(clean.contexts).sort(), ["nextjs", "trace"]);
    assert.deepEqual(clean.tags, { digest: "123" });
    assert.equal(clean.transaction, "/documents/[id]");
  });

  test("a scrubber that throws sends nothing", () => {
    const send = failClosed(() => {
      throw new Error("boom");
    }, () => null);
    assert.equal(send(structuredClone(event)), null);
  });
});

describe("scrubSpan and cleanText", () => {
  test("a span keeps allowlisted attributes and loses URL paths and queries", () => {
    const secret = `whsec_${hex(12)}`;
    const span = scrubSpan({
      trace_id: "t",
      span_id: "s",
      name: `GET https://hooks.invalid/services/${secret}?sig=${secret}`,
      status: "ok",
      is_segment: false,
      start_timestamp: 1,
      attributes: {
        "http.request.method": "GET",
        "url.full": `https://hooks.invalid/services/${secret}`,
        "url.query": `sig=${secret}`,
        "http.request.header.authorization": `Bearer ${secret}`,
        "sentry.op": "http.client",
        "client.address": "203.0.113.7",
        "user_agent.original": "x",
      },
    });
    assert.equal(JSON.stringify(span).includes(secret), false);
    assert.equal(span.name, "GET https://hooks.invalid");
    assert.deepEqual(span.attributes, {
      "http.request.method": "GET",
      "url.full": "https://hooks.invalid",
      "sentry.op": "http.client",
    });
  });

  test("paths keep the path and lose the query", () => {
    assert.equal(cleanText("GET /documents?q=receipt.pdf"), "GET /documents");
    assert.equal(cleanText(`key ${"AIza" + hex(18).slice(0, 35)}`), "key [redacted]");
  });

  test("Google OAuth tokens and the AQ. key form are redacted (logs.py's patterns)", () => {
    assert.equal(cleanText(`a ya29.${hex(12)}_x-y.z b`), "a ya29.[redacted] b");
    assert.equal(cleanText(`a 1//0g${hex(12)}-x_y b`), "a 1//[redacted] b");
    assert.equal(cleanText(`a AQ.Zq4W${hex(12)}_x-y b`), "a AQ.[redacted] b");
    assert.equal(cleanText("a ya29.[redacted] b"), "a ya29.[redacted] b");
  });

});

// Follow-up 158: the case list apps/api/tests/test_logs.py runs against `intake_api.logs.redact`,
// so the two copies of the secret patterns are checked against each other. `<c*n>` in the file
// is the character c repeated n times. Every value in it is made up.
const REDACTION_CASES = JSON.parse(
  readFileSync(new URL("../../api/tests/data/redaction-cases.json", import.meta.url), "utf8"),
).cases;
const expand = (text) => text.replace(/<(.)\*(\d+)>/g, (_, c, n) => c.repeat(Number(n)));

describe("redactSecrets: the cases shared with logs.py", () => {
  test("the case list is there", () => {
    assert.ok(REDACTION_CASES.length > 20);
  });

  for (const { why, input, expected } of REDACTION_CASES) {
    test(why, () => {
      assert.equal(redactSecrets(expand(input)), expand(expected));
      assert.equal(redactSecrets(expand(expected)), expand(expected)); // a second pass changes nothing
    });
  }

  test("cleanText applies the same patterns first", () => {
    const key = expand("AIza<y*35>");
    assert.equal(cleanText(`k ${key} e`), "k [redacted] e");
  });
});

describe("sentryPublicEnv", () => {
  test("no DSN anywhere: Sentry is off and the defaults hold", () => {
    assert.deepEqual(sentryPublicEnv({}, null), {
      NEXT_PUBLIC_INTAKE_SENTRY_DSN: "",
      NEXT_PUBLIC_INTAKE_ENVIRONMENT: "local",
      NEXT_PUBLIC_INTAKE_RELEASE: "unknown",
      NEXT_PUBLIC_INTAKE_SENTRY_TRACES_SAMPLE_RATE: "0",
    });
  });

  test("the file gives only the web DSN, and the real environment wins", () => {
    const web = fakeDsn();
    const file = [
      "# local Sentry DSNs",
      `INTAKE_SENTRY_DSN_API=${fakeDsn()}`,
      `INTAKE_SENTRY_DSN_WEB=${web}`,
      `INTAKE_SENTRY_DSN_WORKER=${fakeDsn()}`,
    ].join("\n");
    assert.equal(webDsnFromFile(file), web);
    const fromFile = sentryPublicEnv({}, file);
    assert.equal(fromFile.NEXT_PUBLIC_INTAKE_SENTRY_DSN, web);
    assert.equal(Object.values(fromFile).some((v) => v.includes("ingest") && v !== web), false);
    // An empty variable in the real environment turns it off, whatever the file says.
    const off = sentryPublicEnv({ INTAKE_SENTRY_DSN_WEB: "" }, file);
    assert.equal(off.NEXT_PUBLIC_INTAKE_SENTRY_DSN, "");
    const other = fakeDsn();
    assert.equal(
      sentryPublicEnv({ INTAKE_SENTRY_DSN_WEB: other }, file).NEXT_PUBLIC_INTAKE_SENTRY_DSN,
      other,
    );
  });

  test("a value that is not a DSN, or a bad rate, stops the build without quoting it", () => {
    const typo = `htps://${hex(16)}@o0.ingest.invalid/1`;
    assert.throws(
      () => sentryPublicEnv({ INTAKE_SENTRY_DSN_WEB: typo }, null),
      (error) => error instanceof Error && !error.message.includes(typo),
    );
    assert.throws(() => sentryPublicEnv({ INTAKE_SENTRY_TRACES_SAMPLE_RATE: "2" }, null));
    assert.throws(() => sentryPublicEnv({ INTAKE_ENVIRONMENT: "prod uction" }, null));
  });
});

describe("tracing (S7.2)", () => {
  test("the rate comes from the environment over the file, and 0 is off", () => {
    const file = "INTAKE_SENTRY_TRACES_SAMPLE_RATE=0.25\nINTAKE_SENTRY_DSN_API=x";
    assert.equal(valueFromFile(file, "INTAKE_SENTRY_TRACES_SAMPLE_RATE"), "0.25");
    assert.equal(sentryPublicEnv({}, file).NEXT_PUBLIC_INTAKE_SENTRY_TRACES_SAMPLE_RATE, "0.25");
    assert.equal(
      sentryPublicEnv({ INTAKE_SENTRY_TRACES_SAMPLE_RATE: "0" }, file)
        .NEXT_PUBLIC_INTAKE_SENTRY_TRACES_SAMPLE_RATE,
      "0",
    );
    assert.throws(() => sentryPublicEnv({}, "INTAKE_SENTRY_TRACES_SAMPLE_RATE=-1"));
    assert.equal(tracesRate(undefined), 0);
    assert.equal(tracesRate(""), 0);
    assert.equal(tracesRate("0"), 0);
    assert.equal(tracesRate("0.5"), 0.5);
    assert.equal(tracesRate("NaN"), 0);
  });

  test("the sampler gives the rate until the hour's cap, never the parent's decision", () => {
    const budget = hourlyBudget(2);
    const sample = tracesSamplerFor(0.5, budget);
    assert.equal(sample({ parentSampled: true }), 0.5);
    const hour = 3_600_000 * 1000;
    assert.equal(budget.take(hour), true);
    assert.equal(budget.take(hour + 1), true);
    assert.equal(budget.take(hour + 2), false);
    assert.equal(budget.spent(hour + 3), true);
    assert.equal(budget.spent(hour + 3_600_000), false); // a new clock hour
    const full = hourlyBudget(0);
    assert.equal(tracesSamplerFor(1, full)(), 0);
  });

  test("trace headers go to the API's origin and nowhere else", () => {
    const [target, ...rest] = apiPropagationTargets("http://127.0.0.1:8000");
    assert.equal(rest.length, 0);
    assert.equal(target.test("http://127.0.0.1:8000/documents/x"), true);
    assert.equal(target.test("http://127.0.0.1:8000"), true);
    assert.equal(target.test("http://127.0.0.1:8001/documents"), false);
    assert.equal(target.test("http://127.0.0.1:8000.evil.invalid/"), false);
    assert.equal(target.test("https://hooks.invalid/?u=http://127.0.0.1:8000/"), false);
    assert.deepEqual(apiPropagationTargets(undefined), []);
    assert.deepEqual(apiPropagationTargets("not a url"), []);
  });

  test("a span name loses its IDs and query; unknown attributes are dropped", () => {
    const id = randomUUID();
    const fileName = `receipt-${randomUUID()}.pdf`;
    assert.equal(cleanName(`GET /documents/${id}?q=${fileName}`), "GET /documents/[id]");
    assert.equal(cleanName("GET http://127.0.0.1:8000/documents"), "GET http://127.0.0.1:8000");
    const span = scrubSpan({
      trace_id: "t",
      span_id: "s",
      name: `/documents/${id}`,
      status: "ok",
      is_segment: true,
      start_timestamp: 1,
      attributes: {
        "sentry.op": "pageload",
        "sentry.segment.name": `/documents/${id}?q=${fileName}`,
        "gen_ai.request.messages": fileName,
        "url.query": `q=${fileName}`,
        "custom.field": fileName,
        "http.request.header.cookie": "s=1",
      },
    });
    assert.equal(span.name, "/documents/[id]");
    assert.deepEqual(span.attributes, {
      "sentry.op": "pageload",
      "sentry.segment.name": "/documents/[id]",
    });
    assert.equal(JSON.stringify(span).includes(fileName), false);
    assert.equal(JSON.stringify(span).includes(id), false);
  });
});
