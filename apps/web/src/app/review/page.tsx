import type { Metadata } from "next";
import { cookies } from "next/headers";
import { Suspense } from "react";

import { REVIEWER_COOKIE, isReviewerName } from "@/lib/reviewer";

import { ReviewWorkbench } from "./review-workbench";

export const metadata: Metadata = { title: "Review · Intake" };

/** The reviewer name this browser used last; the page itself calls no API, so it loads even
 * when the API is down and says so on the first action. */
async function Workbench() {
  const saved = (await cookies()).get(REVIEWER_COOKIE)?.value;
  return <ReviewWorkbench initialReviewer={isReviewerName(saved) ? saved : ""} />;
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
