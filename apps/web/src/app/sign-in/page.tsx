import type { Metadata } from "next";
import { Suspense } from "react";

import { SignOutButton } from "@/components/sign-out-button";
import { Timestamp } from "@/components/timestamp";
import { readAccount } from "@/lib/account";
import { currentSession } from "@/lib/auth";
import { accountKey } from "@/lib/whoami";

import { ForgetUploads } from "./forget-uploads";
import { SignInForm } from "./sign-in-form";

export const metadata: Metadata = { title: "Sign in · Intake" };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

type Search = Record<string, string | string[] | undefined>;

function one(value: string | string[] | undefined): string | undefined {
  return typeof value === "string" ? value : undefined;
}

/** Signed in: who, where and until when, with sign-out. Otherwise the form. */
async function SignInState({ searchParams }: { searchParams: Promise<Search> }) {
  const search = await searchParams;
  const session = await currentSession();
  const signedOut = one(search["signed-out"]);
  if (session === "unavailable") {
    return (
      <p role="alert">
        Can’t check your session: the Intake API didn’t answer. Start it with{" "}
        <code>uv run intake-api</code> in <code>apps/api</code>, then reload.
      </p>
    );
  }
  if (session !== null) {
    return (
      <>
        {signedOut === "failed" ? (
          <p role="alert">
            Sign-out failed: the Intake API couldn’t be told, so you’re still signed in. Try again.
          </p>
        ) : null}
        <section
          aria-labelledby="signed-in"
          className="flex flex-col gap-3 rounded-panel border border-border bg-surface px-4 py-4"
        >
          <h2 id="signed-in" className="text-heading font-semibold">
            Signed in
          </h2>
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
            <dt className="text-muted">Email</dt>
            <dd>{session.email}</dd>
            <dt className="text-muted">Workspace</dt>
            <dd className="font-mono">{session.tenant_id}</dd>
            <dt className="text-muted">Session ends</dt>
            <dd>
              <Timestamp iso={session.expires_at} />
            </dd>
          </dl>
          {/* The account whose unsent upload rows the warning counts (follow-up 334). */}
          <SignOutButton owner={accountKey(await readAccount())} />
        </section>
      </>
    );
  }
  const workspace = one(search.workspace) ?? "";
  return (
    <>
      {/* An explicit sign-out ends this tab's upload rows (follow-up 316); signing in again
          after a refused session keeps them for the same account (follow-up 320). */}
      {signedOut === "1" ? <ForgetUploads /> : null}
      {signedOut === "1" ? <p role="status">You’re signed out.</p> : null}
      {one(search.session) === "ended" ? (
        <p role="status">The Intake API refused your session (it may have expired). Sign in again.</p>
      ) : null}
      <SignInForm workspace={UUID.test(workspace) ? workspace : ""} />
    </>
  );
}

export default function SignInPage({ searchParams }: PageProps<"/sign-in">) {
  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-6 px-6 py-8">
      <div className="flex flex-col gap-1">
        <h1 className="text-title font-semibold tracking-tight">Sign in</h1>
        <p className="text-muted">
          Accounts are created by an operator with <code>intake-users</code>. Without signing in,
          a local API serves only its development workspace.
        </p>
      </div>
      <Suspense
        fallback={
          <p role="status" className="text-muted">
            Checking your session…
          </p>
        }
      >
        <SignInState searchParams={searchParams} />
      </Suspense>
    </main>
  );
}
