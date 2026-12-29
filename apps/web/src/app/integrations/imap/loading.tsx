export default function Loading() {
  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-6 px-6 py-8">
      <h1 className="text-title font-semibold tracking-tight">Mail intake</h1>
      <p role="status" className="text-muted">
        Loading the mailboxes’ poll state from the API…
      </p>
    </main>
  );
}
