# Prompt candidates: error analysis, predictions and how to run them

Written 2026-12-31, **before any run of a candidate** (revised once after review, also before any run). Sections 1 to 5 are as
written then; section 6 has the runs of 2027-01-01. None was adopted and the default prompt is unchanged.
Everything here is from the 30-document CORD v2 dev sample: selection only (dev), labels unaudited. The other 70 dev
documents and the test split were not opened.

## 1. What is wrong today
Read from the stored outputs of the receipt-v3 dev runs, each error judged by eye on its receipt. The counts are
recomputed from the records by `evals/tests/test_prompt_error_analysis.py`; the class of an error is a judgement.

| Short name | Run | Configuration |
|---|---|---|
| 9H | `eval-20261231-135027-894-b5b3` | `qwen3.5:9b`, hybrid |
| 27H | `eval-20261231-141407-634-ae58` | `qwen3.5:27b`, hybrid |
| 9I | `eval-20261231-135908-958-0ef3` | `qwen3.5:9b`, image-first |
| 27I | `eval-20261231-145405-144-5108` | `qwen3.5:27b`, image-first |

In each run the three repeats gave the same answers, so the counts are per repeat.

**Scalar fields** (30 errors over the four runs):

| Class | Kind | 9H | 27H | 9I | 27I | Dev documents |
|---|---|---|---|---|---|---|
| Tax and service charge swapped | wrong slot | 2 | 0 | 4 | 0 | 0035, 0057 |
| The total repeated as subtotal | spurious | 1 | 0 | 2 | 0 | 0016, 0033 |
| A payment line read as a discount | spurious | 0 | 1 | 2 | 2 | 0033, 0055 |
| An item's discount read as the bill's | wrong slot | 1 | 0 | 1 | 0 | 0008 |
| A subtotal printed under another label (TOTAL before tax, NET) | missed | 0 | 2 | 0 | 2 | 0065, 0082 |
| Lines the OCR text lacks, though the image shows them | missed | 2 | 0 | 0 | 0 | 0033 |
| A printed leading dot copied (`.7,000`) | format | 0 | 2 | 0 | 2 | 0066 |
| Label noise (`Discount(0%)` as the value) | label | 1 | 1 | 1 | 1 | 0029 |
| **All** | | **7** | **6** | **10** | **7** | |

- **No scalar error is a misread digit.** The amounts are read right and put in the wrong place, repeated or left out.
- **The two models fail differently.** The 9B's swaps and repeats never happen on the 27B; the 27B's strict subtotal and
  literal dots never happen on the 9B. A prompt fix for one model may do nothing for the other.

**Line items** (matched on name and price): 30 labelled items unmatched over the four runs.

| Class | 9H | 27H | 9I | 27I | Dev documents |
|---|---|---|---|---|---|
| Label noise: spacing or a damaged glyph in the label's name | 4 | 5 | 5 | 5 | 0030, 0084, 0086 |
| Filing the label does its own way (`50%` printed under the name) | 1 | 1 | 0 | 1 | 0002 |
| A line level with the items filed as an add-on | 2 | 0 | 0 | 0 | 0082 |
| Quantity left in the name | 1 | 0 | 1 | 0 | 0029 |
| Name missed (small print in a large photo) | 1 | 0 | 1 | 0 | 0016 |
| Format or slot: the leading dot, the price in `unit_price` | 0 | 1 | 0 | 1 | 0066 |

One of the 0084 names in 9H also carries an OCR character. 27H also files two unpriced lines of 0022 as items (two extra
items, two missed add-ons). **Matched but not exact**: 14 items (5, 1, 6, 2), **all of them `unit_price` only**: the one
printed amount copied into it (0081, 0099), or the first of two left out (0016, 0029). The prompt has no rule for
`unit_price`.

**Add-ons**: 19 predicted ones match no label (5, 5, 4, 5). Label spacing or punctuation: 7 (0084, 0099); 9I's 3 on 0099
carry the price in the name; `50%` on 0002: 3; an item's discount lines on 0008 (the 27B): 4; the zero-priced lines of
0082: 2. Of the 16 missed labelled ones, 11 are label noise.

**What this leaves.** About two thirds of the unmatched items are the labels' own spelling, so item scores have a ceiling
no prompt can move. Labels are not changed here: choosing corrections by looking at model errors would bend the score
(ADR 0016 asks for a blind audit).

