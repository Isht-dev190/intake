/**
 * A document's result (1.7): status, decision, the extracted receipt and its provenance. Shared
 * by the app's document page (read from the API) and the showcase's (read from a recorded
 * snapshot). Extracted values are untrusted document data: rendered as text only.
 */

import Link from "next/link";
import { Fragment, type ReactNode } from "react";

import { RuleDetail } from "@/components/rule-detail";
import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import type { DocumentResult, Extraction, Validation } from "@/lib/api";
import {
  HEADER_FIELDS,
  ITEM_FIELDS,
  addOnVerdictPath,
  inputModeText,
  pageImagesUnread,
  toAddOns,
} from "@/lib/receipt";
import {
  DECISION_MARK,
  FIELD_MARK,
  NOT_VALIDATED_MARK,
  POSITION_LABEL,
  RULE_MARK,
  STAGE_STATUS_MARK,
  describeProgress,
  describeWaitingReason,
} from "@/lib/status";
import { describeResume, describeWaitStreak, type WaitPiece } from "@/lib/wait-text";

/** An extracted value as printed. Untrusted: rendered as text, never as HTML. */
function printed(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  return typeof value === "string" ? value : JSON.stringify(value);
}

function FieldValue({
  value,
  path,
  validation,
}: {
  value: unknown;
  path: string;
  validation: Validation | null;
}) {
  const text = printed(value);
  const state = validation?.verdict.fields[path];
  const mark = state ? FIELD_MARK[state] : NOT_VALIDATED_MARK;
  // data-field-state and data-printed are read by tools/browser-check ("field states shown in
  // words", follow-up 49); the state itself is shown in words by the mark.
  return (
    <span
      className="flex flex-col gap-1"
      data-field-state={state ?? "not_validated"}
      data-printed={text === null ? "false" : "true"}
    >
      {text === null ? (
        <span className="text-muted italic">not printed</span>
      ) : (
        // Broken only between words: an amount split over two lines reads as another amount.
        <span className="block max-w-md font-mono whitespace-pre-wrap break-words">{text}</span>
      )}
      <span className="text-small">
        <StatusMark mark={mark} />
      </span>
    </span>
  );
}

/** A wait sentence from `lib/wait-text`, its times rendered as `<Timestamp>`s. */
function WaitSentence({ pieces }: { pieces: WaitPiece[] }) {
  return (
    <>
      {pieces.map((piece, i) =>
        typeof piece === "string" ? (
          <Fragment key={i}>{piece}</Fragment>
        ) : (
          <Timestamp key={i} iso={piece.at} />
        ),
      )}
    </>
  );
}

function StatusSection({ result, recorded }: { result: DocumentResult; recorded: boolean }) {
  const streak = describeWaitStreak(result);
  return (
    <section aria-labelledby="status-heading" className="flex flex-col gap-2">
      <h2 id="status-heading" className="text-heading font-semibold">
        Status
      </h2>
      <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-1">
        <dt className="text-muted">Position</dt>
        <dd>{POSITION_LABEL[result.position] ?? result.position}</dd>
        <dt className="text-muted">Stage status</dt>
        <dd>
          <StatusMark mark={STAGE_STATUS_MARK[result.stage_status]} />
          {result.failed_stage ? (
            <span className="text-muted"> at {result.failed_stage}</span>
          ) : null}
        </dd>
        {result.stage_status === "waiting" ? (
          <>
            <dt className="text-muted">Waiting because</dt>
            <dd className="flex flex-col">
              <span>
                {describeWaitingReason(result.waiting_reason)}.{" "}
                <WaitSentence pieces={describeResume(result, recorded ? null : Date.now)} />
              </span>
              {result.waiting_since ? (
                <span className="text-muted">
                  Last deferred <Timestamp iso={result.waiting_since} />.
                  {streak ? (
                    <>
                      {" "}
                      <WaitSentence pieces={streak} />
                    </>
                  ) : null}
                </span>
              ) : null}
            </dd>
          </>
        ) : null}
        <dt className="text-muted">Generation</dt>
        <dd className="tabular-nums">{result.generation}</dd>
      </dl>
      <p>{describeProgress(result.position, result.stage_status, result.failed_stage)}</p>
      {result.position === "needs_review" ? (
        recorded ? (
          <p>
            In the live app it waits in the <Link href="/review">review queue</Link> for a person
            to check and decide it; this snapshot can’t be changed.
          </p>
        ) : (
          <p>
            <Link href="/review">Open the review queue</Link> to check and decide it.
          </p>
        )
      ) : null}
    </section>
  );
}

