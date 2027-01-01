# The dev holdout: `qwen3.5:9b` or `qwen3.5:27b`

Everything down to "Outcome" was written and committed on 2026-12-31 (52b072e), **before any run on these documents**.
No number in this file is a published result.

## Why
On the seeded 30-document dev sample, Ollama hybrid scored 0.9320 with `qwen3.5:9b` (`eval-20261231-135027-894-b5b3`)
and 0.9412 with `qwen3.5:27b` (`eval-20261231-141407-634-ae58`), with 96 fields correct in both and about 5 times the
latency for the larger model. The prompt was written from those same 30 documents. The maintainer approved running both
on the other 70 dev documents to choose between them. The test split is not used.

## The sample
`intake_evals.adapters:dev_holdout`: the dev ids `cord.dev_sample_ids` leaves out (`cord.dev_holdout_ids`), 70 of 100.
Configs: `evals/configs/dev-holdout-ollama-hybrid.json` and `dev-holdout-ollama27b-hybrid.json`, 3 repeats. They pin the
model digest, prompt hash and parser version of the two dev records above, so a run that finds another value stops
before any call.

A holdout record says so in two places: `configuration.sample_set` is `dev-holdout` and its name ends in
`/dev-holdout`. `harness.check_run_config` refuses one without the other, and a holdout run given a document of the
30 is refused. The gate pairs records by name, split and sample set; `check_same_sample` refuses to compare the two
sets; the winner rule, `winners.json` citations and `publish` refuse a holdout record.

## The rule (fixed before the runs)
- **Primary metric:** micro field accuracy (`docs/evals/metric.md`), the mean over the 3 repeats.
- **Comparison:** 27B minus 9B on the same documents, with a paired percentile bootstrap 95 % interval over documents:
  10,000 draws, seed 20261231, both models scored on each draw (`intake_evals.paired`, plan
  `evals/configs/dev-holdout-comparison.json`).
- **Verdict:** recommend `qwen3.5:27b` only if the interval's lower end is above 0. Otherwise recommend `qwen3.5:9b`,
  for its speed. The maintainer has the final say.
- **Reported, not deciding:** fully correct, item and add-on precision and recall, median latency.
- A failed call (a timeout included, under the unchanged 120 s bound) scores its fields as missed, as in every run.
- Each configuration runs once. A run is repeated only if it stopped without a record, never because of its score.
- "Not above 0" means these 70 documents don't show an advantage, not that the models are equal.

From `apps/api`, on a clean commit, one run after the other (environment as in `docs/evals/running.md`):
```sh
uv run --no-sync python -m intake_evals run --no-cache --config ../../evals/configs/dev-holdout-ollama-hybrid.json \
  --samples intake_evals.adapters:dev_holdout --extractor intake_evals.adapters:ollama_hybrid_extractor --gpu "<GPU>"
uv run --no-sync python -m intake_evals run --no-cache --config ../../evals/configs/dev-holdout-ollama27b-hybrid.json \
  --samples intake_evals.adapters:dev_holdout --extractor intake_evals.adapters:ollama_hybrid_extractor --gpu "<GPU>"
uv run --no-sync python -m intake_evals paired --baseline ../../docs/runs/<9B>.json --candidate ../../docs/runs/<27B>.json
```

## Contamination
The holdout is unseen by the prompt's error analysis, not untouched. Found by searching the docs, follow-ups, code
comments, commit messages and run records for the 70 ids, before the runs:

| Document | What was looked at |
|---|---|
| `cord-v2-dev-0091` | Its image, by eye, for how add-ons are charged: `receipt-rules-v9` and follow-up 975, the same change as receipt-v3 and its prompt rule |
| `cord-v2-dev-0004`, `-0025`, `-0077` | Label values quoted by the label audit and follow-up 186 (printed symbols, units in quantities) |
| `cord-v2-dev-0000` | The browser checks' upload: a 9B extraction of it was seen in screenshots, under earlier prompts |
| `cord-v2-dev-0088`, `-0093` | Their images, by eye, for orientation only (`cord-orientation-20261229-223723-293-7889`) |

