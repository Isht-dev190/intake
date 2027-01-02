import Link from "next/link";

import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import {
  MODEL_OUTCOME_MARK,
  STAGE_OUTCOME_MARK,
  formatCount,
  formatMs,
  formatUsd,
  outcomeMark,
  shortHash,
  type ModelCall,
  type StageRun,
} from "@/lib/runs";

import { isSweepMarker } from "./sweep-marker";

const th = "px-3 py-1.5 font-medium";
const td = "px-3 py-1.5";
// Identifiers (model names, hashes, document IDs) never break inside themselves: a UUID's or
// a model name's hyphen is no place to wrap (follow-up 522). Their cells grow instead.
const ident = "whitespace-nowrap";

/** Stage runs, newest first. Filenames are untrusted document data, rendered as text. */
export function StageRunsTable({ runs, caption }: { runs: StageRun[]; caption: string }) {
  return (
    // `relative` on every table's scroll box: the cells' `sr-only` text is absolutely
    // positioned, and without a positioned ancestor it escapes the box and widens the page on a
    // narrow window (follow-up 900).
    <div className="relative overflow-x-auto rounded-panel border border-border bg-surface">
      <table className="w-full border-collapse text-left">
        <caption className="sr-only">{caption}</caption>
        <thead className="text-muted">
          <tr className="border-b border-border">
            <th scope="col" className={th}>Started</th>
            <th scope="col" className={th}>Stage</th>
            <th scope="col" className={th}>Outcome</th>
            <th scope="col" className={`${th} text-right`}>Attempt</th>
            <th scope="col" className={`${th} text-right`}>Duration</th>
            <th scope="col" className={th}>Document</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((run) => {
            // The sweeper's mark that the stage is dead (follow-up 282), not an attempt: its
            // attempt number and timing are the sweep's own, so neither is shown as one.
            const marker = isSweepMarker(run);
            return (
              <tr key={run.id} className="border-b border-border align-top last:border-b-0">
                <th scope="row" className={`${td} whitespace-nowrap font-normal text-muted`}>
                  <Timestamp iso={run.started_at} />
                </th>
                <td className={td}>{run.stage}</td>
                <td className={td}>
                  <span className="flex flex-col">
                    <StatusMark mark={outcomeMark(STAGE_OUTCOME_MARK, run.outcome)} />
                    {run.error_class ? (
                      <span className={`font-mono text-small text-muted ${ident}`}>
                        {run.error_class}
                      </span>
                    ) : null}
                    {marker ? (
                      <span className="text-small text-muted">
                        Marked dead by the sweep: the stage waited with no job.
                      </span>
                    ) : null}
                  </span>
                </td>
                <td className={`${td} text-right font-mono`}>
                  {marker ? <span className="font-sans text-muted">sweep mark</span> : run.attempt}
                  {run.generation > 1 ? (
                    <span className="block font-sans text-small text-muted">gen {run.generation}</span>
                  ) : null}
                </td>
                <td className={`${td} text-right font-mono`}>
                  {marker ? (
                    <span className="font-sans text-muted">not timed</span>
                  ) : run.duration_ms === null ? (
                    <span className="font-sans text-muted">not finished</span>
                  ) : (
                    formatMs(run.duration_ms)
                  )}
                </td>
                <td className={`${td} min-w-48`}>
                  <Link href={`/documents/${run.document_id}`} className="wrap-anywhere">
                    {run.filename}
                  </Link>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

/** Extraction calls as extraction_runs records them; the model's output is not listed. */
export function ModelCallsTable({ calls, caption }: { calls: ModelCall[]; caption: string }) {
  return (
    <div className="relative overflow-x-auto rounded-panel border border-border bg-surface">
      <table className="w-full border-collapse text-left">
        <caption className="sr-only">{caption}</caption>
        <thead className="text-muted">
          <tr className="border-b border-border">
            <th scope="col" className={th}>Recorded</th>
            <th scope="col" className={th}>
              Model requested <span aria-hidden="true">→</span>
              <span className="sr-only">and</span> served
            </th>
            <th scope="col" className={th}>Input</th>
            <th scope="col" className={th}>Outcome</th>
            <th scope="col" className={`${th} text-right`}>Tokens in / out</th>
            <th scope="col" className={`${th} text-right`}>Latency</th>
            <th scope="col" className={`${th} text-right`}>Cost</th>
            <th scope="col" className={th}>Prompt hash</th>
            <th scope="col" className={th}>Document</th>
          </tr>
        </thead>
        <tbody>
          {calls.map((call) => (
            <tr key={call.id} className="border-b border-border align-top last:border-b-0">
              <th scope="row" className={`${td} whitespace-nowrap font-normal text-muted`}>
                <Timestamp iso={call.created_at} />
              </th>
              <td className={td}>
                <span className="flex flex-col">
                  <span className="font-mono text-small text-muted">{call.provider}</span>
                  {/* Requested and served wrap only between each other, at the arrow. */}
                  <span>
                    <span className={ident}>{call.model_requested}</span>{" "}
                    <span aria-hidden="true">→</span>
                    <span className="sr-only">, served:</span>{" "}
                    {call.model_served === null ? (
                      <span className="text-muted">not reported</span>
                    ) : (
                      // Provider-reported, so untrusted: a long name is cut to its box, whole in
                      // the title and to screen readers, rather than widening the table.
                      <span
                        className={`${ident} inline-block max-w-64 truncate align-bottom`}
                        title={call.model_served}
                      >
                        {call.model_served}
                      </span>
                    )}
                  </span>
                  {call.model_digest ? (
                    <span className="font-mono text-small text-muted" title={call.model_digest}>
                      {shortHash(call.model_digest)}
                    </span>
                  ) : null}
                </span>
              </td>
              <td className={td}>
                {call.input_mode}
                {call.thinking ? <span className="block text-small text-muted">thinking on</span> : null}
                {call.input_truncated ? (
                  <span className="block text-small text-warn">input truncated</span>
                ) : null}
              </td>
              <td className={td}>
                <span className="flex flex-col">
                  <StatusMark mark={outcomeMark(MODEL_OUTCOME_MARK, call.outcome)} />
                  {call.error_class ? (
                    <span className={`font-mono text-small text-muted ${ident}`}>
                      {call.error_class}
                    </span>
                  ) : null}
                  {call.finish_reason ? (
                    <span className="text-small text-muted">stop: {call.finish_reason}</span>
                  ) : null}
                  {call.repair_attempts > 0 ? (
                    <span className="text-small text-muted">
                      {call.repair_attempts} repair {call.repair_attempts === 1 ? "attempt" : "attempts"}
                    </span>
                  ) : null}
                </span>
              </td>
              <td className={`${td} text-right font-mono`}>
                {formatCount(call.input_tokens)} / {formatCount(call.output_tokens)}
              </td>
              <td className={`${td} text-right font-mono`}>{formatMs(call.latency_ms)}</td>
              <td className={`${td} text-right font-mono`}>{formatUsd(call.cost_usd)}</td>
              <td className={`${td} font-mono text-small text-muted ${ident}`}>
                <span title={`${call.prompt_hash} · schema ${call.schema_version} · pipeline ${call.pipeline_version}`}>
                  {shortHash(call.prompt_hash)}
                </span>
                <span className="block font-sans">schema {call.schema_version}</span>
              </td>
              <td className={`${td} ${ident}`}>
                <Link href={`/documents/${call.document_id}`} className="font-mono text-small">
                  {shortHash(call.document_id)}
                </Link>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
