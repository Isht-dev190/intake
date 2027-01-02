import Link from "next/link";

export default function ShowcaseNotFound() {
  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-4 px-6 py-8">
      <h1 className="text-title font-semibold tracking-tight">Page not found</h1>
      <p>
        This static copy has a page for each document in its snapshot and nothing else. The link
        may be mistyped, or point to a document that isn’t in this snapshot.
      </p>
      <p>
        <Link href="/documents">All documents</Link> · <Link href="/">Overview</Link>
      </p>
    </main>
  );
}
