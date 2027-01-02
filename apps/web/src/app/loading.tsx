/**
 * The overview's loading state while its shell streams in (each panel then shows its own
 * "Counting…" or "Loading…" line). It sits at the root, so it is also shown for any page
 * without a loading state of its own: the words say nothing about one page.
 */
export default function Loading() {
  return (
    <main className="mx-auto flex w-full max-w-content flex-col gap-4 px-6 py-8">
      <p role="status" className="text-muted">
        Loading from the Intake API…
      </p>
    </main>
  );
}
