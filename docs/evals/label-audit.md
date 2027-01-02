# Label audit of CORD v2 (section 3.1, ADR 0016)

Status: built; two recorded runs with equal findings: `label-audit-20261227-084103-199-ffea` (commit `e45fcd3`,
clean tree; the one to cite) and the earlier `label-audit-20261227-075334-959-46cc` (commit `b6a9b54`, dirty tree).
Every count below is copied from those records' `summary` and `documents`. No other number here is a result.

## What it is, and what it is not
- `python -m intake_evals audit-labels` (`intake_evals.audit`, check version `label-audit-v1`) reads each dev and test
  label **as released** (the overlay is not applied), maps it with `cord.map_gt_parse`, and checks whether the
  labelled values agree with each other. It uses no model, no LLM judge and no image. The findings are a pure function
  of the label text and the code, and `audit-labels --verify RECORD` re-runs them and compares.
- It is **not** the blind audit ADR 0016 asks for, where a person compares labels with the image. It can find labels
  whose numbers disagree. It cannot find a label that agrees with itself but not with the receipt. The overlay stays
  `audited: false`, and published numbers stay marked "labels unaudited".
- An arithmetic mismatch is not proof of a label error. The printed receipt may itself be wrong, or carry an amount
  nobody labelled, and the checks know only the explanations listed below.

