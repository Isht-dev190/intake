import type { ReactNode } from "react";

import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import { formatCount, shortHash, type EvalResult, type RateSpread } from "@/lib/runs";

import { fractionText, percent, resultMarks } from "./evals";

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
      <dd>{children}</dd>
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

function ResultCard({ result }: { result: EvalResult }) {
  const headingId = `eval-${result.id}`;
  return (
    <article
      aria-labelledby={headingId}
      className="flex flex-col gap-3 rounded-panel border border-border bg-surface p-3"
    >
      <header className="flex flex-col gap-1">
        <h3 id={headingId} className="font-mono font-medium">
          {result.run_id}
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

/**
 * Published eval results, newest run first (GET /runs/evals). Each is a run record's summary,
 * copied into the database by `python -m intake_evals publish`; every figure carries its run ID.
 * The page handles the read's error and paging; this renders the list or its empty state.
 */
export function AccuracyPanel({ runs, olderPage = false }: { runs: EvalResult[]; olderPage?: boolean }) {
  if (runs.length === 0) {
    return (
      <div className="flex flex-col gap-1 rounded-panel border border-dashed border-border p-4">
        <p className="font-medium">{olderPage ? "No older eval result" : "No eval result published yet"}</p>
        <p className="text-muted">
          Accuracy is shown only from a recorded eval run whose record was re-scored and
          published, with its spread across repeats and whether its labels were audited.
          Nothing is estimated here. How to run one:{" "}
          <a href={RUNNING_EVALS}>docs/evals/running.md</a>.
        </p>
      </div>
    );
  }
  return (
    <ol className="flex flex-col gap-3" aria-label="Published eval results, newest run first">
      {runs.map((result) => (
        <li key={result.id}>
          <ResultCard result={result} />
        </li>
      ))}
    </ol>
  );
}
