import { repoCommit } from "@/lib/showcase";
import { shortCommit, type Snapshot } from "@/lib/snapshot";
import { sourceTreeDirty } from "@/lib/snapshot-tree";

const DATE = new Intl.DateTimeFormat("en-GB", {
  year: "numeric",
  month: "short",
  day: "numeric",
  timeZone: "UTC",
});

/**
 * On every showcase page: which snapshot the page shows and from which commit, so nothing on the
 * page reads as live. A test fixture says so first, in words.
 */
export function RecordedBanner({ snapshot }: { snapshot: Snapshot }) {
  const commit = snapshot.source.commit;
  const link = repoCommit(commit);
  const date = new Date(snapshot.exported_at);
  return (
    <section
      aria-label="About this snapshot"
      className="border-b border-border bg-selected"
    >
      <p className="mx-auto w-full max-w-content px-6 py-2 text-small">
        {snapshot.test_fixture ? (
          <strong className="font-semibold">
            Test fixture: synthetic data, not results.{" "}
          </strong>
        ) : null}
        Recorded snapshot <span className="font-mono">{snapshot.snapshot_id}</span> from{" "}
        <time dateTime={snapshot.exported_at}>{DATE.format(date)}</time>, commit{" "}
        {link ? (
          <a href={link} className="font-mono">
            {shortCommit(commit)}
          </a>
        ) : (
          <span className="font-mono">{shortCommit(commit)}</span>
        )}
        {sourceTreeDirty(snapshot.source) ? " (with uncommitted changes)" : ""}. A static copy: nothing
        here is live, and nothing can be changed.
      </p>
    </section>
  );
}
