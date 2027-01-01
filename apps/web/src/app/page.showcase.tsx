import type { Metadata } from "next";
import Link from "next/link";
import type { ReactNode } from "react";

import {
  FAILED_RUNS,
  REGISTRY_ENTRIES,
  REGISTRY_URL,
  REPO_URL,
  repoDoc,
} from "@/lib/showcase";
import { snapshot } from "@/lib/snapshot";

export const metadata: Metadata = { title: "Intake · recorded showcase" };

// The showcase landing page (S8.2). Copy rules: CLAUDE.md §2 and §4 (no number without a run ID,
// negative results reported, no novelty claim) and §8 (no "secure" claim). Figures come only
// from lib/showcase.ts, which quotes the results registry.

function Section({ id, title, children }: { id: string; title: string; children: ReactNode }) {
  return (
    <section aria-labelledby={id} className="flex flex-col gap-3">
      <h2 id={id} className="text-heading font-semibold">
        {title}
      </h2>
      {children}
    </section>
  );
}

const STAGES: readonly { name: string; what: ReactNode }[] = [
  {
    name: "Receive",
    what: "A receipt arrives by API upload or as an email attachment. It is stored by content hash; a retried upload with the same idempotency key creates nothing new.",
  },
  {
    name: "Parse",
    what: "Docling and Tesseract turn the file into text and layout, inside an isolated sandbox (below).",
  },
  {
    name: "Extract",
    what: "A model, through a provider layer, or a deterministic rules baseline turns the text into a structured receipt. Every model call is recorded with its model, prompt hash, tokens, latency and cost.",
  },
  {
    name: "Validate",
    what: "Deterministic rules check that each value appears in the parsed text and that the amounts add up (line items to the subtotal, the parts to the total, the change to the cash given).",
  },
  {
    name: "Review",
    what: "Anything the rules can’t confirm waits for a person, who corrects it in an audit-logged edit and approves or rejects it.",
  },
  {
    name: "Deliver",
    what: "Accepted receipts leave through signed webhooks, with a delivery log and retries.",
  },
];

