"use client";

import { useEffect } from "react";

import { buttonClass } from "@/components/controls";

import "./globals.css";

function digestOf(error: unknown): string | null {
  return typeof error === "object" && error !== null && "digest" in error
    ? String((error as { digest: unknown }).digest)
    : null;
}

/**
 * The root layout itself failed (every other page error has its own `error.tsx`). Reported to
 * Sentry when it is on (S7.1): the error's type and stack, and its digest as a tag, never its
 * message (lib/sentry-scrub.ts). This page replaces the root layout, so it has its own
 * `<html>` and `<body>` and follows the system colour scheme.
 */
export default function GlobalError({ error, retry }: { error: unknown; retry: () => void }) {
  const digest = digestOf(error);
  useEffect(() => {
    console.error(error);
    // Only a build with a web DSN loads the SDK here (inlined at build, lib/sentry.ts); one
    // without it never fetches Sentry code in the browser.
    if (!process.env.NEXT_PUBLIC_INTAKE_SENTRY_DSN) return;
    void import("@sentry/nextjs").then((Sentry) => {
      Sentry.withScope((scope) => {
        if (digest !== null) scope.setTag("digest", digest);
        Sentry.captureException(error);
      });
    });
  }, [error, digest]);

  return (
    <html lang="en" className="h-full antialiased">
      <body className="min-h-full flex flex-col text-body">
        <title>Intake: something went wrong</title>
        <main className="mx-auto flex w-full max-w-prose flex-col gap-4 px-6 py-8">
          <h1 className="text-title font-semibold tracking-tight">Something went wrong</h1>
          <p role="alert">
            This page couldn’t be shown. Try again; if it keeps failing, restart the web server.
          </p>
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
      </body>
    </html>
  );
}
