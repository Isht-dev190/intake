import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import {
  FEW_RUNS,
  STAGES,
  STAGE_OUTCOME_MARK,
  formatCount,
  formatMs,
  formatUsd,
  outcomeMark,
  windowLabel,
  type RunSummary,
} from "@/lib/runs";

const STAGE_TITLE = { parse: "Parse", extract: "Extract", validate: "Validate", deliver: "Deliver" };

/** One tile per stage: runs by outcome, and p50/p95 of the succeeded runs with their count. */
function StageTile({ summary, stage }: { summary: RunSummary; stage: keyof typeof STAGE_TITLE }) {
  const counts = summary.counts.filter((c) => c.stage === stage);
  const total = counts.reduce((sum, c) => sum + c.count, 0);
  const timing = summary.durations.find((d) => d.stage === stage);
  const headingId = `tile-${stage}`;
  return (
    <section
      aria-labelledby={headingId}
      className="flex flex-col gap-2 rounded-panel border border-border bg-surface p-3"
    >
      <h3 id={headingId} className="flex items-baseline justify-between gap-2 font-medium">
        {STAGE_TITLE[stage]}
        <span className="text-small font-normal text-muted">
          {formatCount(total)} {total === 1 ? "run" : "runs"}
        </span>
      </h3>
      {total === 0 ? (
        <p className="text-small text-muted">No run started in this window.</p>
      ) : (
        <ul className="flex flex-col gap-0.5 text-small" aria-label={`${STAGE_TITLE[stage]} runs by outcome`}>
          {counts.map((c) => (
            <li key={c.outcome} className="flex justify-between gap-2">
              <StatusMark mark={outcomeMark(STAGE_OUTCOME_MARK, c.outcome)} />
              <span className="font-mono">{formatCount(c.count)}</span>
            </li>
          ))}
        </ul>
      )}
      {timing ? (
        <div className="flex flex-col gap-1 border-t border-border pt-2 text-small">
          <dl className="grid grid-cols-[auto_1fr] gap-x-3">
            <dt className="text-muted">p50</dt>
            <dd className="font-mono">{formatMs(timing.p50_ms)}</dd>
            <dt className="text-muted">p95</dt>
            <dd className="font-mono">{formatMs(timing.p95_ms)}</dd>
          </dl>
          <p className="text-muted">
            from {formatCount(timing.runs)} succeeded {timing.runs === 1 ? "run" : "runs"}
            {timing.runs < FEW_RUNS ? `; under ${FEW_RUNS} runs, p95 lies between the two slowest` : ""}
          </p>
        </div>
      ) : total > 0 ? (
        <p className="border-t border-border pt-2 text-small text-muted">
          No succeeded run to time in this window.
        </p>
      ) : null}
    </section>
  );
}

function ModelTotalsTable({ summary }: { summary: RunSummary }) {
  if (summary.models.length === 0) {
    return (
      <p className="text-muted">
        No model call recorded in this window. Extraction calls appear here once the extract
        stage runs.
      </p>
    );
  }
  return (
    <div className="relative overflow-x-auto rounded-panel border border-border bg-surface">
      <table className="w-full border-collapse text-left">
        <caption className="sr-only">Model calls per provider and model, {windowLabel(summary.window_hours).toLowerCase()}</caption>
        <thead className="text-muted">
          <tr className="border-b border-border">
            <th scope="col" className="px-3 py-1.5 font-medium">Provider and model requested</th>
            <th scope="col" className="px-3 py-1.5 text-right font-medium">Calls</th>
            <th scope="col" className="px-3 py-1.5 text-right font-medium">Valid</th>
            <th scope="col" className="px-3 py-1.5 text-right font-medium">Tokens in / out</th>
            <th scope="col" className="px-3 py-1.5 text-right font-medium">Latency p50 / p95</th>
            <th scope="col" className="px-3 py-1.5 text-right font-medium">Cost</th>
          </tr>
        </thead>
        <tbody>
          {summary.models.map((m) => (
            <tr key={`${m.provider}/${m.model_requested}`} className="border-b border-border last:border-b-0">
              <th scope="row" className="px-3 py-1.5 font-normal">
                <span className="font-mono text-small">{m.provider}</span>{" "}
                <span className="break-all">{m.model_requested}</span>
              </th>
              <td className="px-3 py-1.5 text-right font-mono">{formatCount(m.calls)}</td>
              <td className="px-3 py-1.5 text-right font-mono">{formatCount(m.valid)}</td>
              <td className="px-3 py-1.5 text-right font-mono">
                {formatCount(m.input_tokens)} / {formatCount(m.output_tokens)}
              </td>
              <td className="px-3 py-1.5 text-right font-mono">
                {formatMs(m.p50_latency_ms)} / {formatMs(m.p95_latency_ms)}
                {m.latency_runs < m.calls ? (
                  <span className="block font-sans text-small text-muted">
                    {formatCount(m.latency_runs)} of {formatCount(m.calls)} timed
                  </span>
                ) : null}
              </td>
              <td className="px-3 py-1.5 text-right font-mono">{formatUsd(m.cost_usd)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** Counts and percentiles exactly as GET /runs/summary computed them from the window's rows. */
export function SummaryPanel({ summary }: { summary: RunSummary }) {
  return (
    <div className="flex flex-col gap-4">
      <p className="text-small text-muted">
        Runs started from <Timestamp iso={summary.window_start} /> to{" "}
        <Timestamp iso={summary.window_end} />. Durations are start to finish of succeeded runs;
        retried, deferred and failed attempts are counted, not timed.
      </p>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
        {STAGES.map((stage) => (
          <StageTile key={stage} summary={summary} stage={stage} />
        ))}
      </div>
      <section aria-labelledby="model-totals-heading" className="flex flex-col gap-2">
        <h3 id="model-totals-heading" className="font-medium">
          Model calls in this window
        </h3>
        <ModelTotalsTable summary={summary} />
      </section>
    </div>
  );
}
