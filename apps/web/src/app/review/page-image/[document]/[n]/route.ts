/**
 * One page image for the review screen (U4), relayed from GET /documents/{id}/pages/{n}/image
 * with this request's session (../../../page-images-api.ts), so the API makes its one tenant
 * check and the browser never learns the API URL or reaches the object store.
 *
 * The response is typed `image/png` only when the API said so (it types by the artefact's kind,
 * never by the request); anything else is refused, so a stored file can never be served as a
 * page this origin would run. The bytes are streamed through, never buffered or logged.
 */

import type { NextRequest } from "next/server";

import { imageCacheControl, parseImageRequest } from "@/lib/pageImage";

import { ETAG, fetchPageImage } from "../../../page-images-api";

const PNG = "image/png";

function imageHeaders(etag: string | null, cacheControl: string | null): Headers {
  const headers = new Headers({
    // As the API sends it: kept by this browser only, never by a shared cache; revalidated
    // each time when it comes from an earlier generation's parse (follow-up 920).
    "cache-control": imageCacheControl(cacheControl),
    "x-content-type-options": "nosniff",
    "content-disposition": "inline",
    "content-security-policy": "default-src 'none'; sandbox",
    "cross-origin-resource-policy": "same-origin",
  });
  if (etag !== null && ETAG.test(etag)) headers.set("etag", etag);
  return headers;
}

function plain(status: number, text: string): Response {
  return new Response(text, {
    status,
    headers: {
      "content-type": "text/plain; charset=utf-8",
      "cache-control": "no-store",
      "x-content-type-options": "nosniff",
    },
  });
}

export async function GET(
  request: NextRequest,
  { params }: RouteContext<"/review/page-image/[document]/[n]">,
): Promise<Response> {
  const { document, n } = await params;
  const asked = parseImageRequest(document, n, request.nextUrl.searchParams.get("generation"));
  if (asked === null) return plain(404, "No such page image.");
  const res = await fetchPageImage(asked, request.headers.get("if-none-match"));
  if (res === null) return plain(502, "The Intake API didn’t answer.");
  const headers = imageHeaders(res.headers.get("etag"), res.headers.get("cache-control"));
  if (res.status === 304) return new Response(null, { status: 304, headers });
  if (res.status === 404) return plain(404, "No such page image.");
  if (!res.ok) {
    console.error(`page image: the API answered ${res.status}`);
    return plain(res.status === 503 ? 503 : 502, "The page image couldn’t be read.");
  }
  if (res.headers.get("content-type") !== PNG || res.body === null) {
    console.error("page image: the API answered with another type");
    return plain(502, "The page image couldn’t be read.");
  }
  headers.set("content-type", PNG);
  return new Response(res.body, { status: 200, headers });
}
