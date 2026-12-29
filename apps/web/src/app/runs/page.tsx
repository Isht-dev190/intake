import type { Metadata } from "next";
import Form from "next/form";
import Link from "next/link";
import type { ReactNode } from "react";

import { buttonClass, inputClass } from "@/components/controls";
import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import { ApiError } from "@/lib/api";
import {
  STAGES,
  STAGE_OUTCOMES,
  STAGE_OUTCOME_MARK,
  WINDOWS,
  filterHref,
  getRunSummary,
  isFiltered,
  listEvalResults,
  listModelCalls,
  listStageRuns,
  newerHref,
  newestHref,
  olderHref,
  parseRunsQuery,
  windowLabel,
  withdrawnHref,
  type EvalResultPage,
  type ModelCallPage,
  type RunSummary,
  type RunsQuery,
  type StageRunPage,
  type Table,
} from "@/lib/runs";

import { AccuracyPanel } from "./accuracy-panel";
import { providerMark, providerStatuses, withdrawnToggleLabel } from "./evals";
import { SummaryPanel } from "./summary-panel";
import { ModelCallsTable, StageRunsTable } from "./tables";

export const metadata: Metadata = { title: "Runs · Intake" };

/** One panel's read: its data, a cursor the API refused (422), or another failure. */
type Loaded<T> = { ok: true; data: T } | { ok: false; badCursor: boolean; message: string };

async function load<T>(read: Promise<T>): Promise<Loaded<T>> {
  try {
    return { ok: true, data: await read };
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    return { ok: false, badCursor: error.status === 422, message: error.message };
  }
}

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

/** A panel whose read failed while the others loaded: the page stays usable. */
function PanelError({ failed, resetHref }: { failed: { badCursor: boolean; message: string }; resetHref: string }) {
  if (failed.badCursor) {
    return (
      <p role="alert" className="text-muted">
        That page link isn’t valid: the API refused its page cursor.{" "}
        <Link href={resetHref}>Go to the newest page</Link>.
      </p>
    );
  }
  return (
    <div role="alert" className="flex flex-col gap-1">
      <p>This panel couldn’t load from the API.</p>
      <p className="text-small text-muted">
        <code>{failed.message}</code> · <Link href={resetHref}>Try again</Link>
      </p>
    </div>
  );
}

const PAGER_LABEL: Record<Table, string> = {
  stages: "Stage run pages",
  models: "Model call pages",
  evals: "Eval result pages",
};

function Pager({ query, table, next }: { query: RunsQuery; table: Table; next: string | null }) {
  const paging = query[table];
  const newer = newerHref(query, table);
  const newest = newestHref(query, table);
  if (paging.before === null && next === null) return null;
  return (
    <nav aria-label={PAGER_LABEL[table]} className="flex gap-4">
      {paging.before !== null && newer !== newest ? <Link href={newest}>Newest</Link> : null}
      {newer ? <Link href={newer}>Newer</Link> : null}
      {next ? <Link href={olderHref(query, table, next)}>Older</Link> : null}
    </nav>
  );
}

