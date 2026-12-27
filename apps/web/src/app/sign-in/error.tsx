"use client";

import { useEffect } from "react";

import { buttonClass } from "@/components/controls";

/**
 * An unexpected error on the sign-in page (follow-up 304). A wrong password, an unreachable API
 * and an ended session are shown in the page; this is for anything else.
 */
export default function SignInError({ error, retry }: { error: unknown; retry: () => void }) {
  useEffect(() => {
    console.error(error);
  }, [error]);
  const digest =
    typeof error === "object" && error !== null && "digest" in error
      ? String((error as { digest: unknown }).digest)
      : null;

  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-4 px-6 py-8">
      <h1 className="text-title font-semibold tracking-tight">Sign-in failed to load</h1>
      <p role="alert">
        The sign-in page couldn’t be shown. You haven’t been signed in or out by this.
      </p>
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
