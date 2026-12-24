import type { Metadata } from "next";
import Link from "next/link";

import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import { listDocuments } from "@/lib/api";
import { POSITION_LABEL, STAGE_STATUS_MARK } from "@/lib/status";

export const metadata: Metadata = { title: "Documents · Intake" };

export default async function DocumentsPage({ searchParams }: PageProps<"/documents">) {
  const { before } = await searchParams;
  const cursor = typeof before === "string" && before !== "" ? before : undefined;
  const page = await listDocuments(cursor);

  return (
    <main className="mx-auto flex w-full max-w-content flex-col gap-4 px-6 py-8">
      <h1 className="text-title font-semibold tracking-tight">Documents</h1>
      {page.items.length === 0 ? (
        <section aria-labelledby="empty-heading" className="flex flex-col gap-2">
          <h2 id="empty-heading" className="text-heading font-semibold">
            {cursor ? "No older documents" : "No documents yet"}
          </h2>
          <p className="text-muted">
            {cursor ? (
              <>
                That was the last page. <Link href="/documents">Back to the newest</Link>.
              </>
            ) : (
              <>
                Upload one with <code>POST /documents</code> on the API; it appears here once it is
                received.
              </>
            )}
          </p>
        </section>
      ) : (
        <>
          <div className="overflow-x-auto rounded-panel border border-border bg-surface">
            <table className="w-full border-collapse text-left">
              <caption className="sr-only">
                Documents, newest first{cursor ? " (older page)" : ""}
              </caption>
              <thead className="text-muted">
                <tr className="border-b border-border">
                  <th scope="col" className="px-3 py-2 font-medium">
                    File
                  </th>
                  <th scope="col" className="px-3 py-2 font-medium">
                    Position
                  </th>
                  <th scope="col" className="px-3 py-2 font-medium">
                    Stage status
                  </th>
                  <th scope="col" className="px-3 py-2 text-right font-medium">
                    Generation
                  </th>
                  <th scope="col" className="px-3 py-2 font-medium">
                    Created
                  </th>
                </tr>
              </thead>
              <tbody>
                {page.items.map((doc) => (
                  <tr key={doc.id} className="border-b border-border last:border-b-0">
                    <th scope="row" className="px-3 py-2 font-normal">
                      <Link href={`/documents/${doc.id}`} className="break-all">
                        {doc.filename}
                      </Link>
                    </th>
                    <td className="px-3 py-2">{POSITION_LABEL[doc.position] ?? doc.position}</td>
                    <td className="px-3 py-2">
                      <StatusMark mark={STAGE_STATUS_MARK[doc.stage_status]} />
                      {doc.failed_stage ? (
                        <span className="text-muted"> at {doc.failed_stage}</span>
                      ) : null}
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums">{doc.generation}</td>
                    <td className="px-3 py-2 whitespace-nowrap text-muted">
                      <Timestamp iso={doc.created_at} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <nav aria-label="Pages" className="flex gap-4">
            {cursor ? <Link href="/documents">Newest</Link> : null}
            {page.next_before ? (
              <Link href={`/documents?before=${encodeURIComponent(page.next_before)}`}>Older</Link>
            ) : null}
          </nav>
        </>
      )}
    </main>
  );
}
