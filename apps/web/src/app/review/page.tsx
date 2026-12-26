import type { Metadata } from "next";
import { cookies } from "next/headers";
import { Suspense } from "react";

import { sessionToken } from "@/lib/auth";
import { REVIEWER_COOKIE, isReviewerName } from "@/lib/reviewer";

import { ReviewWorkbench } from "./review-workbench";

export const metadata: Metadata = { title: "Review · Intake" };

/** Signed in (a session token is present), the account is the reviewer; otherwise the name
 * this browser used last. The page itself calls no API, so it loads even when the API is down
 * and says so on the first action. */
async function Workbench() {
  if ((await sessionToken()) !== null) return <ReviewWorkbench signedIn initialReviewer="" />;
  const saved = (await cookies()).get(REVIEWER_COOKIE)?.value;
  return <ReviewWorkbench signedIn={false} initialReviewer={isReviewerName(saved) ? saved : ""} />;
}

export default function ReviewPage() {
  return (
    <main className="mx-auto flex w-full max-w-content flex-col gap-6 px-6 py-8">
      <div className="flex flex-col gap-1">
        <h1 className="text-title font-semibold tracking-tight">Review</h1>
        <p className="text-muted">
          Receipts that validation couldn’t accept, oldest first, one at a time. Check the flagged
          values against the document, correct them, then approve or reject.
        </p>
      </div>
      <Suspense
        fallback={
          <p role="status" className="text-muted">
            Loading the review screen…
          </p>
        }
      >
        <Workbench />
      </Suspense>
    </main>
  );
}
