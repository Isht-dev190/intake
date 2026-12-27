"use client";

import { useEffect } from "react";

import { buttonClass } from "@/components/controls";

/**
 * The overview failed outside its panels (each panel reports its own API failure in place).
 * Also the boundary for any route segment without an error page of its own.
 */
export default function HomeError({ error, retry }: { error: unknown; retry: () => void }) {
  useEffect(() => {
    console.error(error);
  }, [error]);
  const digest =
    typeof error === "object" && error !== null && "digest" in error
      ? String((error as { digest: unknown }).digest)
      : null;

  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-4 px-6 py-8">
      <h1 className="text-title font-semibold tracking-tight">Something went wrong</h1>
      <p role="alert">This page couldn’t be shown. Nothing was changed.</p>
      <p className="text-muted">
        If the Intake API is stopped, start it with <code>uv run intake-api</code> in{" "}
        <code>apps/api</code>, then try again.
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
