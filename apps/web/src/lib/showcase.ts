/**
 * Fixed copy for the showcase landing page (S8.2): links into the repository and the
 * results-registry entries the page points to.
 *
 * The registry (docs/PROJECT.md §12) allows only rows whose purpose is "published (test)" to be
 * quoted as results, and none exists yet: these rows are measurements. So the page names each
 * run, its own label and what it covered, and links to the record, but quotes no figure from it
 * (the rule's amendment of 2026-12-29 allows labelled measurement figures; none is shown yet).
 * apps/api/tests/test_showcase_registry.py checks that every run ID here is a registry row and
 * that every number in an entry appears in that row. No extraction eval has run.
 */

export const REPO_URL = "https://github.com/Isht-dev190/intake";

/** A file or folder in the repository, on the default branch. */
export function repoDoc(path: string, anchor?: string): string {
  return `${REPO_URL}/blob/main/${path}${anchor ? `#${anchor}` : ""}`;
}

export function repoCommit(commit: string): string | null {
  return /^[0-9a-f]{7,40}$/.test(commit) ? `${REPO_URL}/commit/${commit}` : null;
}

export const REGISTRY_URL = repoDoc(
  "docs/PROJECT.md",
  "12-results-registry-every-published-number-must-appear-here",
);

export type RegistryEntry = {
  runId: string;
  /** The registry row's purpose, as it labels itself. */
  label: string;
  /** What the run was, and what it did not cover, with the row's own caveats. */
  scope: string;
  record: string;
};

/** Registry rows the page points to: the latest passing run of each measurement. */
export const REGISTRY_ENTRIES: readonly RegistryEntry[] = [
  {
    runId: "parse-soak-20261224-103349",
    label: "Measurement: parse soak (ADR 0010 acceptance), not an extraction eval",
    scope:
      "Upload to parsed, on synthetic receipts, one at a time on the development machine with the parser limited to 2 CPUs; one repeat, no retries. The run record has the median and range.",
    record: "docs/runs/parse-soak-20261224-103349.json",
  },
  {
    runId: "fault-drill-20261229-131242",
    label: "Measurement: fault drill (ADR 0015), not an extraction eval",
    scope:
      "On a clean commit: baseline, a receipt with a subtotal, worker killed, provider down, an unreachable peer, a long outage, quota 429s, the bulkhead at its default, the queue-age alert, a 5-minute webhook outage and held replies; against a fake Ollama served by the drill script, not a real model. The record has each fault's outcome.",
    record: "docs/incidents/fault-drill-20261229-131242.json",
  },
];

/** Registry rows that failed, listed so the page reports them too. */
export const FAILED_RUNS: readonly { runId: string; what: string }[] = [
  {
    runId: "parse-soak-20261224-090005",
    what: "parse soak, failed: a stale parse-driver image could not connect to the database",
  },
  {
    runId: "fault-drill-20261225-060606",
    what: "fault drill, failed: two checks tested behaviour from before the provider pause",
  },
];
