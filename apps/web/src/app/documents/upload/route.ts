/**
 * `POST /documents/upload`: the inbox's upload (U1). The browser sends one file per request
 * with its `Idempotency-Key`; this route checks the request and forwards the file to the API's
 * `POST /documents` with the session (`lib/documents.ts`), so the API URL stays server-side.
 *
 * A route handler, not a Server Action: an action's body is capped at 1 MB and gives no upload
 * progress. Route handlers get no CSRF check from Next.js, so this one makes its own: the
 * request must come from this site's own pages (`Origin` equal to the Host, and
 * `Sec-Fetch-Site: same-origin` when the browser sends it). Without that, any page the person
 * visits could post a file to http://127.0.0.1:3000 and it would land in the dev tenant.
 *
 * `src/proxy.ts` doesn't run for this path (its matcher leaves it out: Next.js would cut a body
 * over 10 MB for the proxy, follow-up 289), so this route applies the proxy's rule itself: a
 * session cookie of the token's shape, or else a local hostname with sign-in not required.
 *
 * The file is untrusted: the API sniffs its bytes and cleans its name. This route only bounds
 * what it reads (the body length, one `file` field) and answers in plain words as JSON.
 */

import { sessionToken } from "@/lib/auth";
import { devTenantAllowed } from "@/lib/auth-cookie";
import { getUploadCap } from "@/lib/api";
import { uploadDocument, type Failure } from "@/lib/documents";
import { IDEMPOTENCY_HEADER, formatBytes, isUploadKey, uploadBodyMaxBytes } from "@/lib/upload";

import { sameOrigin } from "./same-origin";

type Refusal = {
  status: number;
  message: string;
  retryable?: boolean;
  retryAfterS?: number | null;
  /** The way on is signing in (again): the panel shows a Sign in action (follow-up 320). */
  signIn?: boolean;
};

function refuse({
  status,
  message,
  retryable = false,
  retryAfterS = null,
  signIn = false,
}: Refusal): Response {
  return Response.json({ ok: false, message, retryable, retryAfterS, signIn }, { status });
}

function failed(failure: Failure): Response {
  // An API that didn't answer is a 502 from here: this server is up, the API behind it isn't.
  return refuse({
    status: failure.status ?? 502,
    message: failure.message,
    retryable: failure.retryable,
    retryAfterS: failure.retryAfterS,
    signIn: failure.kind === "signed_out",
  });
}

export async function POST(request: Request): Promise<Response> {
  const headers = request.headers;
  if (!sameOrigin(headers)) {
    return refuse({ status: 403, message: "Uploads are accepted only from this site’s own pages." });
  }
  // The same rule `sessionHeaders()` applies, answered here as JSON: its redirect to /sign-in
  // means nothing to a script's request.
  const signedIn = (await sessionToken()) !== null;
  if (!signedIn && !devTenantAllowed(headers.get("host"))) {
    return refuse({ status: 401, message: "Sign in to upload, then try again.", signIn: true });
  }
  const key = headers.get(IDEMPOTENCY_HEADER);
  if (!isUploadKey(key)) {
    return refuse({ status: 422, message: `Send one ${IDEMPOTENCY_HEADER} (a UUID) per file.` });
  }
  const declared = Number(headers.get("content-length") ?? "NaN");
  if (!Number.isSafeInteger(declared) || declared <= 0) {
    return refuse({ status: 411, message: "The upload had no length. Nothing was sent." });
  }
  // proxy.ts doesn't run here (its matcher leaves this path out, follow-up 289), so the body is
  // the request's own, never one Next.js cut: Node reads exactly the declared length, and a
  // request without one was refused above.
  // The API's own cap (follow-up 333), asked after the checks above so a refused request makes
  // no API call; its default when the API can't say.
  const maxBytes = await getUploadCap();
  if (declared > uploadBodyMaxBytes(maxBytes)) {
    return refuse({
      status: 413,
      message: `Over the ${formatBytes(maxBytes)} this server can pass on. Nothing was sent.`,
    });
  }
  let file: FormDataEntryValue | null;
  let fields: number;
  try {
    const form = await request.formData();
    file = form.get("file");
    fields = [...form.keys()].length;
  } catch {
    return refuse({ status: 400, message: "The upload wasn’t a readable form. Nothing was sent." });
  }
  if (!(file instanceof File) || fields !== 1) {
    return refuse({ status: 422, message: "Send exactly one file in the field `file`." });
  }
  if (file.size === 0) return refuse({ status: 422, message: "The file is empty. Nothing was sent." });
  if (file.size > maxBytes) {
    return refuse({
      status: 413,
      message: `Over the ${formatBytes(maxBytes)} this server can pass on. Nothing was sent.`,
    });
  }

  const outcome = await uploadDocument(file, file.name, key);
  if (!outcome.ok) return failed(outcome.failure);
  const { document, replayed } = outcome;
  return Response.json(
    { ok: true, documentId: document.id, statusLabel: document.status_label, replayed },
    { status: replayed ? 200 : 201 },
  );
}
