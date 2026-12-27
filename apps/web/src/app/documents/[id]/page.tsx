import type { Metadata } from "next";
import { notFound } from "next/navigation";

import { DocumentResultView } from "@/components/document-result";
import { getResult } from "@/lib/api";

import { ResultAutoRefresh } from "../auto-refresh";
import { isSettled, resultFingerprint } from "../status-word";

import { ResultActions } from "./result-actions";

export const metadata: Metadata = { title: "Document · Intake" };

export default async function DocumentPage({ params }: PageProps<"/documents/[id]">) {
  const { id } = await params;
  const result = await getResult(id);
  if (result === null) notFound();
  return (
    <DocumentResultView result={result}>
      <ResultActions
        id={result.document_id}
        generation={result.generation}
        position={result.position}
        stageStatus={result.stage_status}
        failedStage={result.failed_stage}
      />
      <ResultAutoRefresh
        id={result.document_id}
        fingerprint={resultFingerprint(result)}
        settled={isSettled(result.position, result.stage_status)}
      />
    </DocumentResultView>
  );
}
