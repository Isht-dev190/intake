/** The /design page's loading state (follow-up 304). */
export default function Loading() {
  return (
    <main className="mx-auto flex w-full max-w-content flex-col gap-4 px-6 py-6">
      <h1 className="text-title font-semibold tracking-tight">Design tokens and components</h1>
      <p role="status" className="text-muted">
        Loading the tokens and components (the live inbox row comes from the API)…
      </p>
    </main>
  );
}