## Checks and classes
Checks: `mapping`, `amount_format` (norm-v1 can't read an amount, or the amount is labelled in several boxes),
`missing_fields` (no total, no items, an item with no name), `duplicate_items`, `line_arithmetic` (quantity x unit
price = price), `items_vs_subtotal`, `total_arithmetic` (subtotal or items + tax + service - |discount| = total) and
`payment_arithmetic` (cash - change = total). A check that cannot run on a label (a missing or unreadable input) is
listed under `skipped` with the reason, and `checks_run` counts where each check ran.

Classes:
- `inconsistent`: the labelled values contradict each other, and none of the explanations below applies. Only these
  documents become exclusion candidates.
- `ambiguous`: a mismatch or oddity that a known receipt convention could explain. The explanation is named:
  - rounding: `rounding:1` (off by at most 1), or `rounding:100` / `rounding:500` (the labelled amount is the expected
    one rounded down or up to that unit; first values, recorded in `parameters`);
  - prices or subtotals that include tax: `tax_inclusive` (combined as `tax_inclusive&discount_applied` and similar);
  - amounts the mapping drops that make the sum agree: `with_sub_item_prices`, `with_item_discounts`,
    `with_total_etc`, `with_other_payments`, `with_sub_total_etc`;
  - other readings: `change_sign`, `missing_prices_from_unit_price`, `without_duplicate_items`;
  - `unmapped_present:<path>`: a dropped amount is present but does not make the sum agree.
- `parse_ours`: our mapping or normaliser can't read a value that the label holds as printed: a unit after a quantity
  (`1Prs`), a printed symbol before an amount (`*46000`, `:9,000`), or the same amount boxed twice and joined by mapping
  rule 3.
- `parse_label`: the labelled value is not a clean value of its field (key text inside an amount; a key labelled twice
  with different values).

## Result of `label-audit-20261227-075334-959-46cc` (labels as released, dirty tree)
Inputs: both parquet files hashed on disk and equal to the manifest. The record stores the `labels.jsonl` sha256 of
each split.

| Split | Documents | With any finding | inconsistent | ambiguous | parse_ours | parse_label | Exclusion candidates |
|---|---|---|---|---|---|---|---|
| dev | 100 | 17 | 0 | 15 | 3 | 1 | 0 |
| test | 100 | 28 | 1 | 25 | 3 | 0 | 1 |

The columns count documents with at least one finding of that class. One document can count in several columns.

- **The one inconsistent document:** `cord-v2-test-0071`, `payment_arithmetic`: cash `200200` - change `22000` does
  not equal total `198000`. No explanation in this check version fits. It is the only entry in
  `evals/configs/label-exclusions-v1.json`. Nobody has looked at the image.
- **Problems in our own mapping and normaliser (`parse_ours`)**, all from `amount_format`:
  - `cord-v2-dev-0025`: quantities with units (`1Prs`, `1Gls`);
  - `cord-v2-dev-0004`, `cord-v2-dev-0077`, `cord-v2-test-0076`: printed symbols (`:`, `*`);
  - `cord-v2-test-0013`, `cord-v2-test-0058`: one amount boxed twice.

  Each of these values is scored as text, so a correct numeric prediction never matches it.
- **Amounts boxed twice with different values** (`ambiguous`, `joined_different_amounts`): `cord-v2-test-0095`
  (`cash`) and `cord-v2-test-0099` (`tax`). norm-v1 drops the space that mapping rule 3 inserts, so these score as a
  wrong amount: `"6,818 0"` is read as 6.818. This affects scoring today (follow-up 185).
- **Label format (`parse_label`):** `cord-v2-dev-0029`, discount labelled `Discount(0%)`.
- The per-check counts by class, the skip reasons and every finding with its field paths and values are in the
  record.

## Opt-in exclusions (a proposal for the maintainer; off by default)
- `audit-labels --exclusions-out evals/configs/label-exclusions-<v>.json --exclusions-version <v>` writes the record's
  exclusion candidates as a list (format `label-exclusions-v1`). Each entry carries the sample id **and** the sha256
  of the released `ground_truth` string, plus the audit run ID. A list file is never overwritten: a change is a new
  version.
- A run config opts in with `"label_exclusions": "v1"`. The default is `null`, which excludes nothing. Before any
  call, the CLI drops the listed samples, fills `label_exclusions_sha256` with the list's content hash, and appends a
  note naming the dropped ids. A listed sample whose label sha256 differs from the list's is refused, so an entry
  never applies to a label it was not written for. `CordSplit` samples carry `label_sha256` for this purpose.
- The list is **never applied to an existing record**. Records are not edited, and re-scoring reads the samples a
  record holds. Two records that differ in exclusions differ in sample ids, so `winner` and `gate` refuse to compare
  them.
- Until the maintainer decides, two guards hold: a run on the test split may not opt in (`LabelExclusionError`), and
  `publish` refuses any record whose run used exclusions, since `eval_results` and `/runs` can't show them yet
  (follow-ups 188, 214).
- For the maintainer to decide: whether published (test) runs may use the list at all; whether a confirmed entry
  should instead go into a new overlay version after someone looks at the image (the overlay is the reviewed path in
  ADR 0016); and whether the record summary should print the list's version.

## Running it
From `apps/api`: `uv run --no-sync python -m intake_evals audit-labels` (add `--splits dev` for one split, or
`--no-parquet-hash` to skip hashing the parquet files). `uv run --no-sync python -m intake_evals audit-labels
--verify docs/runs/<record>.json` exits 0 when a re-run gives the same findings, 1 when it differs, and 2 when it
refuses (another check version, or other label files). Records are written as `docs/runs/label-audit-<id>.json`.

`--overlay` (follow-up 191) audits the labels **after** the label overlay instead: each of its corrections applied to
the mapped label (a corrected value is read as corrected in the arithmetic, not from the label's boxes; a correction
whose `was` no longer matches refuses the run), and its excluded documents left out and listed in
`overlay.excluded`. A correction or exclusion of an audited split that names no document of that split in the
snapshot refuses the run too (a typo'd or stale id); entries of a split the run does not read are outside it. The record says so with `overlay.applied: true` and the overlay's version and sha256, and its
attribution names the overlay; `--verify` re-runs such a record after the overlay and refuses (exit 2) if the
overlay's sha256 is not the record's. It does not write an exclusion list (`--exclusions-out` keys on the labels as
released). With overlay v0 (no corrections, no exclusions) it finds what the as-released audit finds. No CI job has
the CORD snapshot, so `--verify` runs by hand only.
`gate-ci`, `gate-changes`, `score` and `winner` read only `eval-*.json` and ignore these records
(`tests/test_audit.py`).

## Image checks from the dev error analysis (2026-12-31)
While tracing the scalar and item errors of the Ollama hybrid dev run `eval-20261229-194707-281-9dc0` (all three
repeats gave the same outputs), these dev images were looked at by eye against their labels. Dev split only; no test
label, output or image was opened. This is not ADR 0016's blind audit: the overlay stays `audited: false`.

Labels that no correct extraction can match (label noise; the prompt was **not** changed to fit them):
- `cord-v2-dev-0029`, discount: the receipt prints `Discount (0 %)` with no amount beside it. The label holds that
  text (`Discount(0%)`, already `parse_label` above), so the right output, null, scores as `missed`.
- `cord-v2-dev-0016`, line item: the item line prints a quantity, a name blurred by the dataset's anonymisation and
  20,000; a separate line `TT 20,000` sits under it. CORD labels the item's name as `TT`, so the item's key can't
  be matched. No line labelled as a subtotal is printed.
- `cord-v2-dev-0086`, line item: printed `LEMONADE 22OZ` with a narrow space; the label is `LEMONADE22OZ`.

Labels that matched the image (the errors were the model's):
- No subtotal line is printed on `cord-v2-dev-0006`, `-0009`, `-0024`, `-0033` or `-0064` (nor a line labelled as
  a subtotal on `-0016`); the label's absent subtotal is right, and the model's subtotal (the total, each time) is
  spurious.
- `cord-v2-dev-0086` is paid by e-money (`OVO 0176 26,000`), not cash; the label's absent cash is right.

Not a label error but a mapping convention for the maintainer: CORD's `menu.sub` lines (add-ons such as `Ice 1.000`
or `PEARL (R) 4,000` under an item; dev 0022, 0071, 0084) are dropped by `cord.map_gt_parse`, while the model lists
them as their own items, which lowers item precision. The receipt schema has no field for them. Resolved
2026-12-31 (the maintainer's decision): receipt-v3 maps them to the item's add-ons and metric-v2 scores add-ons apart.

## Confidence / what I could not verify
- Whether any flagged label is actually wrong: the audit looked at no image (the dev images named in the section
  above were looked at by eye, once, by one reviewer).
- The rounding units (100, 500) and the 1-unit tolerance are first values. They are generous, so a real error of
  that size counts as `ambiguous`.
- `unmapped_present` and the combined `tax_inclusive&...` readings are permissive by design. They prefer `ambiguous`
  over a false `inconsistent`.
