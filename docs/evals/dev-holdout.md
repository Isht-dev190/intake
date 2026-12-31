# The dev holdout: `qwen3.5:9b` or `qwen3.5:27b`

Written and committed on 2026-12-31, **before any run on these documents**. No number in this file is a result.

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
