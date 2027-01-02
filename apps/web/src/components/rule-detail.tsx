/**
 * A rule result's detail. For a priced add-on (`add_on_priced`, receipt-rules-v10) it also shows
 * the add-on's name and price as extracted: untrusted document data, rendered as text only.
 */

import type { RuleResult } from "@/lib/api";
import { pricedAddOn } from "@/lib/receipt";

export function RuleDetail({
  rule,
  output,
}: {
  rule: RuleResult;
  output: Record<string, unknown> | undefined;
}) {
  const addOn = pricedAddOn(rule, output);
  return (
    <>
      {rule.detail}
      {addOn !== null ? (
        <span className="block">
          Add-on as extracted: <ExtractedText value={addOn.name} missing="no name" />, price{" "}
          <ExtractedText value={addOn.price} missing="none" />
        </span>
      ) : null}
    </>
  );
}

function ExtractedText({ value, missing }: { value: string | null; missing: string }) {
  if (value === null) return <span className="italic">{missing}</span>;
  return <span className="font-mono whitespace-pre-wrap break-all">{value}</span>;
}
