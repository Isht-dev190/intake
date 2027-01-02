import type { Metadata } from "next";
import Link from "next/link";

export const metadata: Metadata = { title: "Sign in · Intake showcase" };

/** A static copy has no accounts: say so, and what signing in does in the app. */
export default function ShowcaseSignInPage() {
  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-4 px-6 py-8">
      <h1 className="text-title font-semibold tracking-tight">Sign in</h1>
      <p>
        There is nothing to sign in to here: this site is a static, recorded copy with no API
        behind it.
      </p>
      <p className="text-muted">
        In the app, the API owns accounts and sessions: the web server keeps only the session
        token in an HttpOnly cookie and forwards it, and every API call sets the tenant from it.
        Accounts are created by an operator.
      </p>
      <p>
        <Link href="/">Back to the overview</Link>
      </p>
    </main>
  );
}
