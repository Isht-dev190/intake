import type { Metadata } from "next";
import Link from "next/link";

import { snapshot, snapshotDocuments } from "@/lib/snapshot";

import { InboxTable } from "./inbox-table";

export const metadata: Metadata = { title: "Documents · Intake showcase" };

/** The inbox, recorded: every document in the snapshot, newest first, with find-on-page. */
export default function ShowcaseDocumentsPage() {
  const docs = snapshotDocuments();
  const { dataset, test_fixture: fixture } = snapshot();
  return (
    <main className="mx-auto flex w-full max-w-content flex-col gap-6 px-6 py-6">
      <div className="flex flex-col gap-1">
        <h1 className="text-title font-semibold tracking-tight">Documents</h1>
        <p className="text-muted">
          All {docs.length} {docs.length === 1 ? "document" : "documents"} in this snapshot, newest
          first. The app’s saved views and filters need a live API, so this copy lists everything
          on one page.
          {fixture
            ? " These are synthetic test documents, not dataset files."
            : ` Each one was checked to be a file of the public dataset, by its SHA-256 and its filename, against ${dataset.manifest_files} dataset files.`}
        </p>
        <p className="text-muted">
          Open one to see what was extracted, which rules ran and what they decided. How every
          stage ran is under <Link href="/runs">Runs</Link>.
        </p>
      </div>
      <InboxTable docs={docs} caption="Documents in the snapshot, newest first" appShortcuts={false} />
    </main>
  );
}
