# 0016 First eval dataset and metric: CORD v2, exact match after normalisation

Status: accepted (2026-12-21). Amended the same day after review: selection on the dev split, a blind seeded label
audit, list scoring for line items, and the attribution policy wording.
Amended 2026-12-21 (batch 3): the first published numbers come before the label audit and are marked "labels
unaudited". The audit follows later, blind to model output where the auditor has not yet looked at it.
Amended 2026-12-24: the scalar fields scored (fixed in 3.1, `CORD_V2_FIELDS`) are `subtotal`, `tax`,
`service_charge`, `discount`, `total`, `cash` and `change`; `cash` and `change` count in the winner metric
(`docs/evals/metric.md`).

## Context
- **CLAUDE.md §4:**
  - every published number traces to a run ID;
  - spread is reported, with at least 3 repeats;
  - a sample of dataset labels is audited before being treated as ground truth;
  - LLM judges are secondary, and validated against human labels.
- **Licences checked 2026-12-21** (`docs/research/2026-12-21-local-models-and-datasets.md` §5):
  - **CORD v2:** CC-BY-4.0. 1,000 Indonesian receipts (800 train, 100 dev, 100 test). Store and payment fields were
    removed before release.
  - **katanaml invoices:** an MIT tag, but the upstream source is unchecked. 501 invoices, 26 in the test split, and
    they look synthetic.
  - **FUNSD:** non-commercial only, with no redistribution.
  - **SROIE:** no licence found.

## Options
1. **Do nothing:** no eval. This contradicts the project's "verified, not claimed" theme.
2. **CORD first.**
3. The invoice dataset first.
4. CORD and the invoice dataset together in Eval 0.
5. Our own synthetic invoices (template plus random values rendered to PDF).
6. FUNSD or SROIE. Rejected on licence.

## Decision
Option 2:
- **Data:** CORD v2 at a pinned dataset version. Mode selection uses a random 30-document sample of the dev split;
  published numbers use the 100-document test split (ADR 0014).
- **Label audit first, and blind:** about 30 test documents (**proposal**), drawn at random with the seed recorded, and
  audited before any model output on them has been seen. Label errors found are recorded, and either corrected in our
  own versioned overlay or the document is excluded, with the reason logged. Every registry row records the overlay
  version.
- **Fields:** only fields CORD actually labels (menu items, subtotal, tax, total). The exact list is fixed in 3.1.
  Vendor name can't be scored, because store info was removed.
- **Line items** are scored as a list: each predicted item is matched to at most one labelled item, and item-level
  precision and recall are reported. The exact matching rule is fixed in 3.1, before the first run.
- **Metric:**
  - per-field exact match after documented normalisation (numbers parsed with Indonesian-style separators handled,
    whitespace and case rules written down);
  - a "document fully correct" rate;
  - spread across at least 3 repeats;
  - fuzzy similarity reported as secondary only;
  - an LLM judge only as a secondary signal, after measuring its agreement with human labels.
- **Licence handling:**
  - CC-BY attribution appears wherever CORD samples or outputs derived from them are shown, including the showcase.
  - Our policy (not a legal conclusion): recorded model outputs derived from CORD carry the same CC-BY attribution.
- **Later:**
  - the invoice dataset joins in S3.1, after its upstream licence is checked;
  - synthetic files (option 5) supply the adversarial and security fixtures in S5.

## Consequences
- **Easier:** a real-scan, permissive dataset with a fixed split, so results are comparable across runs and models.
- **Harder:** receipts, not invoices, and Indonesian number formats need careful normalisation.
- **Regret risk in 12 months:** CORD's fields don't show invoice-specific behaviour (tax IDs, line-item tables).
  Mitigation: the invoice dataset in S3.1 and synthetic invoices in S5.

## Cost
$0 at 1x, 10x and 100x for the data. Run cost is local GPU time plus the free tier (ADR 0014).

## Revisit when
- The label audit finds more than 5% of audited fields wrong (a planning threshold).
- CORD's licence or availability changes.
- S3.1's licence check passes for the invoice dataset.
