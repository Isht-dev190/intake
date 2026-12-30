import type { Metadata } from "next";
import { notFound } from "next/navigation";

import { DocumentResultView } from "@/components/document-result";
import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import { snapshotDeliveries, snapshotDocuments, snapshotResult, type SnapshotDelivery } from "@/lib/snapshot";
import type { Mark } from "@/lib/status";

export const metadata: Metadata = { title: "Document · Intake showcase" };

// One page per document in the snapshot; any other ID is the 404 page (a static export has no
// server to render it on request).
export const dynamicParams = false;

export function generateStaticParams() {
  return snapshotDocuments().map((doc) => ({ id: doc.id }));
}

const DELIVERY_MARK: Record<SnapshotDelivery["status"], Mark> = {
  pending: { symbol: "…", label: "Pending", tone: "muted" },
  delivered: { symbol: "✓", label: "Delivered", tone: "ok" },
  failed: { symbol: "↻", label: "Failed, will retry", tone: "warn" },
  dead: { symbol: "✗", label: "Gave up", tone: "danger" },
};

/** The delivery log (ADR 0018), as exported: no receiver URL, no endpoint or event IDs. */
function DeliveriesSection({ log }: { log: SnapshotDelivery[] }) {
  return (
    <section aria-labelledby="deliveries-heading" className="flex flex-col gap-2">
      <h2 id="deliveries-heading" className="text-heading font-semibold">
        Deliveries
      </h2>
      {log.length === 0 ? (
        <p className="text-muted">
          No webhook delivery was recorded for this document. A delivery is made once a receipt is
          accepted and the tenant has an endpoint.
        </p>
      ) : (
        <div className="relative overflow-x-auto rounded-panel border border-border bg-surface">
          <table className="w-full border-collapse text-left">
            <caption className="sr-only">Webhook deliveries, oldest first</caption>
            <thead className="text-muted">
              <tr className="border-b border-border">
                <th scope="col" className="px-3 py-1.5 font-medium">
                  Created
                </th>
                <th scope="col" className="px-3 py-1.5 font-medium">
                  Event
                </th>
                <th scope="col" className="px-3 py-1.5 font-medium">
                  Status
                </th>
                <th scope="col" className="px-3 py-1.5 text-right font-medium">
                  Attempts
                </th>
                <th scope="col" className="px-3 py-1.5 font-medium">
                  Last answer
                </th>
              </tr>
            </thead>
            <tbody>
              {log.map((d, i) => (
                <tr key={i} className="border-b border-border align-top last:border-b-0">
                  <th scope="row" className="px-3 py-1.5 font-normal whitespace-nowrap text-muted">
                    <Timestamp iso={d.created_at} />
                    <span className="block text-small">generation {d.generation}</span>
                  </th>
                  <td className="px-3 py-1.5 font-mono text-small">{d.event_type}</td>
                  <td className="px-3 py-1.5">
                    <StatusMark mark={DELIVERY_MARK[d.status]} />
                  </td>
                  <td className="px-3 py-1.5 text-right font-mono">{d.attempts}</td>
                  <td className="px-3 py-1.5 text-muted">
                    {d.last_status_code !== null ? `HTTP ${d.last_status_code}` : null}
                    {d.last_error_class ? (
                      <span className="block font-mono text-small">{d.last_error_class}</span>
                    ) : null}
                    {d.last_status_code === null && !d.last_error_class ? "none yet" : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

// Not `PageProps`: the showcase build has no route types for its pages (see tsconfig.showcase.json).
export default async function ShowcaseDocumentPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const result = snapshotResult(id);
  if (result === null) notFound();
  return (
    <DocumentResultView result={result} recorded>
      <DeliveriesSection log={snapshotDeliveries(id)} />
    </DocumentResultView>
  );
}