Wider, not by name in a design note:
- The label audit (`label-audit-20261227-084103-199-ffea`) read all 100 dev labels and also flagged `-0005`, `-0049`,
  `-0061`, `-0094` and `-0095`; its record quotes their values.
- receipt-v3's add-on mapping and bound come from counts of `menu.sub` over all dev labels (18 receipts,
  `intake_schemas.receipt`), so every holdout document with a labelled add-on had a part in them.

The prompt, schema and rules are the same for both models, so contamination would lift both scores rather than favour
one. The comparison is still repeated without the documents in the table, and again without the wider group too (the
plan's two exclusion sets). The verdict is the one on all 70. Looking that nobody wrote down can't be ruled out.

## Outcome (added after the runs)
Dev holdout, selection only, labels unaudited; 70 documents, 3 repeats, 210 live calls each, none failed.

| | `qwen3.5:9b` (`eval-20261231-173111-084-0d0f`) | `qwen3.5:27b` (`eval-20261231-182030-131-694f`) |
|---|---|---|
| Field accuracy | 0.9208 (244 of 265) | 0.9542 (250 of 262) |
| Fully correct | 0.6571 | 0.7000 |
| Items: precision, recall | 0.8235, 0.8750 | 0.8598, 0.8812 |
| Add-ons: precision, recall | 0.8333, 0.7500 | 0.9000, 0.9000 |
| Median latency per document | 9.181 s | 25.263 s |

Spread across the repeats is 0 on every score: the three repeats are identical, so they say nothing about noise.

**Verdict by the rule: `qwen3.5:9b`.** The 27B scored higher, by 0.0334, but the 95 % interval is -0.0105 to 0.0802 and
its lower end is not above 0 (`paired-comparison-20261231-200204-997-ff73`). It made fewer field errors on 9 documents, more on
5, and as many on 56. The larger model may well be better; 70 documents don't settle it.

| Documents | 27B minus 9B | Interval | Rule |
|---|---|---|---|
| All 70 | +0.0334 | -0.0105 to 0.0802 | 9B |
| 63, without those looked at by name | +0.0207 | -0.0206 to 0.0665 | 9B |
| 51, also without the wider group | +0.0317 | -0.0060 to 0.0792 | 9B |
| 62, post hoc: the 63 without `cord-v2-dev-0003` | +0.0211 | -0.0216 to 0.0680 | 9B |

- **Contamination found after the runs:** the prompt's add-on example `70%` appears in one dev label only,
  `cord-v2-dev-0003`, a holdout document. The last row, not pre-registered, leaves it out too
  (`paired-comparison-20261231-200252-911-f7c5`). Both models got all its fields right.
- **Where they differ** (recomputed from both records 2027-01-01; the same in all 3 repeats): the 9B got tax or service
  charge wrong on seven documents (`-0025`, `-0038`, `-0045`, `-0059`, `-0070`, `-0092`, `-0094`), the 27B on two
  (`-0092`, `-0095`). The 27B missed the subtotal on 5 documents, the 9B on 2. Each got one total wrong: the 9B on
  `-0053`, the 27B on `-0049`, where the label has no total and it gave one. The 9B gave a discount the label does not
  have on 4 documents, the 27B on 1. The 27B cut one cash amount short (`-0056`: `20.` for
  `20.000`). The 9B's one change error is `9,000` where the label reads `:9,000` (`-0004`).
- **Latency:** the 9B was slower here than on the 30 documents (5.083 s). The same document, with the same output, took
  about twice as long in its slowest repeat as in its fastest (median), and one call took 110.9 s, near the 120 s
  bound. Other work on the GPU machine is the likely cause, not checked, so 9.181 s overstates the 9B's own time.
- **The holdout is used.** Its scores and error list are known now, so a prompt changed from them needs other documents
  to be measured on.
