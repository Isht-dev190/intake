"use client";

import { useEffect } from "react";

import { buttonClass } from "@/components/controls";

/** The status read failed: the API (or its database) is down, or it has no Drive routes. */
export default function DriveError({ error, retry }: { error: unknown; retry: () => void }) {
  useEffect(() => {
    console.error(error);
  }, [error]);
  const digest =
    typeof error === "object" && error !== null && "digest" in error
      ? String((error as { digest: unknown }).digest)
      : null;

  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-4 px-6 py-8">
      <h1 className="text-title font-semibold tracking-tight">Can’t load Google Drive</h1>
      <p role="alert">
        The Drive connection couldn’t be read from the Intake API. The API may be stopped, its
        database unreachable, or it may be a version without Drive intake.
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
        <button type="button" onClick={() => retry()} className={buttonClass}>
          Try again
        </button>
      </div>
    </main>
  );
}
