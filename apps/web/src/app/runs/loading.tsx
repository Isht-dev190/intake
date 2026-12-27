export default function Loading() {
  return (
    <main className="mx-auto flex w-full max-w-content flex-col gap-4 px-6 py-6">
      <h1 className="text-title font-semibold tracking-tight">Runs</h1>
      <p role="status" className="text-muted">
        Loading runs and published eval results from the API…
      </p>
    </main>
  );
}
