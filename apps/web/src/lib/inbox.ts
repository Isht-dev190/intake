/**
 * The inbox's URL state: filters, saved views and the keyset page trail. All of it lives in
 * the query string, so a view is a link that can be bookmarked or shared.
 *
 * The filter goes to the API (GET /documents `position` and `stage_status`, documents.py), which
 * applies it before the page is cut, so a page of a view holds that view's documents while there
 * are more, and Older pages through the filtered set (follow-up 91). A cursor belongs to the
 * filter it was issued under, so the filter stays in every page link.
 */

import type { DocumentSummary, Position, StageStatus } from "@/lib/api";

export const POSITIONS: readonly Position[] = [
  "received",
  "parsed",
  "extracted",
  "validated",
  "needs_review",
  "accepted",
  "rejected",
  "delivered",
];

export const STAGE_STATUSES: readonly StageStatus[] = ["ok", "retrying", "waiting", "dead"];

/** documents.py list_documents: `limit` is 1..200. */
export const PAGE_SIZE = 50;

/** How many earlier cursors the Previous link remembers; older pages are reached via Newest. */
const TRAIL_MAX = 30;
/** The first page has no cursor; the trail names it with a word no cursor can be. */
const FIRST_PAGE = "first";
// documents.py `_cursor`: base64url without padding of `{iso timestamp}_{uuid}`.
const CURSOR = /^[A-Za-z0-9_-]{1,200}$/;

export type Filter = { position: Position | null; status: StageStatus | null };

export type View = { id: string; label: string; filter: Filter };

/** Saved views (D15): presets of the filter, listed beside the table and in the palette. */
export const VIEWS: readonly View[] = [
  { id: "all", label: "All documents", filter: { position: null, status: null } },
  { id: "needs-review", label: "Needs review", filter: { position: "needs_review", status: null } },
  { id: "waiting", label: "Waiting", filter: { position: null, status: "waiting" } },
  { id: "retrying", label: "Retrying", filter: { position: null, status: "retrying" } },
  { id: "failed", label: "Failed", filter: { position: null, status: "dead" } },
  { id: "rejected", label: "Rejected", filter: { position: "rejected", status: null } },
  { id: "delivered", label: "Delivered", filter: { position: "delivered", status: null } },
];

export type InboxQuery = {
  filter: Filter;
  /** The `before` cursor of this page; null on the newest page. */
  before: string | null;
  /** Cursors of the pages before this one, oldest first; FIRST_PAGE stands for the newest. */
  trail: string[];
};

type Params = Record<string, string | string[] | undefined>;

function one(params: Params, key: string): string | null {
  const value = params[key];
  return typeof value === "string" && value !== "" ? value : null;
}

function member<T extends string>(values: readonly T[], value: string | null): T | null {
  return value !== null && (values as readonly string[]).includes(value) ? (value as T) : null;
}

/** Query params are untrusted input: anything unknown is dropped, never passed to the API. */
export function parseInboxQuery(params: Params): InboxQuery {
  const before = one(params, "before");
  const trail = (one(params, "trail") ?? "")
    .split(".")
    .filter((c) => c === FIRST_PAGE || CURSOR.test(c))
    .slice(-TRAIL_MAX);
  return {
    filter: {
      position: member(POSITIONS, one(params, "position")),
      status: member(STAGE_STATUSES, one(params, "status")),
    },
    before: before !== null && CURSOR.test(before) ? before : null,
    trail: before !== null && CURSOR.test(before) ? trail : [],
  };
}

export function isFiltered(filter: Filter): boolean {
  return filter.position !== null || filter.status !== null;
}

/** The GET /documents query for a page of the inbox: its cursor, size and filter. */
export function documentsParams(query: InboxQuery, limit = PAGE_SIZE): URLSearchParams {
  const params = new URLSearchParams({ limit: String(limit) });
  if (query.before) params.set("before", query.before);
  if (query.filter.position) params.set("position", query.filter.position);
  if (query.filter.status) params.set("stage_status", query.filter.status);
  return params;
}

/** A second check on the API's answer: an older API that ignores the filter shows no strays. */
export function matches(doc: DocumentSummary, filter: Filter): boolean {
  return (
    (filter.position === null || doc.position === filter.position) &&
    (filter.status === null || doc.stage_status === filter.status)
  );
}

export function activeView(filter: Filter): View | null {
  return (
    VIEWS.find(
      (v) => v.filter.position === filter.position && v.filter.status === filter.status,
    ) ?? null
  );
}

function href(filter: Filter, before: string | null, trail: string[]): string {
  const params = new URLSearchParams();
  if (filter.position) params.set("position", filter.position);
  if (filter.status) params.set("status", filter.status);
  if (before) {
    params.set("before", before);
    if (trail.length > 0) params.set("trail", trail.slice(-TRAIL_MAX).join("."));
  }
  const query = params.toString();
  return query === "" ? "/documents" : `/documents?${query}`;
}

/** The newest page of a filter. */
export function viewHref(filter: Filter): string {
  return href(filter, null, []);
}

/** The next (older) page: this page's cursor joins the trail. */
export function olderHref(query: InboxQuery, nextBefore: string): string {
  return href(query.filter, nextBefore, [...query.trail, query.before ?? FIRST_PAGE]);
}

/** The previous (newer) page, or null on the newest page or past the remembered trail. */
export function newerHref(query: InboxQuery): string | null {
  if (query.before === null) return null;
  const previous = query.trail.at(-1);
  if (previous === undefined) return null;
  const before = previous === FIRST_PAGE ? null : previous;
  return href(query.filter, before, query.trail.slice(0, -1));
}

/** The first characters of a SHA-256, as git shortens commit hashes. */
export function shortSha(sha256: string): string {
  return sha256.slice(0, 12);
}
