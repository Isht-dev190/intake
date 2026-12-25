import type { Metadata } from "next";
import Link from "next/link";

import { snapshot, snapshotDocuments } from "@/lib/snapshot";

export const metadata: Metadata = { title: "Review · Intake showcase" };

/** The review queue can't run on a static copy: what it does, and which documents waited for it. */
export default function ShowcaseReviewPage() {
  const waiting = snapshotDocuments().filter((d) => d.position === "needs_review");
  const { review } = snapshot();
  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-6 px-6 py-8">
      <div className="flex flex-col gap-1">
        <h1 className="text-title font-semibold tracking-tight">Review</h1>
        <p className="text-muted">Read-only: this copy has no API, so no review can be done here.</p>
      </div>
      <section aria-labelledby="how-heading" className="flex flex-col gap-2">
        <h2 id="how-heading" className="text-heading font-semibold">
          What review is for
        </h2>
        <p>
          When the validation rules can’t confirm a value against the parsed text, the receipt
          isn’t accepted: it goes to a review queue. In the app a reviewer takes the oldest open
          task, compares the flagged values with the document, corrects them (each change is kept
          in an audit log, and the model’s output is never overwritten), then approves or rejects
          it. Approving sends it on to delivery.
        </p>
      </section>
      <section aria-labelledby="waiting-heading" className="flex flex-col gap-2">
        <h2 id="waiting-heading" className="text-heading font-semibold">
          Waiting for review in this snapshot
        </h2>
        {waiting.length === 0 ? (
          <p className="text-muted">No document in this snapshot was waiting for review.</p>
        ) : (
          <ul className="flex flex-col gap-1">
            {waiting.map((d) => (
              <li key={d.id}>
                <Link href={`/documents/${d.id}`} className="break-all">
                  {d.filename}
                </Link>
              </li>
            ))}
          </ul>
        )}
        {review.exported ? null : <p className="text-small text-muted">{review.reason}</p>}
      </section>
    </main>
  );
}