export default function ShowcaseHome() {
  const snap = snapshot();
  const docs = snap.documents.length;
  return (
    <main className="mx-auto flex w-full max-w-prose flex-col gap-10 px-6 py-10">
      <div className="flex flex-col gap-3">
        <h1 className="text-title font-semibold tracking-tight">Intake</h1>
        <p>
          A document-to-data pipeline for receipts: documents come in, are parsed in a sandbox,
          extracted into fields, checked by deterministic rules, reviewed by a person when the rules
          can’t confirm a value, and delivered as structured data.
        </p>
        <p className="text-muted">
          This site is a static copy built from a recorded snapshot of {docs}{" "}
          {docs === 1 ? "document" : "documents"}. It runs no pipeline and processes nothing new.
          Look at the <Link href="/documents">documents and their results</Link>, or at{" "}
          <Link href="/runs">how every stage ran</Link>.
        </p>
      </div>

      <Section id="pipeline-heading" title="The pipeline">
        <ol className="flex flex-col gap-2">
          {STAGES.map((stage, i) => (
            <li key={stage.name} className="grid grid-cols-[max-content_1fr] gap-x-3">
              <span className="font-mono text-muted" aria-hidden="true">
                {i + 1}
              </span>
              <span>
                <span className="font-medium">{stage.name}.</span> {stage.what}
              </span>
            </li>
          ))}
        </ol>
        <p className="text-muted">
          Each stage is its own job on a durable queue in Postgres, run by its own worker as its own
          database role. A failing stage is retried; one that keeps failing stops as failed until
          an operator retries it. The components and their trust boundaries:{" "}
          <a href={repoDoc("docs/architecture.md")}>docs/architecture.md</a>.
        </p>
      </Section>

      <Section id="verified-heading" title="Verified, not claimed">
        <p>
          Every accuracy, cost or latency figure this project publishes comes from a recorded run
          listed in the <a href={REGISTRY_URL}>results registry</a>, with its run ID, and failed
          runs are listed too.
        </p>
        <p className="font-medium">
          Published result, labels unaudited: on all 100 CORD v2 test receipts, a local{" "}
          <code>qwen3.5:9b</code> reading the photo and its OCR text got 0.8867 of the
          receipt-level fields right on average over three repeats, and every field and line item
          right (add-ons not counted) on 42 to 43 receipts (run <code>eval-20270101-080930-822-be3d</code>). The first run, under an earlier
          prompt, schema and parser, scored 0.8552 and 32 (run <code>eval-20261229-185722-031-075b</code>). The rules
          baseline scored 0.1831 on the same receipts (run{" "}
          <code>eval-20261229-172103-830-4cbd</code>). The dev screening that chose the model, its
          negative results and its caveats are in the{" "}
          <a href={repoDoc("docs/evals/0.md")}>Eval 0 write-up</a>.
        </p>
        <p className="text-muted">
          How accuracy is measured: <a href={repoDoc("docs/evals/dataset.md")}>dataset</a>,{" "}
          <a href={repoDoc("docs/evals/metric.md")}>metric</a>,{" "}
          <a href={repoDoc("docs/evals/running.md")}>running an eval</a> and the{" "}
          <a href={repoDoc("docs/evals/gate.md")}>CI gate</a>.
        </p>
        <h3 className="font-semibold">Recorded measurements</h3>
        <p className="text-small text-muted">
          Registry entries, with their own labels. Neither is an extraction eval, and the registry
          quotes only published eval rows as results, so their figures are in the run records,
          not here.
        </p>
        <ul className="flex flex-col gap-3">
          {REGISTRY_ENTRIES.map((entry) => (
            <li
              key={entry.runId}
              className="flex flex-col gap-1 rounded-panel border border-border bg-surface p-3"
            >
              <span className="font-mono text-small">{entry.runId}</span>
              <span className="text-small text-muted">{entry.label}</span>
              <span className="text-small">{entry.scope}</span>
              <a href={repoDoc(entry.record)} className="text-small">
                Run record
              </a>
            </li>
          ))}
        </ul>
        <p className="text-small text-muted">
          Failed runs in the registry:{" "}
          {FAILED_RUNS.map((run, i) => (
            <span key={run.runId}>
              {i > 0 ? "; " : ""}
              <span className="font-mono">{run.runId}</span> ({run.what})
            </span>
          ))}
          .
        </p>
      </Section>

      <Section id="security-heading" title="Security model, in brief">
        <ul className="flex list-disc flex-col gap-2 pl-5">
          <li>
            Documents, and everything extracted from them, are treated as data. The prompt marks
            document text as data, but that does not stop prompt injection: on a synthetic attack
            set some attacks changed the model&apos;s output. Model output is therefore checked by
            deterministic rules against the parsed text, and anything unconfirmed goes to review.
            That does not catch every attack: a line planted on the page is in the parsed text
            too.
          </li>
          <li>
            Untrusted files are parsed in an isolated container: its supervisor holds only the
            SETUID, SETGID and KILL capabilities and parses each document in a fresh non-root child
            with none, on a read-only root filesystem, no network except the trusted parse driver on an internal
            network, no secrets, and CPU, memory and time limits.
          </li>
          <li>
            Every tenant-owned row carries a tenant ID enforced by Postgres row-level security;
            each service connects as its own role, and none bypasses it.
          </li>
          <li>
            Each credential lives only where it is used: model keys in the extract worker, webhook
            signing keys in the deliver worker, none in the parser.
          </li>
        </ul>
        <p className="text-muted">
          The <a href={repoDoc("docs/security/threat-model.md")}>threat model</a> lists, for each
          boundary, the threats, the controls with the tests that show them, and what is still
          open. A passing test means no findings under that test, not that the system is safe.
        </p>
      </Section>

      <Section id="snapshot-heading" title="What this snapshot holds">
        <p>{snap.data_notice}</p>
        <p className="text-muted">
          It was exported through the API, as the app’s own pages read it. Filenames that aren’t
          a dataset’s own IDs, reviewer identities, rejection notes and webhook addresses are left
          out. How it is made: <a href={repoDoc("docs/showcase.md")}>docs/showcase.md</a>.
        </p>
      </Section>

      <Section id="run-heading" title="Run it yourself">
        <p>
          Needs Docker, uv and pnpm. From a clone of the repository, the README’s{" "}
          <a href={repoDoc("README.md", "run-it-locally")}>Run it locally</a> section starts
          Postgres, the object store and the sandboxed parser with Docker Compose, sets up the
          database, and runs the API and one worker per stage. The rules baseline needs no model
          and no key.
        </p>
      </Section>

      <Section id="links-heading" title="Source">
        <ul className="flex flex-col gap-1">
          <li>
            <a href={REPO_URL}>Repository</a>
          </li>
          <li>
            <a href={repoDoc("docs/adr")}>Architecture decision records</a>
          </li>
          <li>
            <a href={repoDoc("docs/STATUS.md")}>Current status</a>
          </li>
        </ul>
        <p className="text-small text-muted">
          Prior art exists (Unstract, Paperless-ngx, Docling-based pipelines). The work here is in
          the reliability engineering and in measuring what the pipeline does.
        </p>
      </Section>
    </main>
  );
}