function DecisionSection({
  extraction,
  validation,
}: {
  extraction: Extraction | null;
  validation: Validation | null;
}) {
  if (validation === null) {
    return (
      <section aria-labelledby="decision-heading" className="flex flex-col gap-2">
        <h2 id="decision-heading" className="text-heading font-semibold">
          Decision
        </h2>
        <p className="text-muted">
          Validation hasn’t run on this extraction yet, so no field is trusted or flagged.
        </p>
      </section>
    );
  }
  const rules = validation.verdict.rules;
  const failed = rules.filter((r) => r.status === "fail").length;
  const imagesUnread = pageImagesUnread(rules);
  return (
    <section aria-labelledby="decision-heading" className="flex flex-col gap-2">
      <h2 id="decision-heading" className="text-heading font-semibold">
        Decision: <StatusMark mark={DECISION_MARK[validation.decision]} />
      </h2>
      <p className="text-muted">
        Rules <code>{validation.rules_version}</code>, validated{" "}
        <Timestamp iso={validation.created_at} />. A value is trusted when it appears in the parsed
        text and no rule that covers it fails; “Check” marks a value to compare against the
        document.
      </p>
      {imagesUnread !== null ? (
        <p className="text-warn">
          <span aria-hidden="true">! </span>
          Sent to review: {imagesUnread}
        </p>
      ) : null}
      <details className="rounded-panel border border-border bg-surface">
        <summary className="cursor-pointer px-3 py-2">
          Rule results: {rules.length} run, {failed} failed
        </summary>
        <div className="relative overflow-x-auto">
          <table className="w-full border-collapse text-left">
            <caption className="sr-only">Rule results</caption>
            <thead className="text-muted">
              <tr className="border-y border-border">
                <th scope="col" className="px-3 py-2 font-medium">
                  Rule
                </th>
                <th scope="col" className="px-3 py-2 font-medium">
                  Result
                </th>
                <th scope="col" className="px-3 py-2 font-medium">
                  Fields
                </th>
                <th scope="col" className="px-3 py-2 font-medium">
                  Detail
                </th>
              </tr>
            </thead>
            <tbody>
              {rules.map((rule, i) => (
                <tr key={i} className="border-b border-border last:border-b-0">
                  <th scope="row" className="px-3 py-2 font-mono font-normal">
                    {rule.rule}
                  </th>
                  <td className="px-3 py-2">
                    <StatusMark mark={RULE_MARK[rule.status]} />
                  </td>
                  <td className="px-3 py-2 font-mono break-all">{rule.fields.join(", ")}</td>
                  <td className="px-3 py-2 text-muted">
                    <RuleDetail rule={rule} output={extraction?.output} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </section>
  );
}

function ReceiptSection({
  extraction,
  validation,
}: {
  extraction: Extraction;
  validation: Validation | null;
}) {
  const output = extraction.output;
  const items = Array.isArray(output.line_items) ? (output.line_items as unknown[]) : [];
  return (
    <section aria-labelledby="receipt-heading" className="flex flex-col gap-4">
      <h2 id="receipt-heading" className="text-heading font-semibold">
        Extracted receipt
      </h2>
      <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-3">
        {HEADER_FIELDS.map(([key, label]) => (
          <div key={key} className="contents">
            <dt className="text-muted">{label}</dt>
            <dd className="min-w-0">
              <FieldValue value={output[key]} path={key} validation={validation} />
            </dd>
          </div>
        ))}
      </dl>
      <h3 className="font-semibold">Line items</h3>
      {items.length === 0 ? (
        <p className="text-muted">The extraction lists no line items.</p>
      ) : (
        <div className="relative overflow-x-auto rounded-panel border border-border bg-surface">
          <table className="w-full border-collapse text-left align-top">
            <caption className="sr-only">Line items, in printed order</caption>
            <thead className="text-muted">
              <tr className="border-b border-border">
                <th scope="col" className="px-3 py-2 text-right font-medium">
                  <span aria-hidden="true">#</span>
                  <span className="sr-only">Line</span>
                </th>
                {ITEM_FIELDS.map(([key, label]) => (
                  <th key={key} scope="col" className="px-3 py-2 font-medium">
                    {label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {items.map((item, i) => {
                const row =
                  typeof item === "object" && item !== null
                    ? (item as Record<string, unknown>)
                    : {};
                // Add-ons (receipt-v3) indented under their item, in printed order.
                const addOns = toAddOns(row.add_ons);
                return (
                  <Fragment key={i}>
                    <tr className="border-b border-border align-top last:border-b-0">
                      <th scope="row" className="px-3 py-2 text-right font-normal tabular-nums">
                        {i + 1}
                      </th>
                      {ITEM_FIELDS.map(([key]) => (
                        <td key={key} className="px-3 py-2">
                          <FieldValue
                            value={row[key]}
                            path={`line_items[${i}].${key}`}
                            validation={validation}
                          />
                        </td>
                      ))}
                    </tr>
                    {addOns.map((addOn, j) => (
                      <tr
                        key={`${i}-${j}`}
                        className="border-b border-border align-top text-small last:border-b-0"
                      >
                        <th scope="row" className="px-3 py-2 text-right font-normal text-muted">
                          <span aria-hidden="true">↳</span>
                          <span className="sr-only">
                            Line {i + 1} add-on {j + 1}
                          </span>
                        </th>
                        {ITEM_FIELDS.map(([key]) =>
                          key === "unit_price" ? (
                            <td key={key} className="px-3 py-2" />
                          ) : (
                            <td key={key} className={key === "name" ? "py-2 pr-3 pl-6" : "px-3 py-2"}>
                              <FieldValue
                                value={addOn[key]}
                                path={addOnVerdictPath(i, j, key)}
                                validation={validation}
                              />
                            </td>
                          ),
                        )}
                      </tr>
                    ))}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function ProvenanceSection({ extraction }: { extraction: Extraction }) {
  const repairs = extraction.repair_attempts;
  return (
    <section aria-labelledby="provenance-heading" className="flex flex-col gap-2">
      <h2 id="provenance-heading" className="text-heading font-semibold">
        Extraction provenance
      </h2>
      <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-1">
        <dt className="text-muted">Provider</dt>
        <dd className="font-mono">{extraction.provider}</dd>
        <dt className="text-muted">Model served</dt>
        <dd className="font-mono">
          {extraction.model_served ?? <span className="text-muted">not reported</span>}
        </dd>
        <dt className="text-muted">Input mode</dt>
        <dd className="font-mono">{inputModeText(extraction)}</dd>
        <dt className="text-muted">Repair</dt>
        <dd>
          {repairs === 0
            ? "Not repaired: the first output was valid"
            : `Repaired: ${repairs} repair ${repairs === 1 ? "attempt" : "attempts"}`}
        </dd>
        <dt className="text-muted">Extracted</dt>
        <dd>
          <Timestamp iso={extraction.created_at} />
        </dd>
      </dl>
    </section>
  );
}

/**
 * The whole result page body. `recorded` is the showcase: nothing can be changed, so the review
 * line explains instead of linking to work. `actions` come right after Status, above the fold
 * on a long receipt (the app's retry, reprocess and live-update line; follow-up 291);
 * `children` come after the result (the showcase adds the delivery log).
 */
export function DocumentResultView({
  result,
  recorded = false,
  actions,
  children,
}: {
  result: DocumentResult;
  recorded?: boolean;
  actions?: ReactNode;
  children?: ReactNode;
}) {
  return (
    <main className="mx-auto flex w-full max-w-content flex-col gap-8 px-6 py-8">
      <div className="flex flex-col gap-1">
        <p>
          <Link href="/documents">All documents</Link>
        </p>
        <h1 className="text-title font-semibold tracking-tight break-all">{result.filename}</h1>
        <p className="font-mono text-small text-muted">{result.document_id}</p>
      </div>
      <StatusSection result={result} recorded={recorded} />
      {actions}
      {result.extraction === null ? (
        <section aria-labelledby="result-heading" className="flex flex-col gap-2">
          <h2 id="result-heading" className="text-heading font-semibold">
            Result
          </h2>
          <p>
            No extraction yet for generation {result.generation}. The document is at “
            {POSITION_LABEL[result.position] ?? result.position}”.
          </p>
        </section>
      ) : (
        <>
          <DecisionSection extraction={result.extraction} validation={result.validation} />
          <ReceiptSection extraction={result.extraction} validation={result.validation} />
          <ProvenanceSection extraction={result.extraction} />
        </>
      )}
      {children}
    </main>
  );
}
