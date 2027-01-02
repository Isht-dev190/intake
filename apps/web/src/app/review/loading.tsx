/** The review screen's loading state (follow-up 304: no longer the overview's shared one). */
export default function Loading() {
  return (
    <main className="mx-auto flex w-full max-w-content flex-col gap-4 px-6 py-6">
      <h1 className="text-title font-semibold tracking-tight">Review</h1>
      <p role="status" className="text-muted">
        Loading the review queue from the API…
      </p>
    </main>
  );
}
