import type { Metadata } from "next";
import Link from "next/link";
import type { ReactNode } from "react";

import { snapshot } from "@/lib/snapshot";

import { AccuracyPanel } from "./accuracy-panel";
import { SummaryPanel } from "./summary-panel";
import { ModelCallsTable, StageRunsTable } from "./tables";

export const metadata: Metadata = { title: "Runs · Intake showcase" };

function Panel({ id, title, aside, children }: { id: string; title: string; aside?: ReactNode; children: ReactNode }) {
  return (
    <section aria-labelledby={id} className="flex flex-col gap-3">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 id={id} className="text-heading font-semibold">
          {title}
        </h2>
        {aside}
      </div>
      {children}
    </section>
  );
}

/** The runs dashboard, recorded: the summary and every stage run and model call exported. */
export default function ShowcaseRunsPage() {
  const { runs } = snapshot();
  return (
    <main className="mx-auto flex w-full max-w-content flex-col gap-8 px-6 py-6">
      <div className="flex flex-col gap-1">
        <h1 className="text-title font-semibold tracking-tight">Runs</h1>
        <p className="text-muted">
          What the pipeline did, from its own records as they stood when the snapshot was taken:
          every stage attempt and every model call of the documents in it. Filters and paging need
          a live API, so each table lists all of its rows.
        </p>
      </div>
      <Panel
        id="summary-heading"
        title="Summary"
        aside={<span className="text-small text-muted">Computed by the database when the snapshot was exported.</span>}
      >
        <SummaryPanel summary={runs.summary} />
      </Panel>
      <Panel id="stage-runs-heading" title="Stage runs" aside={<span className="text-small text-muted">Newest first.</span>}>
        {runs.stages.length === 0 ? (
          <p className="text-muted">No stage run was recorded in this snapshot.</p>
        ) : (
          <StageRunsTable runs={runs.stages} caption="Stage runs in the snapshot, newest first" />
        )}
      </Panel>
      <Panel
        id="model-calls-heading"
        title="Model calls"
        aside={<span className="text-small text-muted">Newest first; the model’s output is on each document’s page.</span>}
      >
        {runs.models.length === 0 ? (
          <p className="text-muted">
            No model call was recorded in this snapshot. Each{" "}
            <Link href="/documents">document</Link>’s page shows how it was extracted, if it was.
          </p>
        ) : (
          <ModelCallsTable calls={runs.models} caption="Model calls in the snapshot, newest first" />
        )}
      </Panel>
      <Panel id="accuracy-heading" title="Accuracy">
        {/* No eval run is recorded yet (lib/runs.ts EvalRunSummary), so this is always empty. */}
        <AccuracyPanel runs={[]} />
      </Panel>
    </main>
  );
}
