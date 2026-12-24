"use client";

import { useEffect } from "react";

/** API down or failing: shown for the list and every document page under it. */
export default function DocumentsError({ error, retry }: { error: unknown; retry: () => void }) {
  useEffect(() => {
    console.error(error);
  }, [error]);
  const digest =
    typeof error === "object" && error !== null && "digest" in error
      ? String((error as { digest: unknown }).digest)
      : null;

  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-4 px-6 py-8">
      <h1 className="text-title font-semibold tracking-tight">Can’t reach the Intake API</h1>
      <p role="alert">
        The page couldn’t load its data. The API may be stopped, or its database unreachable.
      </p>
      <p className="text-muted">
        Start it with <code>uv run intake-api</code> in <code>apps/api</code>, then try again.
        {digest ? (
          <>
            {" "}
            Error reference: <code>{digest}</code> (matches the web server log).
          </>
        ) : null}
      </p>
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
