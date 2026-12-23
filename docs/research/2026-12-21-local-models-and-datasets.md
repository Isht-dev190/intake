# Local models for extraction and candidate eval datasets
Date: 2026-12-21 | Feeds: D12 (extraction approach and models), D14 (eval dataset and metric), Eval 0 (PROJECT.md §6)
Sources are numbered [n] and listed at the end, all accessed 2026-12-21. Sizes are download sizes as shown on the
pages, not measured memory use. **No accuracy numbers appear here.** Third-party blog benchmarks exist but are not
used; Intake's numbers will come from its own recorded runs.

## 1. Hardware constraint
- The GPU machine has 16 GB of VRAM, NVIDIA's standard configuration for its laptop GPU [1]. Laptop makers
  can configure it differently, so confirm with `nvidia-smi`.
- A model must fit in VRAM together with its context (KV cache) and any page images. Measure that with `ollama ps`,
  not from download size alone.

## 2. Candidate models (Ollama library and Hugging Face)

| Model | Tag | Download size | Input | Context | Licence | Src |
|---|---|---|---|---|---|---|
| Qwen3.5 9B | `qwen3.5:9b` | 6.6–7.6 GB | Text, image | 256K | Apache-2.0 (HF card) | [2][6] |
| Qwen3.5 0.8B / 2B / 4B | `qwen3.5:0.8b`, `:2b`, `:4b` | 1.2–1.3 / 2.7–3.1 / 3.3–4.0 GB | Text, image | 256K | Assumed Apache-2.0 like the 9B; cards not checked | [2] |
| Gemma 4 12B | `gemma4:12b` | 7.7–8.0 GB | Text, image (audio on 12B per HF card) | 256K | HF sidebar: apache-2.0; card links a Gemma 4 licence page (confirm) | [3][7] |
| Qwen3-VL 8B | `qwen3-vl:8b` | 6.2 GB | Text, image | 256K | Apache-2.0 (HF card) | [4][8] |
| Gemma 3 12B | `gemma3:12b` | 8.2 GB | Text, image | 128K | Gemma Terms of Use | [5] |
| Too large for 16 GB fully on the GPU | `qwen3.5:27b` 17–20 GB; `qwen3.6:27b` 18–19 GB; `gemma4:26b` 16–19 GB; `qwen4:35b-a3b` 37 GB | | | | | [2][3][9][10] |

Notes:
- Qwen3.5, Gemma 4 and Qwen3-VL show "vision, tools, thinking" badges [2][3][4]. The Qwen3.5 9B card describes it as
  a "Causal Language Model with Vision Encoder" and reports document-understanding benchmarks (OmniDocBench1.5,
  CC-OCR, OCRBench) [6]. The Gemma 4 card lists "Document/PDF parsing" and "OCR" among its capabilities [7].
- **Proposal:** one multimodal model can run both extraction modes (text only, or text plus page image). That holds the
  model constant in an eval comparison. Prompt, image resolution and token counts still differ between the modes, so
  they are recorded per run.
- Qwen3-VL requires Ollama 0.12.7 or later [4]; Gemma 3 requires 0.6 or later [5]. The latest Ollama release seen
  was v0.40.25 (2026-12-19) [11].
- Qwen publishes official GGUF repos for Qwen3-VL (2B, 4B, 8B) and Qwen3 text models. No official Qwen3.5 GGUF repo was
  seen on the first results page [12]. The Qwen3-VL-8B GGUF repo ships Q4_K_M (5.03 GB), Q8_0 (8.71 GB) and F16
  files, plus a separate vision encoder (mmproj) file [8].

## 3. Structured output with Ollama
- A JSON Schema is passed in the `format` field. Ollama's docs advise also putting the schema in the prompt and setting
  the temperature to 0 [13].
- "Vision models accept the same `format` parameter" [13].
- Ollama's cloud does not support structured outputs [13]. Intake uses local Ollama only.

## 4. Pulling models from Hugging Face
- Command: `ollama run hf.co/{username}/{repository}:{quantization}`. Without a tag, Q4_K_M is used when the repo has
  it [14].
