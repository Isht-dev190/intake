import type { Metadata } from "next";
import Link from "next/link";
import { connection } from "next/server";
import { Suspense, type ReactNode } from "react";

import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import { ApiError, get } from "@/lib/api";
import { config } from "@/lib/config";
import { VIEWS, viewHref, type View } from "@/lib/inbox";
import { countFor, parseOverview, reviewQueue, type ReviewQueue } from "@/lib/overview";
import { STAGE_OUTCOME_MARK, outcomeMark, type RunSummary, type StageRunPage } from "@/lib/runs";
import { POSITION_MARK, STAGE_STATUS_MARK, type Mark } from "@/lib/status";

import { providerMark, providerStatuses } from "./runs/evals";

export const metadata: Metadata = { title: "Overview · Intake" };

// How many of the newest stage runs the overview lists; the rest are on /runs.
const RECENT_RUNS = 5;
// The run summary's window for the provider line; provider state itself is "now" (runs.py).
const SUMMARY_HOURS = 24;

type Ready = { status: "ok" | "unavailable"; database: "ok" | "unreachable" };

/** The API's readiness probe, which holds no tenant data and needs no session. */
async function readApi(): Promise<Ready | null> {
  await connection();
  try {
    const res = await fetch(`${config.apiUrl}/healthz/ready`, {
      cache: "no-store",
      signal: AbortSignal.timeout(3000),
    });
    return (await res.json()) as Ready;
  } catch {
    return null;
  }
}

/** One line on whether the API and its database answer; the panels below say what failed. */
async function ApiStatus() {
  const ready = await readApi();
  if (ready === null) {
    return (
      <p role="alert">
        <span aria-hidden="true">○ </span>API unreachable at <code>{config.apiUrl}</code>. Start it
        with <code>uv run intake-api</code> in <code>apps/api</code>.
      </p>
    );
  }
  return (
    <p className="text-small text-muted">
      <span aria-hidden="true">{ready.status === "ok" ? "● " : "◐ "}</span>
      API {ready.status === "ok" ? "ready" : "up, database unreachable"}
    </p>
  );
}

/** One panel's read: its data, or why it failed. Anything but an API error is the page's error. */
type Loaded<T> = { ok: true; data: T } | { ok: false; message: string };

