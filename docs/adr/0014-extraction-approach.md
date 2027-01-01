# 0014 Extraction: text-first by default, input mode measured in Eval 0; Pydantic as schema source

Status: accepted (2026-12-21). Amended the same day after review: Eval 0 screens four modes on the dev split and
reports on the test split, under a winner rule fixed in advance; the local model's source is pinned. Later rounds: the exact winner rule, a
default per provider, and the rules baseline's expected behaviour.

## Context
- **Candidate local models** (`docs/research/2026-12-21-local-models-and-datasets.md`):
  - `qwen3.5:9b` accepts text and images (Apache-2.0 per its card).
  - `gemma4:12b` also accepts both; its licence is to be confirmed.
- **Ollama structured output:** a JSON Schema goes in `format`. Ollama's docs advise also putting the schema in the
  prompt and setting temperature 0. Vision models accept the same `format`.
- **Gemini free tier:** used only for documents flagged as public samples (ADR 0004).
- **Field highlights:** the review screen needs boxes on the page. Docling records where each text block came from
  (to confirm in 1.4); an image-only answer has no such link.
- **One schema, four consumers:** the model's output format, validation, the review form and eval scoring
  (ADR 0007). Gemini and Ollama may each support only part of JSON Schema.

## Options
1. **Do nothing / simplest:** rules and regex over OCR text. Deterministic and free, but brittle.
2. **Text-first:** Docling text goes to an LLM with a JSON schema, then validation.
3. Image-first: the page image goes to a vision model with a JSON schema.
4. Hybrid: Docling text plus the page image go to a multimodal model.
5. Fine-tuned document models (the Donut / LayoutLM family).

## Decision
Option 2 is the default, and the input mode is a configuration setting:
- **Eval 0 selects on dev and reports on test:**
  - Screening: all four input modes (rules baseline, text-first, image-first, hybrid) on `qwen3.5:9b` and one Gemini
    Flash-family model (public samples only), 3 repeats each, over a random 30-document sample of CORD's dev split.
    The sample's seed is recorded.
  - Reporting: each model's winning mode and the rules baseline run on the 100-document test split, 3 repeats. Only
    these numbers are published as results. The screening runs are also in the PROJECT.md registry, marked "dev,
    selection only", so the choice itself traces to run IDs.
  - Choosing on dev keeps the test split unseen until the choice is made, so the published numbers are not inflated
    by selection (test-set contamination).
  - Planned call count (arithmetic, not a measurement): 630 to screen (3 LLM modes × 2 models × 3 repeats × 30
    documents = 540, plus 90 for thinking-on with `qwen3.5:9b`) and 600 to report (2 models × 3 repeats × 100
    documents). Gemini's share is 270 and 300. These counts assume one call per document per repeat; schema-repair
    calls (at most one per failed call, ADR 0015) come on top and are counted in the run record.
- **Winner rule, fixed before Eval 0 runs** (applied per model on the dev screening):
  - Accuracy is micro-averaged over all scalar fields (every field of every document pooled). Line items are reported
    separately, by item-level precision and recall, and do not decide the winner.
  - A mode's spread is its best repeat's accuracy minus its worst.
  - Mode A beats mode B if mean(A) − mean(B) is larger than the larger of the two spreads.
  - The winner is the mode that beats every other mode. If there is none, the leaders are the modes no other mode
    beats, and the one with the lower median latency per document wins. Tokens are reported, not used.
  - Thinking-on runs on the text-first mode and is eligible to win.
  - The default input mode is set per provider: each model's winning mode becomes that provider's default. If the
    rules baseline wins for a model, that model is not used for extraction by default, and this is reported as a
    finding.
  - By construction, the rules baseline should have a spread of 0 and the lowest latency (it reuses one parse artefact
    across repeats and makes no model call; confirmed in Eval 0). An LLM mode then beats it only by a lead larger than
    the LLM mode's own spread, and ties go to the rules. That is intended: a model has to clearly beat the rules to be
    worth its cost.
  - The result is recorded by updating this ADR, citing the screening run IDs.
- **Thinking mode** is off by default for extraction. Thinking-on is screened as one more configuration (text-first, `qwen3.5:9b`),
  with the same 3 repeats.