## 2. The candidates, and what each is expected to do
Each adds one sentence to the rules in `extract.PROMPT_TEMPLATE` (exact text: `intake_evals.prompt_candidates`). None
quotes a receipt. The wording still comes from these 30 documents, so any gain on them is in-sample.

| Candidate | Change | Should fix | May break |
|---|---|---|---|
| `own-line` | Each amount in the totals comes from the line its own label is on; one printed line fills one field only | Swaps: 0057 (9H, 9I), 0035 (9I). Repeated total: 0016 (9H, 9I), 0033 (9I). **Nothing on the 27B** | A subtotal equal to the total on its own line (0008, 0071, 0082, 0084, 0086, 0087, 0099: right today in 9H) could be dropped as a repeat; amounts whose label is on the line above or beside them |
| `two-amounts` | Two amounts on an item: unit price, then price; one amount: it is the price, `unit_price` null | `unit_price` copies: 0081 (9H, 9I), 0099 (9I). Missing ones: 0016 (27H, 27I), 0029 (27I). Not 0066: its price would move to the right field but keep its leading dot | Items with a discount or a tax amount beside the price; an item whose single amount is printed as a unit price; no scalar field should move |
| `level-line` | A line level with the items, not indented under one, with its own count and price is an item, also at price 0 (follow-up 978) | 0082 (9H: two items back, two false add-ons gone) | Add-ons that are right today: `Ice` on 0071 has a count and a price, and only a small indent says it is an add-on; the three `Rp. 0` lines of 0099 are almost level (they have no count, so the rule does not name them, but it may pull them); `PEARL ( R )` on 0084 is clearly indented and has no count. That is up to 3 of the 7 add-ons 9H matches (0071 and two on 0099) against a gain of 2 items. Text-first can't see indentation |

**Most each can do on 9H**, if every prediction holds and nothing breaks: `own-line` 3 of the 7 field errors (documents
0016 and 0057), `two-amounts` 5 exact items (one document), `level-line` 2 items and 2 false add-ons (one document).

**Considered and not built** (three is the cap; follow-up 1051):
- *A payment is never a discount*: 5 errors, none in 9H. The sample has **no real discount at all** (the one label is
  `Discount(0%)`), so the harm of such a rule could not be seen here.
- *A TOTAL before the tax, or NET, is the subtotal*: 4 errors, only on the 27B. It loosens the rule that removed 6 spurious
  subtotals (`eval-20261231-110916-762-a954`). Worth writing only if the 27B becomes the model.
- *Report a value once*: refused. Seven of the 30 receipts print a subtotal equal to the total, and both are right.
- *Trust the image where the OCR text has gaps*: 2 errors, on one receipt in one run.
- *Text-first's amounts in `quantity`* (follow-up 973): one rewording was measured and did not help
  (`eval-20261231-140818-219-4446`). Its OCR text loses columns and whole lines, which no wording restores. Left as the
  measured negative result.

## 3. Levers other than the prompt (analysis only)

| Lever | What the stored outputs show | Worth a run? |
|---|---|---|
| **Agreement between two models** as a review signal | The seven scalars of 9H against 27H: same on 23 documents, 1 of them wrong (0029, label noise); different on 7, 4 of them wrong. Against 27I: same on 21, none wrong; different on 9, 5 wrong | **Yes, and it needs no run**: count it on stored outputs of both models on documents nobody tuned on. A proposal, below |
| Agreement between hybrid and image-first of **one** model | 9H against 9I: same on 27 documents, 4 of them wrong; different on 3, 1 wrong. One model repeats its own mistakes | No |
| A second pass when the arithmetic fails | In 9H the sum and change rules fail on 4 documents (0002, 0008, 0013, 0055), one of them with a wrong field; they pass 0016, 0033 and 0057, wrong but consistent (a swap keeps the sum). 27H: 5 documents, one wrong | No. It would re-ask about mostly right answers and miss most wrong ones |
| Image size | Image-first's input tokens stop growing at 4,019: the five photos of 1836 x 3264 and larger share it, so the largest are scaled down before the model sees them. Only the lost name on 0016 looks like lost detail | Later: cropping to the paper is the useful form, and it is a parser change (follow-up 1055) |
| Orientation | All 30 photos are upright by eye | No, not on this sample |
| `num_ctx` | The longest call used 5,282 of 8,192 tokens; none was cut | No |