async function load<T>(path: string): Promise<Loaded<T | null>> {
  try {
    return { ok: true, data: await get<T>(path) };
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    return { ok: false, message: error.message };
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
function PanelError({ message }: { message: string }) {
  return (
    <div role="alert" className="flex flex-col gap-1">
      <p>
        <span aria-hidden="true">✗ </span>
        This panel couldn’t load from the Intake API.
      </p>
      <p className="text-small text-muted">
        {message}. Start the API with <code>uv run intake-api</code> in <code>apps/api</code>, then
        reload.
      </p>
    </div>
  );
}

function Pending({ what }: { what: string }) {
  return (
    <p role="status" className="text-muted">
      {what}
    </p>
  );
}

/** The views the overview counts, in the order a person acts on them; "All" comes last. */
const FIGURE_VIEWS = ["needs-review", "failed", "waiting", "retrying", "rejected", "delivered", "all"];

function viewMark(view: View): Mark {
  const { position, status } = view.filter;
  if (position !== null) return { ...POSITION_MARK[position], label: view.label };
  if (status !== null) return { ...STAGE_STATUS_MARK[status], label: view.label };
  return { symbol: "∑", label: view.label, tone: "muted" };
}

/** Counts by inbox view, each a link to the view it counts (U13). */
async function DocumentFigures() {
  const loaded = await load<unknown>("/overview");
  if (!loaded.ok) return <PanelError message={loaded.message} />;
  if (loaded.data === null) {
    return (
      <p role="alert">
        This Intake API has no <code>/overview</code> route: update it to see the counts. The{" "}
        <Link href="/documents">inbox</Link> still lists every document.
      </p>
    );
  }
  const overview = parseOverview(loaded.data);
  if (overview === null) {
    return <PanelError message="The Intake API sent an answer this page can’t read" />;
  }
  if (overview.documents === 0) {
    return (
      <div className="flex flex-col gap-1">
        <p>No documents yet.</p>
        <p className="text-muted">
          Send one with <code>POST /documents</code> (see the README); it appears in the{" "}
          <Link href="/documents">inbox</Link> and is counted here.
        </p>
      </div>
    );
  }
  const views = FIGURE_VIEWS.map((id) => VIEWS.find((v) => v.id === id)).filter(
    (v): v is View => v !== undefined,
  );
  const needsReview = countFor(overview, { position: "needs_review", status: null }) ?? 0;
  return (
    <div className="flex flex-col gap-3">
      <ul className="grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-7">
        {views.map((view) => {
          const n = countFor(overview, view.filter);
          const mark = viewMark(view);
          return (
            <li key={view.id}>
              <Link
                href={viewHref(view.filter)}
                className="flex h-full flex-col gap-1 rounded-panel border border-border bg-surface px-3 py-2 no-underline"
              >
                <span className="text-title font-semibold tabular-nums">
                  {n === null ? "–" : n}
                </span>
                <StatusMark mark={mark} />
                {n === null ? <span className="sr-only">: not counted by this API</span> : null}
              </Link>
            </li>
          );
        })}
      </ul>
      <ReviewQueueLine queue={reviewQueue(overview)} needsReview={needsReview} />
      <p className="text-small text-muted">
        Counted by the database <Timestamp iso={overview.countedAt} />. Reload for newer counts.
      </p>
    </div>
  );
}

function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

/**
 * The review queue's own count beside the Needs review figure (follow-up 340): how many tasks
 * the queue offers and how many of them fetch-next would hand out now. The figure above counts
 * documents; this counts tasks, so the two can differ, and the difference is said in words.
 */
function ReviewQueueLine({ queue, needsReview }: { queue: ReviewQueue; needsReview: number }) {
  const claim = (
    <Link href="/review" className="whitespace-nowrap">
      Review the oldest receipt first
    </Link>
  );
  let line: ReactNode;
  let untasked = 0;
  switch (queue.kind) {
    case "unknown":
      line = (
        <>
          <span aria-hidden="true">– </span>
          This Intake API doesn’t count review tasks, so only documents are counted here.
          {needsReview > 0 ? <> {claim}</> : null}
        </>
      );
      break;
    case "empty":
      untasked = queue.untasked;
      line = (
        <>
          <span aria-hidden="true">✓ </span>No review task is open.
        </>
      );
      break;
    case "claimed":
      untasked = queue.untasked;
      line = (
        <>
          <span aria-hidden="true">◐ </span>
          {plural(queue.open, "task is", "tasks are")} open, all held by reviewers now: none can be
          claimed until a claim lapses (15 minutes after it was taken) or a reviewer decides.
        </>
      );
      break;
    case "free":
      untasked = queue.untasked;
      line = (
        <>
          <span aria-hidden="true">! </span>
          {plural(queue.open, "task", "tasks")} open, {queue.free === queue.open ? "all" : queue.free}{" "}
          free to claim now. {claim}
        </>
      );
      break;
  }
  return (
    <section aria-labelledby="review-queue-heading" className="flex flex-col gap-1">
      <h3 id="review-queue-heading" className="font-semibold">
        Review queue
      </h3>
      <p>{line}</p>
      {untasked > 0 ? (
        <p className="text-small text-muted">
          {plural(untasked, "document", "documents")} at Needs review{" "}
          {untasked === 1 ? "has" : "have"} no task the queue offers (reprocessed since, or moved
          there without one), so {untasked === 1 ? "it isn’t" : "they aren’t"} counted as tasks.{" "}
          <Link href={viewHref({ position: "needs_review", status: null })}>List Needs review</Link>
        </p>
      ) : null}
    </section>
  );
}

/** The newest stage attempts, each linked to its document; the full table is on /runs. */
async function RecentRuns() {
  const loaded = await load<StageRunPage>(`/runs/stages?limit=${RECENT_RUNS}`);
  if (!loaded.ok) return <PanelError message={loaded.message} />;
  const runs = loaded.data?.items ?? [];
  if (runs.length === 0) {
    return <p className="text-muted">No stage run recorded yet: one appears once a document is parsed.</p>;
  }
  return (
    <ul className="flex flex-col gap-2">
      {runs.map((run) => (
        <li key={run.id} className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <StatusMark mark={outcomeMark(STAGE_OUTCOME_MARK, run.outcome)} />
          <span className="font-mono text-small">{run.stage}</span>
          <Link href={`/documents/${run.document_id}`} className="min-w-0 break-all">
            {run.filename}
          </Link>
          <span className="text-small text-muted">
            <Timestamp iso={run.started_at} />
          </span>
        </li>
      ))}
    </ul>
  );
}

/** Model provider health now (S2.3's `providers` on the run summary). Global, not this workspace's. */
async function Providers() {
  const loaded = await load<RunSummary>(`/runs/summary?hours=${SUMMARY_HOURS}`);
  if (!loaded.ok) return <PanelError message={loaded.message} />;
  const statuses = loaded.data === null ? null : providerStatuses(loaded.data);
  if (statuses === null) {
    return <p className="text-muted">This Intake API doesn’t report provider status.</p>;
  }
  if (statuses.length === 0) {
    return (
      <p>
        <StatusMark mark={{ symbol: "✓", label: "None paused", tone: "ok" }} />
        <span className="text-small text-muted"> Every provider’s calls are going through.</span>
      </p>
    );
  }
  return (
    <ul className="flex flex-col gap-1" aria-label="Model providers with a pause not yet cleared">
      {statuses.map((s) => (
        <li key={s.provider} className="flex flex-wrap items-baseline gap-x-2">
          <StatusMark mark={providerMark(s)} />
          {s.pausedUntil ? (
            <span className="text-small text-muted">
              {s.state === "paused" || s.state === null ? "until" : "pause ended"}{" "}
              <Timestamp iso={s.pausedUntil} />
            </span>
          ) : null}
          {s.reason ? <code className="text-small text-muted">{s.reason}</code> : null}
        </li>
      ))}
    </ul>
  );
}

/** U13: what needs attention, from the API's counts and runs; every figure links to its list. */
export default function Home() {
  return (
    <main className="mx-auto flex w-full max-w-content flex-col gap-8 px-6 py-8">
      <div className="flex flex-col gap-1">
        <h1 className="text-title font-semibold tracking-tight">Overview</h1>
        <p className="text-muted">
          What needs attention in this workspace, read from the database when the page loads.
        </p>
        <Suspense fallback={<Pending what="Checking the API…" />}>
          <ApiStatus />
        </Suspense>
      </div>
      <Panel
        id="documents-heading"
        title="Documents"
        aside={<Link href="/documents" className="text-small">All documents</Link>}
      >
        <Suspense fallback={<Pending what="Counting documents…" />}>
          <DocumentFigures />
        </Suspense>
      </Panel>
      <div className="grid gap-8 lg:grid-cols-2">
        <Panel
          id="runs-heading"
          title="Recent stage runs"
          aside={<Link href="/runs" className="text-small">All runs</Link>}
        >
          <Suspense fallback={<Pending what="Loading recent runs…" />}>
            <RecentRuns />
          </Suspense>
        </Panel>
        <Panel
          id="providers-heading"
          title="Model providers"
          aside={<Link href="/runs" className="text-small">Run summary</Link>}
        >
          <Suspense fallback={<Pending what="Checking provider status…" />}>
            <Providers />
          </Suspense>
        </Panel>
      </div>
    </main>
  );
}