- **Model provenance:** each run records the exact model source (the Ollama library tag or the `hf.co/...` path, which
  are different artifacts) and its full digest (from Ollama's `/api/tags`), plus the pipeline's git SHA, the parser
  (Docling) version and the cost, recorded as $0 where it is $0. Before screening, a check confirms that image input is
  really used in the image and hybrid modes (for example, a question only the image can answer), because an `hf.co`
  import may load without its vision encoder (not verified).
- **Calls:** temperature 0, with the schema both in `format` and in the prompt. Every response is validated with
  Pydantic and treated as untrusted data.
- **Grounding check (proposal):** each extracted value must appear in the parsed text, or the document goes to review.
- **Schema source: Pydantic models.**
  - They live in `packages/schemas` as a small Python package that `apps/api` depends on by path (`evals/` runs in the
    `apps/api` environment, so there is one Pydantic version), and emit JSON Schema through `model_json_schema()`,
    committed next to them.
  - CI fails if the committed schema drifts from the models.
  - TypeScript types come from the API's OpenAPI document, which includes these models (D31, ADR 0007).
  - Schemas stay within the JSON Schema subset both providers accept (checked in 1.5).

## Consequences
- **Easier:**
  - Small prompts, and every provider works.
  - Values can be traced to page positions for highlights.
  - Comparing modes on one model keeps the model constant. Prompt, image size and token counts still differ and are
    recorded per run.
- **Harder:** OCR and layout errors flow into extraction unless the hybrid mode wins. Python owns the schema contract.
- **Regret risk in 12 months:** a vision-first approach turns out clearly better. Mitigation: the input-mode setting
  and the Eval 0 comparison exist for exactly this.
- **Note (2026-12-24), how rules-baseline runs are recorded:** the extract stage's `rules` mode
  (`intake_api.baseline`) writes its runs to `extraction_runs` like model calls, with `input_mode = 'text'` (it reads
  the parsed text) and `thinking = false`. Those two columns therefore don't tell it apart from a text-first model
  run: `provider = 'rules'` does (with the baseline's version as `model_requested` and `model_served`, and its
  `config_hash()` as `prompt_hash`). Queries and reports that compare modes group by provider as well as input mode.
  The rules read at most 30,000 characters of the text, the text-first prompt's bound, and set `input_truncated`
  when they read less.
- **Eval 0 winner for Ollama (2026-12-29, the maintainer):** **hybrid**. On the 30-document dev sample
  hybrid scored 0.8532 (`eval-20261227-161641-598-2228`) and image-first 0.8364 (`eval-20261227-121951-199-9ee0`),
  both with spread 0 (selection only (dev), labels unaudited), so under the rule above hybrid wins outright. The spread
  of 0 comes from deterministic decoding at temperature 0, not a measured noise floor, and the two records come from
  different commits; the maintainer took the rule as written. Hybrid and the rules baseline now run on the CORD v2
  test split (`evals/configs/eval0-test-*.json`, which name this note as their `winner_decision`). Gemini has no
  winner yet (its dev screening stops at the free-tier quota).
- **Proposed (2026-12-31, changed 2027-01-01, waiting for the maintainer): hybrid without a page image reads the text
  and always goes to review.** The unset default is per provider, as decided above: Ollama hybrid (its winner), Gemini
  text (option 2, until it has a winner); `INTAKE_EXTRACT_MODE` still sets one mode for every provider. The decision
  does not say what hybrid does with a parse that stored no page image (the page was not rendered, was over the reply's
  budget, or could not be opened). Proposed, and built: that document is extracted in text mode by the same provider,
  not refused. `extraction_runs` records the mode used (`input_mode` `text`, the text prompt's hash) and the mode asked
  for (`input_mode_requested` `hybrid`, migration 0041). Validate grounds the values only in the text the model was
  sent, and sends the document to review whatever the rules say, with the reason first in the verdict
  (`page_images_read`). Image mode still refuses such a document: it is configured to send no OCR text. A run
  configured for text is not affected.
  **Why always review:** text mode reads the same OCR text the values are then grounded in, so an amount the OCR
  misread can ground and be accepted, where a model that also saw the image could have disagreed with the text. That
  is so for every text-mode run; here it would happen to a document whose configured mode would have checked.
  Text-first is also far less accurate on receipt photos: 0.2943 (`eval-20261231-140818-219-4446`) against hybrid's
  0.9320 (`eval-20261231-135027-894-b5b3`), both receipt-v3, selection only (dev), labels unaudited. How often a parse
  stores no page image is not measured.
  **Not covered:** a parse that stored only some of its page images, or more than the 4 that are sent, still runs as
  hybrid with those, and the rules can accept it. The values of a page that was not sent come from its OCR text alone,
  so the same risk holds for them (follow-up 976).
  **For the maintainer, one of:** (a) extract from the text and let validate decide; (b) extract from the text and
  always send the document to review, as built, the strict default; (c) refuse in hybrid too, which ends the document
  `dead` (follow-up 976). And whether (b) or (c) should also hold when only some pages were sent.
- **Evidence (2026-12-30, the assistant): the image-use check.** The check "Model provenance" above asks for has run
  once: `image-check-20261227-121924-927-5165` (clean c9f004f, `qwen3.5:9b` at digest `56671c2ab938…`,
  `result: pass`; `python -m intake_evals.image_check`): three synthetic one-colour PNGs (green, red, white), one call
  each with the same prompt, each colour named correctly out of six offered. Both dev runs above and the hybrid
  test-split run `eval-20261229-185722-031-075b` name it, and an Eval 0 run in Ollama image-first or hybrid mode
  refuses to start without a passing record for the pinned digest (`intake_evals.adapters`, `image_check_runs`). It
  shows the image reaches the model, not that receipt reading uses it well (follow-up 219). For the maintainer: the
  check gates Ollama only; should Gemini's image-first and hybrid runs be gated by it too?

## Cost
$0 at 1x, 10x and 100x: local GPU time (electricity only) and the Gemini free tier on public samples. At 100x the
free-tier rate limits, which are unpublished, may block batches (ADR 0004).

## Revisit when
- Eval 0 results are in.
- A needed schema feature falls outside the shared subset.
- A provider changes how structured output works.
- Per-field accuracy falls below the review-routing threshold set in S3.