- Private repos work after adding Ollama's public key to the Hugging Face account [14]. Gated repos are not covered.
- The page does not say whether vision encoders (mmproj files) load through `hf.co` pulls [14]. For vision models the
  Ollama library is the documented path.
- No official Qwen3.5 GGUF repo was seen (§2), so pulling Qwen3.5 from Hugging Face means a third-party file.
  Google's Gemma repos on Hugging Face are commonly gated behind licence acceptance (not checked here), which [14]
  does not cover.
- A Hugging Face pull is a different artifact from the Ollama library tag. Record the `hf.co/…` path as the requested
  model ID, as a separate configuration in the results registry.
- Reproducibility: record the model digest from `ollama list` for every run (ADR 0004). Tags can move.

## 5. Candidate eval datasets

| Dataset | What it is | Size | Licence or terms | Fit | Src |
|---|---|---|---|---|---|
| **CORD v2** | Indonesian receipts; menu items, subtotal, tax, total. Store and payment info were removed before release | 1,000 (800 train / 100 dev / 100 test) | CC-BY-4.0: attribution required wherever samples or derived outputs are shown | Good: permissive, labelled, real scans | [15][16] |
| **invoices-donut-data-v1** (katanaml-org) | Invoices; invoice number, date, seller, client, tax IDs, IBAN, line items | 501 (425 / 50 / 26) | HF tag: MIT. Derived from a Mendeley dataset whose own licence is not checked yet | Possible: invoice fields; looks synthetic | [17] |
| FUNSD | Scanned forms; question/answer entities and links | 199 forms | "solely for non-commercial, research and educational purposes"; "may never be made generally available" | Poor: non-commercial, no redistribution. Recorded outputs contain verbatim form text, so publishing them would redistribute the data. Whether aggregate scores may be published is unchecked | [18] |
| SROIE (ICDAR 2019) | Receipts; company, date, address, total | not confirmed | Not found: the official site failed TLS, and the HF copies have no licence | Avoid until a licence is found | [19] |

## Confidence / what I could not verify
- **High:** tags, sizes and badges come from the Ollama library pages [2]–[5][9][10]. The Qwen3.5-9B and Qwen3-VL-8B
  licences come from their Hugging Face cards [6][8], and the CORD and FUNSD terms from their sites [15][18].
- **Medium:**
  - The Qwen3.5 page's licence and minimum Ollama version were not in the verbatim part of the fetch.
  - The Gemma 4 licence appears in two forms on one card [7].
  - The invoice dataset's MIT tag [17] is the uploader's label; its upstream source is unchecked.
  - The CORD repo's "11,000 receipts" headline conflicts with the 1,000 it released. We use the released 1,000.
- **Not verified:**
  - Actual VRAM use, speed and accuracy on the owner's GPU. These are measured in Eval 0.
  - Whether `hf.co` pulls load vision encoders.
  - The licence of the Mendeley source behind the invoice dataset.
  - SROIE's terms.

## Sources (all accessed 2026-12-21)
1. NVIDIA GeForce RTX 50 Series laptops, specs, https://www.nvidia.com/en-gb/geforce/laptops/50-series
2. https://ollama.com/library/qwen3.5
3. https://ollama.com/library/gemma4
4. https://ollama.com/library/qwen3-vl
5. https://ollama.com/library/gemma3
6. https://huggingface.co/Qwen/Qwen3.5-9B
7. https://huggingface.co/google/gemma-4-12b-it
8. https://huggingface.co/Qwen/Qwen3-VL-8B-Instruct-GGUF
9. https://ollama.com/library/qwen3.6
10. https://ollama.com/library/qwen4
11. https://github.com/ollama/ollama/releases
12. https://huggingface.co/models?author=Qwen&search=gguf
13. https://docs.ollama.com/capabilities/structured-outputs
14. https://huggingface.co/docs/hub/en/ollama
15. https://github.com/clovaai/cord
16. https://huggingface.co/datasets/naver-clova-ix/cord-v2
17. https://huggingface.co/datasets/katanaml-org/invoices-donut-data-v1
18. https://guillaumejaume.github.io/FUNSD/work
19. https://huggingface.co/datasets?search=sroie (the official https://rrc.cvc.uab.es/?ch=13 failed with a TLS error)
