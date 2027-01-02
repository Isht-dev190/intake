import Link from "next/link";

export default function Loading() {
  return (
    <main className="mx-auto flex w-full max-w-content flex-col gap-4 px-6 py-8">
      <p>
        <Link href="/documents">All documents</Link>
      </p>
      <p role="status" className="text-muted">
        Loading the document’s result from the API…
      </p>
    </main>
  );
}
