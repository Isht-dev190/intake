import type { Metadata } from "next";
import Form from "next/form";
import Link from "next/link";

import { buttonClass, inputClass } from "@/components/controls";
import { readAccount } from "@/lib/account";
import { ApiError, getUploadCap, listDocumentsWith, type DocumentPage } from "@/lib/api";
import {
  POSITIONS,
  STAGE_STATUSES,
  VIEWS,
  activeView,
  documentsParams,
  isFiltered,
  matches,
  newerHref,
  olderHref,
  parseInboxQuery,
  viewHref,
  type InboxQuery,
} from "@/lib/inbox";
import { POSITION_LABEL, STAGE_STATUS_MARK } from "@/lib/status";
import { capForAccount } from "@/lib/upload";
import { accountKey } from "@/lib/whoami";

import { InboxAutoRefresh } from "./auto-refresh";
import { InboxTable } from "./inbox-table";
import { inboxFingerprint } from "./status-word";
import { UploadPanel } from "./upload-panel";

export const metadata: Metadata = { title: "Documents · Intake" };

function ViewList({ query }: { query: InboxQuery }) {
  const current = activeView(query.filter);
  return (
    // Placed in the grid's first column across both rows, after the page heading in the DOM so
    // the h1 comes first for screen readers; reading and tab order still run sidebar first.
    <nav
      aria-labelledby="views-heading"
      className="flex flex-col gap-2 md:col-start-1 md:row-span-2 md:row-start-1"
    >
      <h2 id="views-heading" className="text-small font-medium text-muted">
        Views
      </h2>
      <ul className="flex flex-col gap-1">
        {VIEWS.map((view) => {
          const here = current?.id === view.id;
          return (
            <li key={view.id}>
              <Link
                href={viewHref(view.filter)}
                aria-current={here ? "page" : undefined}
                className={`flex gap-1 rounded-control px-2 py-1 ${
                  here ? "bg-selected font-medium no-underline" : "no-underline hover:underline"
                }`}
              >
                <span aria-hidden="true" className="w-2 font-mono">
                  {here ? "›" : ""}
                </span>
                {view.label}
              </Link>
            </li>
          );
        })}
      </ul>
    </nav>
  );
}

