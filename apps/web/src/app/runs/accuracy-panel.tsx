import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import { formatCount, formatRate, type EvalRunSummary, type RateSpread } from "@/lib/runs";
import type { Mark } from "@/lib/status";

const RUNNING_EVALS =
  "https://github.com/Isht-dev190/intake/blob/main/docs/evals/running.md";

const AUDITED: Mark = { symbol: "✓", label: "Labels audited", tone: "ok" };
const UNAUDITED: Mark = { symbol: "!", label: "Labels unaudited", tone: "warn" };

/** A rate as the record states it: the mean, then the worst and best repeat and their spread. */
function Rate({ rate }: { rate: RateSpread | null }) {
  if (rate === null) return <span className="text-muted">undefined in a repeat</span>;
  return (
    <span className="flex flex-col">
      <span className="font-mono">{formatRate(rate.mean)}</span>
      <span className="text-small text-muted">
        repeats {formatRate(rate.worst)} to {formatRate(rate.best)} (spread{" "}
        {formatRate(rate.spread)})
      </span>
    </span>
  );
}

/**
 * Per-field accuracy from eval runs. Eval results are run records in docs/runs/, not database
 * rows, and the UI reads the database only (CLAUDE.md §5), so today the page passes an empty
 * list and this shows its empty state. The table is the design for when an API serves them.
 */
export function AccuracyPanel({ runs }: { runs: EvalRunSummary[] }) {
  if (runs.length === 0) {
    return (
      <div className="flex flex-col gap-1 rounded-panel border border-dashed border-border p-4">
        <p className="font-medium">No eval run recorded yet</p>
        <p className="text-muted">
          Accuracy is shown only from a recorded eval run, with its spread across repeats and
          whether its labels were audited. Nothing is estimated here. How to run one:{" "}
          <a href={RUNNING_EVALS}>docs/evals/running.md</a>.
        </p>
      </div>
    );
  }
  return (
    <div className="overflow-x-auto rounded-panel border border-border bg-surface">
      <table className="w-full border-collapse text-left">
        <caption className="sr-only">Eval runs, with field accuracy and its spread</caption>
        <thead className="text-muted">
          <tr className="border-b border-border">
            <th scope="col" className="px-3 py-1.5 font-medium">Run</th>
            <th scope="col" className="px-3 py-1.5 font-medium">Model and input mode</th>
            <th scope="col" className="px-3 py-1.5 font-medium">Labels</th>
            <th scope="col" className="px-3 py-1.5 text-right font-medium">Docs × repeats</th>
            <th scope="col" className="px-3 py-1.5 font-medium">Field accuracy</th>
            <th scope="col" className="px-3 py-1.5 font-medium">Doc fully correct</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((run) => (
            <tr key={run.run_id} className="border-b border-border align-top last:border-b-0">
              <th scope="row" className="px-3 py-1.5 font-normal">
                <span className="flex flex-col">
                  <span className="font-mono text-small">{run.run_id}</span>
                  <span className="text-small text-muted">
                    <Timestamp iso={run.date} /> · {run.purpose}
                  </span>
                </span>
              </th>
              <td className="px-3 py-1.5">
                {run.model_requested}
                <span className="block text-small text-muted">{run.input_mode}</span>
              </td>
              <td className="px-3 py-1.5">
                <StatusMark mark={run.labels_audited ? AUDITED : UNAUDITED} />
              </td>
              <td className="px-3 py-1.5 text-right font-mono">
                {formatCount(run.docs)} × {formatCount(run.repeats)}
              </td>
              <td className="px-3 py-1.5">
                <Rate rate={run.field_accuracy} />
              </td>
              <td className="px-3 py-1.5">
                <Rate rate={run.fully_correct} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