The arithmetic and review counts are from the validate rules (`receipt-rules-v9`, exact grounding) run over the two
hybrid records: `grounding-report-20261231-190323-639-eb7b` (9H) and `grounding-report-20261231-190329-473-92cc` (27H).

> **Proposed, waiting for the maintainer (departs from ADR 0014 and D36; nothing is built).** Send a document past review
> only if two different models agree on every scalar field, in place of, or beside, the OCR grounding rule. Under today's
> rules 29 of 30 documents go to review in 9H and 27H alike, 18 of them fully correct (the two reports above). The cost
> is a second model call per document (the 27B's median is 27.0 s). Thirty documents, all in-sample for the prompt, can't support the change; the
> evidence to ask for is the wrong-while-agreeing count on documents not used here (follow-up 1053).

## 4. How a candidate runs
- A config names it: `"prompt_candidate": "own-line"`, with a `name` ending in `+own-line` and the candidate's own
  `prompt_sha256` stated. An edited candidate, a changed default prompt or the wrong extractor stops the run before any
  call (`harness.check_prompt_candidate`).
- The default prompt, its hash, the gate and `gate.json` are untouched: the gate pairs records by configuration name. The
  call cache key carries the prompt hash, so no call is shared between prompts. `publish`, the test split and the
  adversarial set refuse a candidate.
- Configs: `evals/configs/prompt-dev-{ollama-hybrid,ollama-image,ollama27b-hybrid}-{own-line,two-amounts,level-line}.json`,
  each equal to its `eval0-dev-` config apart from the name, notes and prompt.
- `compare-prompts CONTROL CANDIDATE` reads the stored answers themselves: every fix (`+`), break (`-`), change that left
  the status as it was (`~`), answer that differs between repeats (`?`) and failed call (`!`), per document. It refuses
  records of another model, mode, parsed text, context window, output limit or sample, and any split but dev. With
  `--expect-identical` it is the control check: it fails on any changed answer and refuses replayed calls.
- The winner rule (`winner`) refuses a candidate's record: it compares modes, not prompts.
- **To adopt one**: make the same edit in `PROMPT_TEMPLATE`. The default hash then equals the measured one. The other
  candidates' hashes change, so their configs stop until rewritten. The hash test in
  `evals/tests/test_prompt_candidates.py` then fails too, until it names the new records. Then run the adversarial set
  and re-pin the gate.

### The commands, in order
From `apps/api` of a clean checkout of this branch. The parse cache of the dev sample must be in the checkout's
`evals/data/cord-v2/parsed/` (parser `+child.8`, text export `b20e2d83...`), or the run parses again through the stack
and is no longer on the recorded parse.
```sh
export INTAKE_OLLAMA_URL=http://<tailscale address>:11434 INTAKE_EVALS_GPU="NVIDIA GeForce RTX 5080 16 GB"
export INTAKE_GEMINI_MODEL=gemini-3.6-flash   # only so the settings load where a Gemini key is configured; never called
export INTAKE_EVALS_CORD_DIR=<path to the repo>/evals/data/cord-v2/raw/7f0115a4b758a71d6473b8d085751692da2fef98
r() { uv run --no-sync python -m intake_evals run --no-cache --config ../../evals/configs/$1.json \
      --samples intake_evals.adapters:dev_sample --extractor intake_evals.adapters:$2; }
c() { uv run --no-sync python -m intake_evals compare-prompts ../../docs/runs/$1.json ../../docs/runs/$2.json $3; }

# A. 9B hybrid, the current default. The recorded run spent 8.5 minutes in model calls; expect about that for each.
export INTAKE_OLLAMA_MODEL=qwen3.5:9b
r eval0-dev-ollama-hybrid ollama_hybrid_extractor              # 1. the control
c eval-20261231-135027-894-b5b3 <control> --expect-identical    #    exit 1: stop (section 5, rule 1)
r prompt-dev-ollama-hybrid-own-line ollama_hybrid_extractor    # 2. the only one that can move the scalar score
c <control> <own-line>
r prompt-dev-ollama-hybrid-two-amounts ollama_hybrid_extractor # 3.
c <control> <two-amounts>
r prompt-dev-ollama-hybrid-level-line ollama_hybrid_extractor  # 4. the riskiest, for the smallest gain
c <control> <level-line>

# B. 9B image-first, only if own-line passed A: twice as many of its errors are here (6 of 10 fields). 8.9 minutes each.
r eval0-dev-ollama-image ollama_image_extractor
c eval-20261231-135908-958-0ef3 <control> --expect-identical
r prompt-dev-ollama-image-own-line ollama_image_extractor
c <control> <own-line>

# C. 27B hybrid, only if the 27B is chosen, and only for a candidate that passed A. 39.7 minutes each. Of the three only
#    two-amounts has a predicted fix here (0016); the others would be run only to see that they do no harm.
export INTAKE_OLLAMA_MODEL=qwen3.5:27b
r eval0-dev-ollama27b-hybrid ollama_hybrid_extractor
c eval-20261231-141407-634-ae58 <control> --expect-identical
r prompt-dev-ollama27b-hybrid-two-amounts ollama_hybrid_extractor
c <control> <two-amounts>
```
The minutes are the summed call latencies of the four records above, so a plan, not a promise. Commit every record,
good or bad, with a registry row.

## 5. How to read the result
Fixed before the runs:
1. **The control must reproduce the recorded run**, answer for answer (`--expect-identical`). If the same prompt on the
   same parse changes any answer, right or wrong, a single changed answer under a candidate means nothing. Record that
   and stop.
2. **The spread will be 0 and is not a noise estimate**: at temperature 0 the repeats are copies. The evidence is the
   list of changed documents, not three repeats.
3. **30 documents can reject a candidate; they can't confirm one.** With documents as units, an exact two-sided sign test
   needs 6 better and 0 worse for p < 0.05 (p = 0.031; 5 to 0 gives 0.063). `own-line` can help at most 2 documents in 9H,
   the other two 1 each, so no predicted improvement can reach it. Harm could: 6 documents can get worse.
4. **Drop a candidate** if it breaks any scalar field that is right today; or breaks any item, exact item or add-on that
   matches today, in more documents than it fixes; or fixes none of the documents predicted for it. A document with both
   a fix and a break counts as worse. A fix nobody predicted is noise until explained, not a success. A document with a
   failed call (`!`) counts as neither: make that run again rather than judge the candidate on it.
5. **If one or more pass**: join them into one new candidate, run it once more here (sentences can interact), then **once**
   on documents that were not used to write it. The 70 other dev documents fit, after the model comparison is done with
   them. Fix the rule first: adopt only if more documents get better than worse (mixed ones are worse)
   and no scalar field has fewer right answers than the control. After that
   run they are spent for prompt work.
6. **Report** the in-sample number with its run ID as "dev, in-sample, selection only", never as an improvement in
   accuracy. The test split is run only for an adopted prompt, with `--rerun-reason`.

## 6. Outcome of part A (2027-01-01): none adopted
Dev, in-sample, labels unaudited, `qwen3.5:9b` hybrid, 30 documents x 3, spread 0. The control gave the recorded run's
answers on all 30 documents. Every candidate broke a totals field that is right today, so section 5's rule drops all three;
the extract stage's prompt is unchanged, and parts B and C were not run.

| Run | Field accuracy | Fully correct | Items P / R | Better / worse documents | Broke |
|---|---|---|---|---|---|
| control `eval-20270101-064116-264-235e` | 0.9320 | 0.6333 | 0.8814 / 0.8525 | | |
| `own-line` `eval-20270101-070020-287-db8e` | 0.9223 | 0.6333 | 0.8814 / 0.8525 | 1 / 3 | tax on 0035 |
| `two-amounts` `eval-20270101-071645-764-b624` | 0.9231 | 0.7000 | 0.8852 / 0.8852 | 2 / 2 | a spurious subtotal on 0033 |
| `level-line` `eval-20270101-073237-247-75a3` | 0.9223 | 0.6333 | 0.8710 / 0.8852 | 1 / 1 | total on 0066 |

- `own-line` fixed none of the swaps or repeated subtotals it was written for.
- `two-amounts` and `level-line` fixed what they predicted (0081 and 0082) and each broke an unrelated total, so a small
  wording change moves answers elsewhere. Neither fix can be credited to its own sentence: `own-line`, which says nothing
  about unit prices, fixed 0081 too, and `two-amounts` fixed 0082. A later try needs more documents than these 30 to tell a gain from chance.
