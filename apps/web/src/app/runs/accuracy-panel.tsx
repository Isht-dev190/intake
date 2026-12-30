import Link from "next/link";
import type { ReactNode } from "react";

import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import { formatCount, shortHash, type EvalResult, type RateSpread } from "@/lib/runs";

import {
  emptyAccuracyTitle,
  fractionText,
  percent,
  resultMarks,
  withdrawal,
  withdrawnToggleLabel,
  type Withdrawal,
  type WithdrawnView,
} from "./evals";

const RUNNING_EVALS = "https://github.com/Isht-dev190/intake/blob/main/docs/evals/running.md";

/** The run a figure comes from, beside the figure itself (CLAUDE.md §4: every number traces). */
function RunRef({ runId }: { runId: string }) {
  return (
    <span className="font-mono text-small text-muted">
      <span className="sr-only">from run </span>
      {runId}
    </span>
  );
}

/** A rate as the record states it: the mean (and its exact fraction), the worst and best repeat
 * and their spread. */
function Rate({ rate, runId }: { rate: RateSpread | null; runId: string }) {
  if (rate === null) {
    return (
      <span className="flex flex-col">
        <span className="text-muted">Undefined: a repeat scored nothing</span>
        <RunRef runId={runId} />
      </span>
    );
  }
  return (
    <span className="flex flex-col">
      <span>
        <span className="font-mono">{percent(rate.mean.value)}</span>{" "}
        <span className="text-small text-muted">(mean {fractionText(rate.mean)})</span>
      </span>
      <span className="text-small text-muted">
        repeats {percent(rate.worst)} to {percent(rate.best)}, spread{" "}
        {percent(rate.spread.value)} ({fractionText(rate.spread)})
      </span>
      <RunRef runId={runId} />
    </span>
  );
}

function Repeats({ result }: { result: EvalResult }) {
  return (
    <span className="flex flex-col">
      <ul className="flex flex-wrap gap-x-4 text-small" aria-label="Field accuracy by repeat">
        {result.field_accuracy_per_repeat.map((r) => (
          <li key={r.repeat}>
            repeat {r.repeat}:{" "}
            {r.field_accuracy === null ? (
              <span className="text-muted">no field scored</span>
            ) : (
              <span className="font-mono">
                {fractionText(r.field_accuracy)} ({percent(r.field_accuracy.value)})
              </span>
            )}
          </li>
        ))}
      </ul>
      <RunRef runId={result.run_id} />
    </span>
  );
}

function Row({ term, children }: { term: string; children: ReactNode }) {
  return (
    <>
      <dt className="text-muted">{term}</dt>
      {/* A long value (a config name, a commit hash) wraps instead of widening the page. */}
      <dd className="min-w-0 wrap-anywhere">{children}</dd>
    </>
  );
}

function Hash({ value }: { value: string | null }) {
  if (value === null) return <span className="text-muted">not recorded</span>;
  return (
    <code title={value} className="text-small">
      {shortHash(value)}
    </code>
  );
}

function Configuration({ result }: { result: EvalResult }) {
  const served = result.models_served.length > 0 ? result.models_served.join(", ") : "not reported";
  return (
    <details className="text-small">
      <summary className="cursor-pointer text-muted">Configuration and provenance</summary>
      <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
        <Row term="Configuration">{result.config_name}</Row>
        <Row term="Provider">{result.provider}</Row>
        <Row term="Model requested">{result.model_requested ?? "not recorded"}</Row>
        <Row term="Model served">{served}</Row>
        <Row term="Model digest">
          <Hash value={result.model_digest_requested} />
        </Row>
        <Row term="Input mode">
          {result.input_mode}; thinking {result.thinking ? "on" : "off"}
        </Row>
        <Row term="Prompt hash">
          <Hash value={result.prompt_sha256} />
        </Row>
        <Row term="Parser">{result.parser_version ?? "not recorded"}</Row>
        <Row term="Pipeline">
          <code>{result.pipeline_sha}</code>
          {result.working_tree_dirty ? " (dirty working tree)" : " (clean tree)"}
        </Row>
        <Row term="Versions">
          {result.metric_version}, {result.normalisation_version}, {result.schema_version}{" "}
          (<Hash value={result.schema_sha256} />)
        </Row>
        <Row term="Dataset">
          {result.dataset} <Hash value={result.dataset_revision} />, split {result.split}, overlay{" "}
          {result.overlay_version ?? "not recorded"}
        </Row>
        <Row term="Record sha256">
          <Hash value={result.record_sha256} />
        </Row>
        <Row term="Published">
          <Timestamp iso={result.published_at} />
        </Row>
      </dl>
    </details>
  );
}

/** When and why a result was withdrawn, above its figures, so it is read before them. The
 * reason is plain text the publisher gave (bounded by migration 0025), rendered as text. */
