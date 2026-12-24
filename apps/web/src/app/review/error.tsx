"use client";

import { useEffect } from "react";

/** An unexpected rendering error on the review screen (API failures are shown in the page). */
export default function ReviewError({ error, retry }: { error: unknown; retry: () => void }) {
  useEffect(() => {
    console.error(error);
  }, [error]);
  const digest =
    typeof error === "object" && error !== null && "digest" in error
      ? String((error as { digest: unknown }).digest)
      : null;

  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-4 px-6 py-8">
      <h1 className="text-title font-semibold tracking-tight">The review screen failed</h1>
      <p role="alert">Something went wrong while showing the review screen. Nothing was decided.</p>
      {digest ? (
        <p className="text-muted">
          Error reference: <code>{digest}</code> (matches the web server log).
        </p>
      ) : null}
      <div>
        <button
          type="button"
          onClick={() => retry()}
          className="rounded-control border border-border bg-surface px-3 py-1 font-medium"
        >
          Try again
        </button>
      </div>
    </main>
  );
}
