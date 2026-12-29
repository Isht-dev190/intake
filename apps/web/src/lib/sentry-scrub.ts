/**
 * What may leave the browser and the web server for Sentry (S7.1, D24; runbook
 * docs/runbooks/sentry.md). The same rules as the API's `intake_api.observability`:
 *
 * - kept: an exception's type and stack (code, no local variables), the route, the release and
 *   environment, the error's `digest` (it matches the web server log) and trace IDs;
 * - never sent: exception messages (they can quote document text or extracted values), request
 *   bodies, cookies, query strings, headers outside `HEADER_ALLOWLIST`, the user and their IP
 *   address, `extra`, breadcrumbs (a click's element text or a URL can name a file);
 * - every string that is kept goes through `cleanText`: the API's secret patterns
 *   (`intake_api.logs.SECRET_PATTERNS`) redacted, each URL cut to its scheme and host, each
 *   path's query string cut.
 *
 * Pure functions, no Sentry import: `scripts/sentry.test.mjs` runs them under Node.
 */

export const NOT_SENT = "[not sent]";
const REDACTED = "[redacted]";

export const HEADER_ALLOWLIST: ReadonlySet<string> = new Set([
  "accept",
  "content-length",
  "content-type",
  "host",
  "x-request-id",
]);

// The API's SECRET_PATTERNS (apps/api/src/intake_api/logs.py), kept in step by hand and run
// against the same case list, apps/api/tests/data/redaction-cases.json (follow-up 158;
// scripts/sentry.test.mjs). No `u` flag, so `\b` and case folding are ASCII-only, as Python's
// `re.ASCII` makes them there; whitespace is spelled `[ \t\n\r\f\v]`, Python's ASCII `\s`.
// Before `1//` and `AQ.`: not after a letter or digit (`FAQ.` is a word, not a key), unless after
// a percent-escape (`%3DAQ.…`). No anchor before `AIza` or `ya29.`, so `%3DAIza…` is caught too.
// The four Google shapes are kept wide, failing safe: Google's documentation confirms none of
// them exactly (docs/research/2026-12-30-google-key-token-formats.md; logs.py says more).
const SECRET_PATTERNS: ReadonlyArray<readonly [RegExp, string]> = [
  [/whsec_[A-Za-z0-9+/=]+/g, `whsec_${REDACTED}`],
  [/intk_[A-Za-z0-9_]+/g, `intk_${REDACTED}`],
  [/ises_[A-Za-z0-9_-]+/g, `ises_${REDACTED}`],
  [/\bBearer[ \t\n\r\f\v]+[A-Za-z0-9._~+/=-]+/gi, `Bearer ${REDACTED}`],
  [/AIza[0-9A-Za-z_-]{35,}/g, REDACTED],
  [/ya29\.[A-Za-z0-9._-]+/g, `ya29.${REDACTED}`],
  [/(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2}))1\/\/[A-Za-z0-9._-]{20,}/g, `1//${REDACTED}`],
  [/(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2}))AQ\.[A-Za-z0-9._-]{20,}/g, `AQ.${REDACTED}`],
  [/([A-Za-z][A-Za-z0-9+.-]*:\/\/[^ \t\n\r\f\v:/@"\\]*):[^ \t\n\r\f\v/@"\\]*@/g, `$1:${REDACTED}@`],
  [
    /([?&](?:token|access_token|refresh_token|api_key|apikey|key|secret|password|sig|code|state)=)[^& \t\n\r\f\v"\\]+/gi,
    `$1${REDACTED}`,
  ],
];

// A URL anywhere in text: kept as scheme and host (and port), as the API does.
const URL = /\b([A-Za-z][A-Za-z0-9+.-]*):\/\/(?:[^\s/?#@"']*@)?([^\s/?#"']*)[^\s"']*/g;
// A path's query string or fragment (`/documents?q=…`): cut.
const PATH_TAIL = /(^|[\s"'(=])(\/[^\s?#"']*)[?#][^\s"')]*/g;

const EVENT_KEYS = new Set([
  "event_id",
  "timestamp",
  "start_timestamp",
  "level",
  "platform",
  "logger",
  "type",
  "fingerprint",
  "transaction",
  "transaction_info",
  "server_name",
  "release",
  "dist",
  "environment",
  "tags",
  "contexts",
  "exception",
  "request",
  "sdk",
  "debug_meta",
  "message",
]);
const REQUEST_KEYS = new Set(["method", "url", "headers"]);
const EXCEPTION_KEYS = new Set(["type", "module", "mechanism", "stacktrace", "thread_id"]);
const MECHANISM_KEYS = new Set(["type", "handled", "synthetic", "exception_id", "parent_id"]);
const FRAME_KEYS = new Set([
  "filename",
  "abs_path",
  "function",
  "module",
  "lineno",
  "colno",
  "in_app",
  "context_line",
  "pre_context",
  "post_context",
  "platform",
  "instruction_addr",
]);
const CONTEXTS: Readonly<Record<string, ReadonlySet<string>>> = {
  trace: new Set(["trace_id", "span_id", "parent_span_id", "op", "status", "origin"]),
  runtime: new Set(["name", "version"]),
  os: new Set(["name", "version"]),
  browser: new Set(["name", "version"]),
  response: new Set(["status_code"]),
  // The path pattern, not the request's own path (`request_path`).
  nextjs: new Set(["router_kind", "router_path", "route_type"]),
};
const SPAN_KEYS = new Set([
  "trace_id",
  "span_id",
  "parent_span_id",
  "name",
  "status",
  "is_segment",
  "start_timestamp",
  "end_timestamp",
  "links",
]);
const ATTRIBUTES = new Set([
  "http.method",
  "http.request.method",
  "http.status_code",
  "http.response.status_code",
  "http.route",
  "url.full",
  "url.scheme",
  "server.address",
  "server.port",
  "service",
]);
const ATTRIBUTE_PREFIXES = [
  "sentry.",
  "browser.",
  "network.",
  "code.",
  "thread.",
  "process.runtime.",
  "next.",
  "navigation.",
  "ui.",
  "lcp.",
  "cls.",
  "fcp.",
  "ttfb.",
  "inp.",
  "performance.",
  "resource.render_blocking_status",
];
// Inside the kept prefixes, nothing that holds a value somebody typed or sent.
const ATTRIBUTE_DENIED =
  /parameter|query|body|header|cookie|user|address|message|element|text|(^|[._])ip([._]|$)/i;

type Json = Record<string, unknown>;

function isRecord(value: unknown): value is Json {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function keep(value: unknown, keys: ReadonlySet<string>): Json {
  if (!isRecord(value)) return {};
  return Object.fromEntries(Object.entries(value).filter(([key]) => keys.has(key)));
}

function values(container: unknown): unknown[] {
  if (Array.isArray(container)) return container;
  if (isRecord(container) && Array.isArray(container.values)) return container.values;
  return [];
}

/** The secret patterns alone, as the API's `intake_api.logs.redact` applies them. */
export function redactSecrets(text: string): string {
  let clean = text;
  for (const [pattern, replacement] of SECRET_PATTERNS) {
    clean = clean.replace(pattern, replacement);
  }
  return clean;
}

/** Secrets redacted, each URL cut to scheme and host, each path's query cut. */
export function cleanText(text: string): string {
  return redactSecrets(text).replace(URL, "$1://$2").replace(PATH_TAIL, "$1$2");
}

function deepClean(value: unknown): unknown {
  if (typeof value === "string") return cleanText(value);
  if (Array.isArray(value)) return value.map(deepClean);
  if (isRecord(value)) {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, deepClean(v)]));
  }
  return value;
}

function frames(stacktrace: unknown): Json {
  const list = isRecord(stacktrace) && Array.isArray(stacktrace.frames) ? stacktrace.frames : [];
  return { frames: list.map((frame) => keep(frame, FRAME_KEYS)) };
}

/** Span and breadcrumb attributes on the allowlist. */
export function scrubAttributes(attributes: unknown): Json {
  if (!isRecord(attributes)) return {};
  const kept: Json = {};
  for (const [key, value] of Object.entries(attributes)) {
    const allowed =
      ATTRIBUTES.has(key) ||
      (ATTRIBUTE_PREFIXES.some((prefix) => key.startsWith(prefix)) && !ATTRIBUTE_DENIED.test(key));
    if (allowed) kept[key] = deepClean(value);
  }
  return kept;
}

/** The error event as it may leave: allowlists first, then every string through `cleanText`. */
export function scrubEvent<T extends object>(event: T): T {
  const clean = keep(event, EVENT_KEYS);
  clean.tags = isRecord(clean.tags) ? clean.tags : {};
  // Explicitly none, so the server infers no address either.
  clean.user = { ip_address: null };
  if ("request" in clean) {
    const request = keep(clean.request, REQUEST_KEYS);
    const headers = isRecord(request.headers) ? request.headers : {};
    request.headers = Object.fromEntries(
      Object.entries(headers).filter(([name]) => HEADER_ALLOWLIST.has(name.toLowerCase())),
    );
    clean.request = request;
  }
  if ("exception" in clean) {
    clean.exception = {
      values: values(clean.exception).map((item) => {
        const exc = keep(item, EXCEPTION_KEYS);
        if ("stacktrace" in exc) exc.stacktrace = frames(exc.stacktrace);
        if ("mechanism" in exc) exc.mechanism = keep(exc.mechanism, MECHANISM_KEYS);
        // Messages can quote document text or extracted values.
        exc.value = NOT_SENT;
        return exc;
      }),
    };
  }
  if ("contexts" in clean) {
    const contexts = isRecord(clean.contexts) ? clean.contexts : {};
    clean.contexts = Object.fromEntries(
      Object.entries(CONTEXTS)
        .filter(([name]) => name in contexts)
        .map(([name, keys]) => [name, keep(contexts[name], keys)]),
    );
  }
  if ("message" in clean) clean.message = NOT_SENT;
  const cleaned = deepClean(clean) as Json;
  cleaned.user = { ip_address: null };
  return cleaned as T;
}

// IDs in a span name (`/documents/<uuid>`, a page load's own path): one name per route, not one
// per document. As the API's `observability._NAME_IDS`.
const NAME_IDS =
  /\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|(?<![\w.:-])\d{4,}(?![\w.:-])/gi;

/** A span or segment name: `cleanText`, then each UUID or long number replaced by `[id]`. */
export function cleanName(text: string): string {
  return cleanText(text).replace(NAME_IDS, "[id]");
}

/** A streamed span: its name cleaned and its attributes on the allowlist (S7.2). */
export function scrubSpan<T extends object>(span: T): T {
  const clean = keep(span, SPAN_KEYS);
  const raw = span as Json;
  clean.name = cleanName(typeof raw.name === "string" ? raw.name : "");
  const attributes = scrubAttributes(raw.attributes);
  const segment = attributes["sentry.segment.name"];
  if (segment !== undefined) attributes["sentry.segment.name"] = cleanName(String(segment));
  clean.attributes = attributes;
  return clean as T;
}

/** Wraps a scrubber so that a failure sends nothing (an event) or nothing but a bare span. */
export function failClosed<T extends object>(
  scrub: (value: T) => T,
  fallback: (value: T) => T | null,
) {
  return (value: T): T | null => {
    try {
      return scrub(value);
    } catch {
      return fallback(value);
    }
  };
}
