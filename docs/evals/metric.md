# Eval metric (`metric-v2`, normalisation `norm-v1`)

Status: accepted by the maintainer on 2026-12-24 as the Eval 0 metric (`metric-v1`, normalisation `norm-v1`).
`metric-v2` (2026-12-31, with schema receipt-v3) adds the add-on rates below and changes nothing else: every
metric-v1 number (field accuracy, fully correct, item and exact-item precision and recall) is computed by the same
rule, on the line items alone, so a metric-v2 record's metric-v1 numbers compare with a metric-v1 record's on the
same samples and outputs. It is a new version because the record's results gain the add-on numbers and the truth
gains add-ons (receipt-v3); metric-v1 is retired (`harness.RETIRED_METRIC_VERSIONS`), and records made under it are
not re-scored by this code.

Fixed in 3.2, before the first real run (ADR 0016). The code is the reference:
`evals/src/intake_evals/normalise.py` and `metrics.py`; the winner rule is
`winner.py` (ADR 0014). Every run record stores both version strings, so a change to any rule
here means a new version and a re-score, never a silent edit.

`norm-v1` is defined by the rules below. On 2026-12-26, before any recorded run, the code was
brought into line with A2 (it did not strip `rp.` at the end, so `"15.000 Rp."` was not 15000);
no version changed because no record had used the old behaviour. `evals/tests/test_normalise.py`
pins the normaliser's output table to its version, so a later change without a bump fails.

## What is scored

- **Scalar fields:** the receipt-level paths in `intake_schemas.receipt.CORD_V2_FIELDS`:
  `subtotal`, `tax`, `service_charge`, `discount`, `total`, `cash`, `change`.
- **Line items:** `name`, `quantity`, `unit_price`, `price` (same mapping).
- Truth and prediction are both values *as printed*; the same normalisation applies to both.

## Normalisation

A value's normal form is absent (`None`), an amount (`Decimal`) or text. Amount fields try the
amount rules first and fall back to the text rules; item names use the text rules only. An
amount never equals a text.

Amount rules, in order:

- **A1.** Unicode NFKC, casefold, remove all whitespace (`"15 000"` = 15000).
- **A2.** Strip affixes repeatedly: `rp.`, `rp`, `idr` at either end; `@` at the start; `x` or `×`
  at either end (`"2x"` = 2); `,-` or `.-` at the end (`"Rp 15.000,-"` = 15000).
- **A3.** One `-` at the start or end, or parentheses, makes the value negative; a leading `+` is
  dropped; two signs mean "not an amount". The sign is significant (`"-5.000"` ≠ `"5.000"`).
- **A4.** The rest must be digits with `.` or `,` between them, else "not an amount".
- **A5.** Both separators present: the rightmost is the decimal separator and must occur once
  (`"1,500.00"` = `"1.500,00"` = 1500).
- **A6.** One kind of separator: more than once is grouping (`"1.500.000"`); once with exactly
  three digits after and one to three before is grouping (`"15.000"` = 15000, `"1,500"` = 1500);
  otherwise decimal (`"12.50"` = 12.5). Rupiah is printed without cents, so `"1.500"` is fifteen
  hundred, never one and a half.
- **A7.** Groups must be well formed (first one to three digits, then exactly three).

Text rules: **T1** NFKC and casefold; **T2** collapse whitespace runs to one space and trim;
**T3** strip punctuation (Unicode category P\*) and exposed whitespace from both ends, keeping
inner punctuation (`"*Ice Tea."` = `"ice tea"`, `"ice-tea"` stays); **T4** empty means absent.

## Field status and accuracy

Each (document, scalar field) pair is one of:

| Status | Truth | Prediction | Scored |
|---|---|---|---|
| correct | present | present, equal normal form | yes |
| wrong | present | present, different | yes |
| missed | present | absent, or the call failed | yes |
| spurious | absent | present | yes |
| absent | absent | absent | no |

**Field accuracy** = correct / scored, pooled over every field of every document in a repeat
(micro-average; the winner metric, ADR 0014). Absent-absent pairs are not scored: counting them
correct would reward returning nothing on receipts that lack most optional fields. Spurious
values count as errors, so inventing a field the receipt does not show costs accuracy.

## Line items

- Items match one-to-one on the key (normalised name, normalised price): each predicted item
  matches at most one labelled item with an equal key. On key equality the maximum one-to-one
  matching is the multiset intersection, so the result does not depend on order and needs no
  assignment algorithm.
- **Item precision** = matched / predicted items (undefined when nothing was predicted);
  **item recall** = matched / labelled items. Pooled per repeat.
- **Exact items** repeat the matching on all four fields (quantity and unit price included);
  reported as exact precision and recall.
- Line items are reported, not used by the winner rule.
- An item's add-ons are not part of its key or its exact key (metric-v2): an item matches with its add-ons wrong
  or missing, so item matching stays metric-v1's.

## Add-ons (metric-v2)

- Add-ons (`line_items[].add_ons[]`, receipt-v3: CORD's `menu.sub`) are pooled per document over its items and
  matched one-to-one as multisets on (normalised name, normalised price), whatever item they sit under; exact
  add-ons on (name, quantity, price). The parent is left out so a wrong parent name is not counted twice.
- **Add-on precision** = matched / predicted add-ons (undefined when none was predicted); **add-on recall** =
  matched / labelled add-ons (undefined when none is labelled); exact precision and recall likewise. Pooled per
  repeat, mean and spread across repeats as for every rate.
- An add-on line the model lists as an item of its own costs item precision and add-on recall.
- **Fully correct with add-ons**: fully correct (below) and every predicted and every labelled add-on has an exact
  match. Reported next to fully correct, which keeps metric-v1's definition.
- Add-ons are reported, not used by the winner rule or the gate.

## Document fully correct

The call succeeded, every scored scalar field is correct, and every predicted and every
labelled line item has an exact match. A failed call is never fully correct.

## Across repeats

For each rate: the mean over repeats and the **spread** = best repeat − worst repeat. A rate
that is undefined in any repeat (no item predicted, say) is reported as undefined, not averaged
over the remaining repeats. Arithmetic is exact (fractions); records store numerator,
denominator and a float.

Latency: the median per document over all calls of all repeats (the winner rule's tiebreak),
plus the spread of the per-repeat medians. Failed calls count with the time they took.
Tokens: mean per call over the calls that reported them, with that count. Cost: total and per
call, as recorded (`$0` where it is `$0`).

## Winner rule (ADR 0014, per model, dev screening)

A beats B if mean(A) − mean(B) > max(spread(A), spread(B)), strictly. The winner beats every
other mode; otherwise the leaders are the modes no other mode beats, and the leader with the
lower median latency per document wins. If leaders tie exactly on latency, no winner is named
and the tie is reported.

`python -m intake_evals winner` first checks that the records are comparable
(`harness.check_comparable`) and exits 2 without a decision otherwise: every record is a dev-split
run that states its dataset revision, overlay version and sha256 and sample seed; all agree on
those, on `metric_version`, `normalisation_version` and the schema sha256, and on the sample ids
and their truth; and besides the rules baseline (shared by both models) they come from one model
(provider, model requested, source and digest).

## Run records and re-scoring

`python -m intake_evals run` writes `docs/runs/eval-<id>.json` with the configuration, served
model(s), git SHA and dirty flag, schema hash, the truth for every sample (CORD v2, CC-BY-4.0,
with attribution), every prediction of every repeat, and the results. `python -m intake_evals
score` recomputes the results from the stored truth and predictions only (no model call) and
fails if they differ from the stored results: the basis of the 3.4 CI gate.
