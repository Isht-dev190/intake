import Link from "next/link";

export default function DocumentNotFound() {
  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-4 px-6 py-8">
      <h1 className="text-title font-semibold tracking-tight">Document not found</h1>
      <p>
        No document with this ID exists for this tenant. It may have been mistyped, or the link
        belongs to another environment.
      </p>
      <p>
        <Link href="/documents">All documents</Link>
      </p>
    </main>
  );
}
