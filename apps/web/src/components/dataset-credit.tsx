import { datasetAttribution } from "@/lib/attribution";
import type { Snapshot } from "@/lib/snapshot";

/** The dataset credit at the foot of every showcase page that shows CORD receipts. */
export function DatasetCredit({ snapshot }: { snapshot: Snapshot }) {
  const credit = datasetAttribution(snapshot);
  if (credit === null) return null;
  return (
    <footer className="border-t border-border">
      <p className="mx-auto w-full max-w-content px-6 py-3 text-small text-muted">
        {credit.text} (<a href={credit.licenceUrl}>{credit.licenceUrl}</a>). {credit.changes}
      </p>
    </footer>
  );
}
