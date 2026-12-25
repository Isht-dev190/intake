import type { Metadata } from "next";
import { notFound } from "next/navigation";

import { DocumentResultView } from "@/components/document-result";
import { getResult } from "@/lib/api";

export const metadata: Metadata = { title: "Document · Intake" };

export default async function DocumentPage({ params }: PageProps<"/documents/[id]">) {
  const { id } = await params;
  const result = await getResult(id);
  if (result === null) notFound();
  return <DocumentResultView result={result} />;
}
