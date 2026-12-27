"use client";

import { useEffect } from "react";

import { buttonClass } from "@/components/controls";

/**
 * An unexpected rendering error on /design (follow-up 304). An unreachable API is shown in the
 * page, in place of the live inbox row; this is for anything else.
 */
export default function DesignError({ error, retry }: { error: unknown; retry: () => void }) {
  useEffect(() => {
    console.error(error);
  }, [error]);
  const digest =
    typeof error === "object" && error !== null && "digest" in error
      ? String((error as { digest: unknown }).digest)
      : null;

  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-4 px-6 py-8">
      <h1 className="text-title font-semibold tracking-tight">The design page failed</h1>
      <p role="alert">The tokens and components page couldn’t be shown. Nothing was changed.</p>
      {digest ? (
        <p className="text-muted">
          Error reference: <code>{digest}</code> (matches the web server log).
        </p>
      ) : null}
      <div>
        <button type="button" onClick={() => retry()} className={buttonClass}>
          Try again
        </button>
      </div>
    </main>
  );
}
