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
 * The file is untrusted: the API sniffs its bytes and cleans its name. This route only bounds
 * what it reads (the body length, one `file` field) and answers in plain words as JSON.
 */

import { sessionToken } from "@/lib/auth";
import { isLocalHost, signInRequired } from "@/lib/auth-cookie";
import { uploadDocument, type Failure } from "@/lib/documents";
import {
  IDEMPOTENCY_HEADER,
  PROXY_BODY_MAX_BYTES,
  UPLOAD_MAX_BYTES,
  formatBytes,
  isUploadKey,
} from "@/lib/upload";

import { sameOrigin } from "./same-origin";

type Refusal = { status: number; message: string; retryable?: boolean; retryAfterS?: number | null };

function refuse({ status, message, retryable = false, retryAfterS = null }: Refusal): Response {
  return Response.json({ ok: false, message, retryable, retryAfterS }, { status });
}

function failed(failure: Failure): Response {
  // An API that didn't answer is a 502 from here: this server is up, the API behind it isn't.
  return refuse({
    status: failure.status ?? 502,
    message: failure.message,
    retryable: failure.retryable,
    retryAfterS: failure.retryAfterS,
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
  if (!signedIn && (signInRequired() || !isLocalHost(headers.get("host")))) {
    return refuse({ status: 401, message: "Sign in to upload: open /sign-in, then try again." });
  }
  const key = headers.get(IDEMPOTENCY_HEADER);
  if (!isUploadKey(key)) {
    return refuse({ status: 422, message: `Send one ${IDEMPOTENCY_HEADER} (a UUID) per file.` });
  }
  const declared = Number(headers.get("content-length") ?? "NaN");
  if (!Number.isSafeInteger(declared) || declared <= 0) {
    return refuse({ status: 411, message: "The upload had no length. Nothing was sent." });
  }
  // `>=`: proxy.ts passes on at most PROXY_BODY_MAX_BYTES, and Next.js then reports that length,
  // so a body of exactly that size may be a cut one.
  if (declared >= PROXY_BODY_MAX_BYTES) {
    return refuse({
      status: 413,
      message: `Over the ${formatBytes(UPLOAD_MAX_BYTES)} this server can pass on. Nothing was sent.`,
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
  if (file.size > UPLOAD_MAX_BYTES) {
    return refuse({
      status: 413,
      message: `Over the ${formatBytes(UPLOAD_MAX_BYTES)} this server can pass on. Nothing was sent.`,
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
