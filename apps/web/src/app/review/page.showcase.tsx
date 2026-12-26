import type { Metadata } from "next";
import Link from "next/link";

import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import { snapshot, snapshotDocuments, type SnapshotReviewTask } from "@/lib/snapshot";
import { taskStatusMark } from "@/lib/status";

export const metadata: Metadata = { title: "Review · Intake showcase" };

/** An edit's value as text: JSON values are untrusted document data, rendered as text only. */
function value(v: unknown): string {
  if (v === null || v === undefined) return "(absent)";
  return typeof v === "string" ? v : JSON.stringify(v);
}

/** The recorded review tasks (follow-up 125): status, decision time and each field edit. */
function TaskList({ tasks, names }: { tasks: SnapshotReviewTask[]; names: Map<string, string> }) {
  if (tasks.length === 0) {
    return <p className="text-muted">No review task was recorded for these documents.</p>;
  }
  return (
    <ul className="flex flex-col gap-3">
      {tasks.map((t) => (
        <li key={t.id} className="flex flex-col gap-1">
          <p className="flex flex-wrap items-baseline gap-2">
            <StatusMark mark={taskStatusMark(t.status)} />
            <Link href={`/documents/${t.document_id}`} className="break-all">
              {names.get(t.document_id) ?? t.document_id}
            </Link>
            <span className="text-small text-muted">
              generation {t.generation}
              {t.decided_at ? (
                <>
                  , decided <Timestamp iso={t.decided_at} />
                </>
              ) : null}
            </span>
          </p>
          {t.edits.length > 0 ? (
            <table className="text-small">
              <caption className="sr-only">Field edits made in review</caption>
              <thead>
                <tr>
                  <th scope="col" className="pr-4 text-left font-medium">
                    Field
                  </th>
                  <th scope="col" className="pr-4 text-left font-medium">
                    Before
                  </th>
                  <th scope="col" className="text-left font-medium">
                    After
                  </th>
                </tr>
              </thead>
              <tbody>
                {t.edits.map((e, i) => (
                  <tr key={`${t.id}-${i}`}>
                    <td className="pr-4 font-mono">{e.field_path}</td>
                    <td className="pr-4 font-mono break-all">{value(e.old_value)}</td>
                    <td className="font-mono break-all">{value(e.new_value)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <p className="text-small text-muted">
              {t.corrected ? "Corrected in review." : "No field was changed."}
            </p>
          )}
        </li>
      ))}
    </ul>
  );
}

/** The review queue can't run on a static copy: what it does, and which documents waited for it. */
export default function ShowcaseReviewPage() {
  const documents = snapshotDocuments();
  const waiting = documents.filter((d) => d.position === "needs_review");
  const names = new Map(documents.map((d) => [d.id, d.filename]));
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
      </section>
      <section aria-labelledby="tasks-heading" className="flex flex-col gap-2">
        <h2 id="tasks-heading" className="text-heading font-semibold">
          Review tasks in this snapshot
        </h2>
        <p className="text-small text-muted">{review.reason}</p>
        <TaskList tasks={review.tasks} names={names} />
      </section>
    </main>
  );
}