function FilterForm({ query }: { query: InboxQuery }) {
  return (
    <Form action="/documents" className="flex flex-wrap items-end gap-3" aria-label="Filter">
      <label className="flex flex-col gap-1">
        <span className="text-small text-muted">Position</span>
        <select
          name="position"
          defaultValue={query.filter.position ?? ""}
          className={inputClass}
        >
          <option value="">Any position</option>
          {POSITIONS.map((p) => (
            <option key={p} value={p}>
              {POSITION_LABEL[p]}
            </option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-1">
        <span className="text-small text-muted">Stage status</span>
        <select name="status" defaultValue={query.filter.status ?? ""} className={inputClass}>
          <option value="">Any status</option>
          {STAGE_STATUSES.map((s) => (
            <option key={s} value={s}>
              {STAGE_STATUS_MARK[s].label}
            </option>
          ))}
        </select>
      </label>
      <button type="submit" className={buttonClass}>
        Apply
      </button>
    </Form>
  );
}

function Pager({ query, page }: { query: InboxQuery; page: DocumentPage }) {
  const newer = newerHref(query);
  if (query.before === null && page.next_before === null) return null;
  return (
    <nav aria-label="Pages" className="flex gap-4">
      {query.before !== null && newer !== viewHref(query.filter) ? (
        <Link href={viewHref(query.filter)}>Newest</Link>
      ) : null}
      {newer ? <Link href={newer}>Newer</Link> : null}
      {page.next_before ? <Link href={olderHref(query, page.next_before)}>Older</Link> : null}
    </nav>
  );
}

/** A cursor the API refused (422): a stale or hand-edited link, not an outage. */
function BadCursor({ query }: { query: InboxQuery }) {
  return (
    <section aria-labelledby="cursor-heading" className="flex flex-col gap-2">
      <h2 id="cursor-heading" className="text-heading font-semibold">
        That page link isn’t valid
      </h2>
      <p className="text-muted">
        The API refused its page cursor. <Link href={viewHref(query.filter)}>Go to the newest
        page</Link>.
      </p>
    </section>
  );
}

function Empty({ query }: { query: InboxQuery }) {
  const view = activeView(query.filter);
  if (isFiltered(query.filter) && query.before === null) {
    // The API filtered the whole inbox, not one page: nothing anywhere matches.
    return (
      <section aria-labelledby="empty-heading" className="flex flex-col gap-2">
        <h2 id="empty-heading" className="text-heading font-semibold">
          {view ? `No documents in “${view.label}”` : "No document matches the filter"}
        </h2>
        <p className="text-muted">
          No document matches. <Link href="/documents">Show all documents</Link>.
        </p>
      </section>
    );
  }
  return (
    <section aria-labelledby="empty-heading" className="flex flex-col gap-2">
      <h2 id="empty-heading" className="text-heading font-semibold">
        {query.before ? "No older documents" : "No documents yet"}
      </h2>
      <p className="text-muted">
        {query.before ? (
          <>
            That was the last page. <Link href={viewHref(query.filter)}>Back to the newest</Link>.
          </>
        ) : (
          <>
            Drop receipts on the upload area above, or choose files. API clients can send them to{" "}
            <code>POST /documents</code>; email and Drive intake land here too.
          </>
        )}
      </p>
    </section>
  );
}

export default async function DocumentsPage({ searchParams }: PageProps<"/documents">) {
  const query = parseInboxQuery(await searchParams);
  const filtered = isFiltered(query.filter);
  const view = activeView(query.filter);

  let page: DocumentPage | null = null;
  try {
    page = await listDocumentsWith(documentsParams(query));
  } catch (error) {
    // Anything else (API down, 5xx) goes to error.tsx, which says so plainly.
    if (!(error instanceof ApiError && error.status === 422)) throw error;
  }
  const docs = page ? page.items.filter((d) => matches(d, query.filter)) : [];
  // Whose upload rows this tab may show (follow-up 320's sign-in-again keeps them).
  const account = await readAccount();
  const owner = accountKey(account);
  // The API's own upload cap (follow-up 333), from the same /whoami answer when signed in.
  const maxBytes = await capForAccount(account, getUploadCap);
  // The poll asks for this same page: its filter and cursor (lib/inbox.ts parses it again).
  const search = new URLSearchParams();
  if (query.filter.position) search.set("position", query.filter.position);
  if (query.filter.status) search.set("status", query.filter.status);
  if (query.before) search.set("before", query.before);

  return (
    <main className="mx-auto grid w-full max-w-content grid-cols-1 gap-6 px-6 py-6 md:grid-cols-[var(--container-sidebar)_1fr]">
      <div className="flex min-w-0 flex-col gap-1 md:col-start-2">
        <h1 className="text-title font-semibold tracking-tight">
          {view && filtered ? view.label : "Documents"}
        </h1>
        <p className="text-muted">
          Newest first{query.before ? ", an older page" : ""}.
          {filtered ? " Only documents matching the filter, across every page." : null}
        </p>
      </div>
      <ViewList query={query} />
      <div className="flex min-w-0 flex-col gap-4 md:col-start-2">
        <UploadPanel owner={owner} maxBytes={maxBytes} />
        <FilterForm query={query} />
        <InboxAutoRefresh
          search={search.toString()}
          fingerprint={page ? inboxFingerprint(page.items, page.next_before) : "bad-cursor"}
          enabled={page !== null}
        />
        {page === null ? (
          <BadCursor query={query} />
        ) : docs.length === 0 ? (
          <>
            <Empty query={query} />
            <Pager query={query} page={page} />
          </>
        ) : (
          <>
            <InboxTable
              docs={docs}
              caption={`${view?.label ?? "Documents"}, newest first${query.before ? " (older page)" : ""}`}
            />
            <Pager query={query} page={page} />
          </>
        )}
      </div>
    </main>
  );
}