function WithdrawalNote({ withdrawn }: { withdrawn: Withdrawal }) {
  return (
    <p className="flex flex-col gap-1 rounded-panel border border-border p-2 text-small">
      <span>
        <span className="font-medium">Withdrawn</span>{" "}
        {withdrawn.at === null ? (
          <span className="text-muted">(time not given)</span>
        ) : (
          <Timestamp iso={withdrawn.at} />
        )}
        . Its figures are kept below as recorded; they are no longer a current result.
      </span>
      <span>
        <span className="text-muted">Reason: </span>
        {withdrawn.reason ?? <span className="text-muted">not given</span>}
      </span>
    </p>
  );
}

function ResultCard({ result }: { result: EvalResult }) {
  const headingId = `eval-${result.id}`;
  const withdrawn = withdrawal(result);
  return (
    <article
      aria-labelledby={headingId}
      className={`flex flex-col gap-3 rounded-panel border border-border bg-surface p-3${withdrawn ? " border-dashed" : ""}`}
    >
      <header className="flex flex-col gap-1">
        <h3 id={headingId} className="font-mono font-medium">
          {result.run_id}
          {withdrawn ? <span className="sr-only"> (withdrawn)</span> : null}
        </h3>
        <p className="text-small text-muted">
          <Timestamp iso={result.run_date} /> · {result.purpose} ·{" "}
          {result.model_requested ?? result.provider}, {result.input_mode}
        </p>
        <ul className="flex flex-wrap gap-x-4 gap-y-1 text-small" aria-label="What this result is">
          {resultMarks(result).map((mark) => (
            <li key={mark.label}>
              <StatusMark mark={mark} />
            </li>
          ))}
        </ul>
        {withdrawn ? <WithdrawalNote withdrawn={withdrawn} /> : null}
      </header>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2">
        <Row term="Field accuracy">
          <Rate rate={result.field_accuracy} runId={result.run_id} />
        </Row>
        <Row term="Each repeat">
          <Repeats result={result} />
        </Row>
        <Row term="Document fully correct">
          <Rate rate={result.fully_correct} runId={result.run_id} />
        </Row>
        <Row term="Documents × repeats">
          <span className="flex flex-col">
            <span className="font-mono">
              {formatCount(result.sample_count)} × {formatCount(result.repeats)}; failed calls{" "}
              {formatCount(result.failed_calls)}
            </span>
            <RunRef runId={result.run_id} />
          </span>
        </Row>
      </dl>
      <Configuration result={result} />
    </article>
  );
}

/** What the list holds and the switch to show or hide withdrawn results (follow-up 204). */
function WithdrawnLine({ view }: { view: WithdrawnView }) {
  return (
    <p className="text-small text-muted">
      {view.shown
        ? "Withdrawn results are listed too, each marked Withdrawn with when and why."
        : "Withdrawn results are hidden."}
      {view.toggleHref ? (
        <>
          {" "}
          <Link href={view.toggleHref}>{withdrawnToggleLabel(view.shown)}</Link>
        </>
      ) : null}
    </p>
  );
}

/**
 * Published eval results, newest run first (GET /runs/evals). Each is a run record's summary,
 * copied into the database by `python -m intake_evals publish`; every figure carries its run ID.
 * The page handles the read's error and paging; this renders the list or its empty state, and,
 * when given `withdrawn`, says whether withdrawn results are listed and offers the switch.
 */
export function AccuracyPanel({
  runs,
  olderPage = false,
  withdrawn,
}: {
  runs: EvalResult[];
  olderPage?: boolean;
  withdrawn?: WithdrawnView;
}) {
  const line = withdrawn ? <WithdrawnLine view={withdrawn} /> : null;
  if (runs.length === 0) {
    return (
      <div className="flex flex-col gap-1 rounded-panel border border-dashed border-border p-4">
        <p className="font-medium">{emptyAccuracyTitle(olderPage, withdrawn?.shown ?? false)}</p>
        <p className="text-muted">
          Accuracy is shown only from a recorded eval run whose record was re-scored and
          published, with its spread across repeats and whether its labels were audited.
          Nothing is estimated here. How to run one:{" "}
          <a href={RUNNING_EVALS}>docs/evals/running.md</a>.
        </p>
        {line}
      </div>
    );
  }
  return (
    <div className="flex flex-col gap-3">
      {line}
      <ol
        className="flex flex-col gap-3"
        aria-label={`Published eval results${withdrawn?.shown ? ", withdrawn ones included" : ""}, newest run first`}
      >
        {runs.map((result) => (
          <li key={result.id}>
            <ResultCard result={result} />
          </li>
        ))}
      </ol>
    </div>
  );
}