function FilterForm({ query }: { query: RunsQuery }) {
  return (
    <Form action="/runs" className="flex flex-wrap items-end gap-3" aria-label="Filter runs">
      {/* The filters leave the accuracy panel's withdrawn view as it is. */}
      {query.withdrawn ? <input type="hidden" name="withdrawn" value="1" /> : null}
      <label className="flex flex-col gap-1">
        <span className="text-small text-muted">Summary window</span>
        <select name="hours" defaultValue={String(query.hours)} className={inputClass}>
          {WINDOWS.map((w) => (
            <option key={w.hours} value={w.hours}>
              {w.label}
            </option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-1">
        <span className="text-small text-muted">Stage</span>
        <select name="stage" defaultValue={query.stage ?? ""} className={inputClass}>
          <option value="">Any stage</option>
          {STAGES.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-1">
        <span className="text-small text-muted">Outcome</span>
        <select name="outcome" defaultValue={query.outcome ?? ""} className={inputClass}>
          <option value="">Any outcome</option>
          {STAGE_OUTCOMES.map((o) => (
            <option key={o} value={o}>
              {STAGE_OUTCOME_MARK[o].label}
            </option>
          ))}
        </select>
      </label>
      <button type="submit" className={buttonClass}>
        Apply
      </button>
      {isFiltered(query) ? (
        <Link href={filterHref(query, { stage: null, outcome: null })}>Clear filters</Link>
      ) : null}
    </Form>
  );
}

function StageRunsPanel({ query, page }: { query: RunsQuery; page: Loaded<StageRunPage> }) {
  const reset = newestHref(query, "stages");
  const filters = [query.stage, query.outcome && STAGE_OUTCOME_MARK[query.outcome].label]
    .filter(Boolean)
    .join(", ");
  let body: ReactNode;
  if (!page.ok) {
    body = <PanelError failed={page} resetHref={reset} />;
  } else if (page.data.items.length === 0) {
    body = (
      <div className="flex flex-col gap-1">
        <p className="font-medium">
          {query.stages.before
            ? "No older stage runs"
            : isFiltered(query)
              ? `No stage run matches (${filters})`
              : "No stage run yet"}
        </p>
        <p className="text-muted">
          {query.stages.before ? (
            <>
              That was the last page. <Link href={reset}>Back to the newest</Link>.
            </>
          ) : isFiltered(query) ? (
            <>
              <Link href={filterHref(query, { stage: null, outcome: null })}>Clear the filters</Link>{" "}
              to see every run.
            </>
          ) : (
            <>Every attempt of every stage appears here once a document is uploaded.</>
          )}
        </p>
        <Pager query={query} table="stages" next={null} />
      </div>
    );
  } else {
    body = (
      <>
        <StageRunsTable
          runs={page.data.items}
          caption={`Stage runs${filters ? ` (${filters})` : ""}, newest first${query.stages.before ? ", an older page" : ""}`}
        />
        <Pager query={query} table="stages" next={page.data.next_before} />
      </>
    );
  }
  return (
    <Panel
      id="stage-runs-heading"
      title="Stage runs"
      aside={
        <span className="text-small text-muted">
          Newest first{filters ? `; ${filters}` : ""}{query.stages.before ? "; an older page" : ""}. Filters apply to this table only.
        </span>
      }
    >
      {body}
    </Panel>
  );
}

function ModelCallsPanel({ query, page }: { query: RunsQuery; page: Loaded<ModelCallPage> }) {
  const reset = newestHref(query, "models");
  let body: ReactNode;
  if (!page.ok) {
    body = <PanelError failed={page} resetHref={reset} />;
  } else if (page.data.items.length === 0) {
    body = (
      <div className="flex flex-col gap-1">
        <p className="font-medium">{query.models.before ? "No older model calls" : "No model call yet"}</p>
        <p className="text-muted">
          {query.models.before ? (
            <>
              That was the last page. <Link href={reset}>Back to the newest</Link>.
            </>
          ) : (
            <>
              Each extraction call is recorded with its model, prompt hash, tokens, latency and
              cost once the extract stage runs.
            </>
          )}
        </p>
        <Pager query={query} table="models" next={null} />
      </div>
    );
  } else {
    body = (
      <>
        <ModelCallsTable
          calls={page.data.items}
          caption={`Model calls, newest first${query.models.before ? ", an older page" : ""}`}
        />
        <Pager query={query} table="models" next={page.data.next_before} />
      </>
    );
  }
  return (
    <Panel
      id="model-calls-heading"
      title="Model calls"
      aside={<span className="text-small text-muted">Newest first; the model’s output is not shown here.</span>}
    >
      {body}
    </Panel>
  );
}

/**
 * Model provider health now (S2.3's `providers` on the summary), when the API reports it: an
 * API without the field shows nothing here. Global, not this workspace's.
 */
function ProviderLine({ summary }: { summary: RunSummary }) {
  const statuses = providerStatuses(summary);
  if (statuses === null) return null;
  if (statuses.length === 0) {
    return (
      <p className="text-small">
        <StatusMark mark={{ symbol: "✓", label: "Model providers: none paused", tone: "ok" }} />
      </p>
    );
  }
  return (
    <ul className="flex flex-col gap-1 text-small" aria-label="Model providers with a pause not yet cleared">
      {statuses.map((s) => (
        <li key={s.provider} className="flex flex-wrap items-baseline gap-x-2">
          <StatusMark mark={providerMark(s)} />
          {s.pausedUntil ? (
            <span className="text-muted">
              {s.state === "paused" || s.state === null ? "until" : "pause ended"}{" "}
              <Timestamp iso={s.pausedUntil} />
            </span>
          ) : null}
          {s.reason ? <code className="text-muted">{s.reason}</code> : null}
        </li>
      ))}
    </ul>
  );
}

function SummarySection({ query, summary }: { query: RunsQuery; summary: Loaded<RunSummary> }) {
  return (
    <Panel
      id="summary-heading"
      title={`Summary · ${windowLabel(query.hours).toLowerCase()}`}
      aside={<span className="text-small text-muted">Computed by the database from the rows in the window.</span>}
    >
      {summary.ok ? <ProviderLine summary={summary.data} /> : null}
      {summary.ok ? (
        <SummaryPanel summary={summary.data} />
      ) : (
        <PanelError failed={summary} resetHref={filterHref(query, {})} />
      )}
    </Panel>
  );
}

function AccuracySection({ query, page }: { query: RunsQuery; page: Loaded<EvalResultPage> }) {
  const reset = newestHref(query, "evals");
  return (
    <Panel
      id="accuracy-heading"
      title="Accuracy"
      aside={
        <span className="text-small text-muted">
          Project-level, from published eval run records on a public dataset: the same for every
          workspace, not measured on your documents.
        </span>
      }
    >
      {page.ok ? (
        <>
          <AccuracyPanel
            runs={page.data.items}
            olderPage={query.evals.before !== null}
            withdrawn={{ shown: query.withdrawn, toggleHref: withdrawnHref(query, !query.withdrawn) }}
          />
          <Pager query={query} table="evals" next={page.data.next_before} />
        </>
      ) : (
        <>
          <PanelError failed={page} resetHref={reset} />
          {/* "Try again" keeps the withdrawn view; this is the way back to the default list. */}
          {query.withdrawn ? (
            <p className="text-small">
              <Link href={withdrawnHref(query, false)}>{withdrawnToggleLabel(true)}</Link>
            </p>
          ) : null}
        </>
      )}
    </Panel>
  );
}

export default async function RunsPage({ searchParams }: PageProps<"/runs">) {
  const query = parseRunsQuery(await searchParams);
  const [summary, stages, models, evals] = await Promise.all([
    load(getRunSummary(query)),
    load(listStageRuns(query)),
    load(listModelCalls(query)),
    load(listEvalResults(query)),
  ]);
  // Nothing loaded and not for a bad link: the API is down. error.tsx says so plainly.
  if (
    !summary.ok &&
    [stages, models, evals].every((r) => !r.ok && !r.badCursor)
  ) {
    throw new ApiError(summary.message, null);
  }

  return (
    <main className="mx-auto flex w-full max-w-content flex-col gap-8 px-6 py-6">
      <div className="flex flex-col gap-1">
        <h1 className="text-title font-semibold tracking-tight">Runs</h1>
        <p className="text-muted">
          What the pipeline did, from its own records: every stage attempt, every model call, and
          accuracy from recorded eval runs only.
        </p>
      </div>
      <FilterForm query={query} />
      <SummarySection query={query} summary={summary} />
      <StageRunsPanel query={query} page={stages} />
      <ModelCallsPanel query={query} page={models} />
      <AccuracySection query={query} page={evals} />
    </main>
  );
}
