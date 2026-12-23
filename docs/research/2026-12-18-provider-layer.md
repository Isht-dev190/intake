# Research: Provider layer (how the worker talks to model APIs)
Date: 2026-12-18 | Feeds: ADR (Provider layer) | Status: research note

## Question
Which layer should sit between our Python worker (Inspect AI eval core) and the model APIs, given these needs: at least two providers and a cheap plus a strong model, pinned model versions, accurate cost accounting (input, output, cache write, cache read), keys held only in the worker, per-run and per-day spend caps, and one maintainer?

## Bottom line (5-10 lines)
- Use **Inspect AI's built-in providers** and call each vendor's native API directly (`anthropic/`, `openai/`, `google/`). Inspect already supports 25+ providers, batch mode, prompt caching flags and per-sample cost limits [1][2][3]. A second abstraction layer adds risk and no capability.
- **Do not put LiteLLM in the trust path for v1.** Its PyPI package was compromised twice in 2026 (March: 1.82.7 and 1.82.8; October: 1.107.0). Both releases stole credentials, and the October payload ran at Python startup [7][8][9][10] (the startup-hook detail comes from Endor Labs' analysis, per the synthesis fact-check). By default, its proxy also fetches its cost map from GitHub at startup [14].
- **Do not use OpenRouter for recorded runs.** Default routing picks a provider per request by weighted random choice, and providers differ in quantization [15]. That breaks the "same model, same conditions" claim. It is acceptable for throwaway screening, with routing locked.
- **Bedrock is the best fit for least privilege on AWS** (IAM role scoped to model ARNs, no long-lived key) [21][23]. The costs: Bedrock sets its own lifecycle dates, regional endpoints carry a 10% premium, and the `bedrock-mantle` endpoint lacks Message Batches [19][21]. Treat it as an optional second route, not the default.
- **Own the price table.** Inspect does not ship prices. You supply `--model-cost-config`, and its cost limit is "not a hard cap" [3]. Spend caps must live in our own ledger, with provider console limits as a backstop.
- **"Pinning" is weaker than it sounds.** Google's auto-updated aliases (e.g. `gemini-flash-latest`) move to newer models, and this note originally claimed pinned `gemini-3.5-flash` requests are routed to `gemini-3.6-flash` [28]; an independent fact-check (2026-12-18) found the two documented as separate IDs with separate lifecycles and no evidence of pinned-ID rerouting, so treat that part as **disputed** (see synthesis section 9). Anthropic removed `temperature` entirely in API version `2026-10-21` [20]. Record the model ID the response reports, not only the one requested.

## Findings (cite as [n])

**Inspect AI built-in providers**
- Providers: OpenAI, Anthropic, Google, Grok, Mistral, DeepSeek, Moonshot, Meta, Perplexity; Bedrock, SageMaker, Azure AI; Groq, Together, Fireworks, Cloudflare, SambaNova, HF Inference; local vLLM, SGLang, Ollama, HF; plus generic `openai-api/`, `openrouter/` and `litellm-proxy/` [1].
- Bedrock is reachable as `bedrock/`, `openai/bedrock/` and `anthropic/bedrock/`, with bearer-token or AWS-credential auth [1].
- Batch mode works for OpenAI, Anthropic, Google, xAI and Together. Bedrock is not listed, and the `batch` option is silently ignored for unsupported providers. Batch typically costs about 50% of normal, usually finishes within 1 hour but can take up to 24 hours, and multi-turn agent samples wait on one batch per turn [2]. Agentic runs in batch mode can take "many hours or days" [2].
- Cost: Inspect computes cost from reported usage times a price table **you supply** (`set_model_cost()` or `--model-cost-config pricing.yaml`). The fields are `input`, `output`, `input_cache_write` and `input_cache_read` in $/MTok. Reasoning tokens are priced as output. A call that reports no usage fails the sample [3].
- `cost_limit` is per sample and checked at each `generate()` call. Inspect states: "A cost limit is not a hard cap, so spend can exceed it" [3]. Inspect also offers `token_limit`, `message_limit`, `time_limit` and `working_limit` [3].
- Retries: `max_retries` defaults to **unlimited** and the reference docs list no default for `timeout` [5] (the 2026-12-18 fact-check confirmed unlimited retries but could not confirm "no timeout"). Leaving both unset is a spend and hang risk. `max_connections` defaults to 10 [4].
- `seed` is supported for OpenAI, Google, Groq, Mistral, HF and vLLM only, so not Anthropic [5]. `cache_prompt` (prompt caching) is Anthropic-only and on by default [5]. The provider page also lists caching options for OpenAI (`prompt_cache_key`), Grok, Mistral, Fireworks and others [1].
- Inspect drops `temperature` and `top_p` with a warning for models that reject them [4]. The latest release is `inspect-ai` 0.3.298 (2026-12-16), MIT license [6]. Release cadence is high, so pin the version.

**LiteLLM**
- March 2026: versions 1.82.7 and 1.82.8 were published on 2026-03-24 by an attacker. LiteLLM traces the breach to the compromised Trivy dependency in its CI, and the TeamPCP campaign ran through it [7][10]. Version 1.82.8 added `litellm_init.pth`, which runs at interpreter startup, and both versions exfiltrated secrets [10]. LiteLLM says the packages were live from 10:39 UTC "for about 40 minutes", but the same page gives a 10:39 to 16:00 UTC window elsewhere, so the page contradicts itself [7]. The official Docker image was not affected [7].
- October 2026: version 1.107.0 was live on PyPI from 11:39 to 13:23 UTC on 2026-10-21. Docker tags (`latest`, `main-stable` and others) pointed to compromised images until 14:20 UTC. The attacker used developer credentials to override branch protection and pointed the release workflow at a lookalike repo `Berri-AI/litellm` [8]. The compromised images carried a **valid cosign signature** from the old key [8]. A press report says the attacker later validated stolen AWS credentials and checked Bedrock access [11]. OSV `MAL-2026-2144` lists 1.82.7, 1.82.8 and 1.107.0 [9].
- Cost map reliability: on 2026-01-27 a malformed JSON entry on `main` made remote cost-map fetches fail, and LiteLLM silently fell back to a stale local copy [12]. A bug where `cache_read_input_token_cost` was ignored in custom pricing (a 67% overcharge in the reporter's example) was open from May 2026 until its fix landed in November 2026 [13]. The proxy fetches the latest map from GitHub at startup [14].
- Verdict: the library is capable, but it is a high-value supply-chain target that holds every provider key. Its cost math has had real bugs.

**OpenRouter**
- Default routing chooses a provider per request, weighted by cost, throughput, latency and reliability, and keeps a small exploration share [15]. Controls exist: `order`, `only`, `allow_fallbacks: false`, `quantizations`, `data_collection: "deny"` and `zdr` [15]. Inspect passes these via `-M provider=...` [1].
- Responses include a `provider` field and `usage.cost` with `cached_tokens` and `cache_write_tokens`, and `GET /api/v1/generation?id=` returns native token counts [17].
- Fees: there is no inference markup. Card credit purchases carry a 5.5% fee ($0.80 minimum), crypto 5%. BYOK is free up to $25,000 per month, then 5% [16]. By default it logs request metadata but not prompts [16].
- Reproducibility risk: the same model slug can be served at different quantizations by different hosts [15]. Unless routing is pinned to one provider with fallbacks off, two repeats may not be the same model.

**AWS Bedrock**
- Claude on Bedrock comes in two endpoints: `bedrock-mantle` (Messages API shape) and `bedrock-runtime` (InvokeModel/Converse). Bedrock "set[s] their own retirement schedules" [20][21].
- Example: Claude Sonnet 4.5 was retired on Anthropic platforms on 2026-11-30 but remains on Bedrock `bedrock-runtime` [20]. Model IDs carry an `anthropic.` prefix, for example `anthropic.claude-opus-5-5` [21].
- Auth options are a service role, an IAM assumed role (permission `bedrock-mantle:CreateInference` on allowed model ARNs), or bearer "API keys". AWS calls bearer keys least preferred, and an SCP can block long-term keys [21]. IAM can scope `bedrock:InvokeModel` to specific model and inference-profile ARNs [23].
- Not on `bedrock-mantle`: Message Batches, the Usage and Cost API, server tools, Files and Agent Skills [21]. Bedrock does sell batch inference separately at 50% off for select models [22]. Default quota is 2M input TPM [21].
- Pricing: regional endpoints cost 10% more than global ones [19][21]. I could not extract Bedrock's Claude price table, so price parity with the direct API is unverified [22]. OpenAI open-weight `gpt-oss-20b` and `gpt-oss-120b` are on Bedrock, priced only for Sydney in the excerpt read [22].

**Other options (brief)**
- Mozilla `any-llm` (`any-llm-sdk`): wraps official SDKs, needs no proxy, and has an optional separate gateway for budgets. The version history is unverified [33].
- Portkey: the gateway was reportedly open-sourced in March 2026. Budget limits are documented as an Enterprise feature [34] (unverified whether they ship in the OSS build).
- Pydantic AI: multi-provider, with `UsageLimits` per run (requests, tokens, tool calls). A cost cap is in a separate harness package [35]. It overlaps with Inspect, so we would not need both.
- Vercel AI SDK: TypeScript only. It is relevant only if the Next.js app ever calls models directly, which it should not (keys stay in the worker). Not researched further.

**Deprecation schedules**
- **Anthropic:** at least 60 days' notice for public models [20]. Since the 4.6 generation, dateless IDs such as `claude-sonnet-5-5` are "pinned snapshot[s]" [18].
- Recent Anthropic cadence: Opus 4.5 (`claude-opus-4-5-20251101`) was deprecated 2026-11-23 and retires 2027-01-22. Haiku 4.5 shows "not sooner than 2026-10-15" [20]. Current models show retirement "not sooner than" Sep to Nov 2027 [18][20].
- **OpenAI:** at least 6 months' notice for GA models, 3 months for specialized variants, and as little as 2 weeks for `preview` models [24]. `gpt-4o`, `gpt-4.1` and their mini variants shut down 2027-01-14 [24].
- **Google:** dates are "earliest possible" [28]. `latest` aliases are hot-swapped with 2 weeks' notice, and stable models "usually don't change" [27]. `gemini-2.5-pro` and `gemini-2.5-flash` show shutdown 2026-12-01, and requests to `gemini-3.5-flash` are automatically routed to `gemini-3.6-flash` [28] (**disputed** by the 2026-12-18 fact-check, which found separate IDs and lifecycles; possibly confused with the `gemini-flash-latest` alias, which a forum report says moved to 3.6 around 2026-07-21: https://discuss.ai.google.dev/t/prepaid-credits-depleted-10x-faster-than-expected-gemini-flash-latest-silently-repointed-to-3-6-flash-with-thinking-on-default-requesting-goodwill-adjustment-govde-koseli-parantezi-doldurun/176472, accessed 2026-12-18).
- **Implication:** a published result for a given model has a shelf life of months, not years. Re-scoring recorded traces offline stays possible. Re-running does not.

**Determinism**
- Temperature 0 is not deterministic on serving endpoints. Batch size varies with server load, and the kernels are not batch-invariant [31]. OpenAI's `seed` plus `system_fingerprint` gives "mostly" identical outputs [26].
- Anthropic has removed `temperature`, `top_p` and `top_k`: API `2026-10-21` returns HTTP 400 if they are sent [20]. Anthropic models always reject them in Inspect [4]. Variance is therefore measured, not controlled, which is exactly why we run 3 or more repeats.

**Prompt caching**
- Anthropic: 5-minute cache write costs 1.25x input, 1-hour write 2x, and a read 0.1x on most models. Reads cost 0.05x on Opus 5.5 and Sonnet 5.5, and 0.025x on Fable 5.1 and 5.2. These multipliers stack with the 50% batch discount [19].
- Claude Haiku 5.5 has **two price tiers by prompt length**: $0.10/$0.50 per MTok up to 100k tokens, $0.50/$2.50 above [19]. Inspect's four-field `ModelCost` [3] may not express this (unverified).
- Claude 4.7 and later use a tokenizer that produces about 30% more tokens for the same text [19]. Token counts are therefore not comparable across model generations. Compare dollars, not tokens.
- Gemini implicit caching is on by default with "no cost saving guarantee" [29]. A community report says cached tokens were reported but billed at full rate on `gemini-3.1-flash-lite` (unverified) [30].

**Spend limits at the provider**
- OpenAI: org and project hard limits return HTTP 429 when reached. "Enforcement is not instantaneous, so recorded spend can slightly exceed the configured amount" [25].
- Anthropic: Console org and workspace limits are **monthly only**. Setting them via the API is in early-access preview [32].
- Neither offers a per-day or per-run cap. Those must be ours.

## Options compared

| Option | Providers covered | Pinning / reproducibility | Cost accounting | Security / key handling | Lock-in | Effort (team of one) |
|---|---|---|---|---|---|---|
| 1. Inspect built-in, direct vendor APIs | 25+ incl. Anthropic, OpenAI, Google, Bedrock, open-weight hosts [1] | Exact vendor IDs, no extra routing hop | Usage per call in logs, but **we supply prices** [3]. Soft per-sample cap | One key per vendor in worker. No extra third-party code | Low (Inspect is MIT, logs are open) | Lowest: already the eval core |
| 2. LiteLLM SDK or proxy | 100+ (unverified count) | Same IDs, plus an alias layer in the proxy | Built-in map, remote-fetched, with past bugs [12][13][14] | Holds all keys. Compromised twice in 2026 [7][8] | Medium | Low to start, high to secure |
| 3. OpenRouter | Many, via one key | Weak by default (per-request routing, mixed quantization) [15] | Good: `usage.cost` plus generation API [17] | One key, but a third party sees all traffic [16] | Medium | Low |
| 4. AWS Bedrock | Claude, gpt-oss, some OpenAI frontier models, others [21][22] | Bedrock IDs and **Bedrock lifecycle dates** differ from the vendor's [20] | AWS bill. No Usage/Cost API on mantle [21] | **Best: IAM role, no long-lived secret** [21][23] | High (AWS-specific IDs and quotas) | Medium (IAM, quotas, model access) |
| 5. any-llm / Portkey / Pydantic AI | Multi-provider | Similar to direct | Varies. Budgets often paid-tier [34][35] | Another dependency holding keys | Medium | Medium, duplicates Inspect |
| 6. Hand-written adapters behind own interface | Whatever we write | Full control | Full control | Smallest dependency surface | None | High: reimplements Inspect providers. Only worth it for a thin wrapper |

## Tentative recommendation (owner decides via ADR) + what would change it

**Recommendation.**
1. Use Option 1 as the only path for recorded runs: Inspect built-in `anthropic/`, `openai/` and `google/` providers with pinned Inspect and SDK versions.
2. Wrap it in a **thin internal interface** (Option 6 in miniature): a `ModelRoute` record (route, requested ID, price-table version, caps) and a cost ledger. Do not write provider clients.
3. Add Bedrock (Option 4) as a second route only if IAM-scoped access without a long-lived key is wanted for the worker, or to reach an open-weight model (`gpt-oss`). Label results by route, because Bedrock and direct are not the same deployment.
4. Use OpenRouter only for unrecorded cheap screening, with `order=[x]`, `allow_fallbacks=false` and `data_collection=deny`.
5. No LiteLLM.

**What would change it:**
- A required model is reachable only via a gateway.
- Inspect drops or breaks a provider we depend on.
- We need cross-provider failover for a live demo (then reconsider a gateway, pinned by hash).
- LiteLLM ships signed, reproducible releases with a clean record over 12 months.
- Bedrock gains Claude batch on mantle plus proven price parity (then make Bedrock the default for IAM benefits).

## Pinning, cost and spend-cap rules we should adopt
1. **Request only exact IDs:** dated or "pinned snapshot" IDs, never `-latest`, aliases or `preview` for published results [18][24][27]. Record both the **requested** ID and the **response-reported** model ID. Fail the run if they differ: aliases get repointed (e.g. `gemini-flash-latest`), and a served-model mismatch must never pass silently.
2. **Per run, record:** route (direct/bedrock/openrouter), provider endpoint and region, API version header (e.g. Anthropic `2026-10-21`), Inspect version, SDK versions, service tier (standard/batch/priority), caching setting, seed if supported, and the date.
3. **Version the price table:** keep `pricing/<YYYY-MM-DD>.yaml` in git, with values copied from vendor pages plus source URL and access date. Store `price_table_version` per run. Compute cost ourselves from raw per-call usage (input, output, cache write by TTL, cache read, reasoning) so that tiered prices (Haiku 5.5 >100k) and batch discounts are explicit. Do not rely on Inspect's 4-field cost alone [3][19].
4. **When prices change:** never rewrite old costs. Report "cost at time of run" from the stored table version. Optionally add "re-priced at current table" as a separate, labelled column.
5. **Report caching honestly:** report cost as billed, the cache-hit share, and a no-cache equivalent. The skill arm sends a large, stable prefix (SKILL.md) that caches well, so caching can make the skill arm look cheaper per pass for reasons unrelated to skill quality. Either disable caching for both arms in headline numbers or show both views. Monthly, reconcile computed cost with the provider invoice; report [30] shows they can diverge.
6. **Determinism:** do not claim temperature 0. Report the sampling settings actually sent (many are rejected or dropped [4][20]). Rely on N≥3 repeats and report spread [31].
7. **Use a three-layer spend cap:**
   - (a) Pre-flight: estimate a run's maximum cost (tasks × repeats × max tokens × price) and refuse to queue it if the estimate exceeds the per-run cap.
   - (b) In-flight: our own Postgres ledger, checked before every dispatch against the per-run and per-day caps, plus Inspect `cost_limit`, `token_limit` and `time_limit` per sample (soft) [3]. Set `max_retries` and `timeout` explicitly; retries default to unlimited and no timeout default is documented [5].
   - (c) Backstop: OpenAI project hard limit [25] and Anthropic workspace monthly limit [32], set just above the monthly cap, plus AWS Budgets alerts if Bedrock is used. Provider limits overshoot and are monthly, so they are never the primary control.
8. **Keys:** one restricted project or workspace key per provider per environment, read from Secrets Manager by the worker only. On Bedrock, use the worker host's instance-profile role scoped to explicit model ARNs and deny long-term bearer tokens via SCP or policy [21][23].
9. **Track deprecations:** a scheduled check of the three deprecation pages. Any model used in published results gets a "retires on" date in the results registry [20][24][28].

## Pitfalls
- **The October LiteLLM attack ran at Python startup.** It hits any environment with the bad package installed, even if LiteLLM is never imported [8][11] (detail from Endor Labs' analysis, per the synthesis fact-check). Keep the worker's dependency set minimal and hash-pinned (`uv lock` / `pip --require-hashes`).
- **Signatures were not enough.** The bad LiteLLM images were validly signed [8], so pin by digest, not tag.
- **Unlimited retries** in Inspect's defaults [5] can turn an outage into a long, expensive run.
- **Batch mode can take hours or days** for multi-turn agent tasks [2]. It also changes which tier you were billed at, so record the tier.
- **Bedrock and direct-API results are separate datasets.** Lifecycle and endpoints differ, and regional endpoints add 10% [19][20][21].
- **Token counts are not comparable** across Claude tokenizer generations (about 30% difference) [19].
- **OpenRouter defaults allow data collection** (`data_collection: "allow"`) [15].
- **Spend reading lag:** Anthropic's spend endpoint can read `"0"` while temporarily unavailable [32]. Never treat a missing reading as zero spend.

## Glossary
- **Provider layer:** code that turns "call model X" into a vendor-specific HTTP request and normalises the response.
- **Gateway / proxy:** a separate service that all model calls pass through (LiteLLM proxy, Portkey, OpenRouter).
- **Snapshot / pinned ID:** a model identifier whose weights and behaviour are not supposed to change. Alias: an ID that can be repointed.
- **Prompt caching:** the provider reuses a processed prompt prefix and bills it at a discount. A cache write is the first, surcharged store.
- **Batch API:** asynchronous bulk requests at about 50% off, with completion within hours.
- **BYOK:** bring your own key. The gateway uses your vendor key, not its own.
- **Quantization:** serving a model at lower numeric precision (e.g. int8, fp8). It is cheaper and faster, but outputs can differ.
- **Batch invariance:** a kernel gives the same result whatever batch it runs in. Its absence is the main cause of temperature-0 nondeterminism [31].
- **SCP:** AWS Organizations service control policy, an account-wide permission guardrail.
- **Supply-chain attack:** malicious code shipped through a trusted package or build pipeline.

## Confidence / what I could not verify
- **High confidence:**
  - Inspect features (provider list, batch, cost-limit semantics, retry defaults) [1]-[5].
  - The LiteLLM incident facts, taken from LiteLLM's own posts plus OSV [7][8][9].
  - Anthropic pricing, deprecations and pinning wording [18]-[20].
  - OpenAI and Google deprecation pages [24][27]. [28] is downgraded to medium: the fact-check disputed the pinned-ID rerouting claim.
- **Not verified:**
  - Bedrock's Claude per-token prices: price parity with the direct API is unknown, because the AWS page's Claude table did not render [22].
  - OpenAI and Google per-token prices: not fetched.
  - Whether Inspect ships any default prices, and whether its `ModelCost` handles tiered pricing.
  - Whether Inspect's Bedrock provider supports Bedrock batch.
  - The exact response field that carries the served model on Gemini (verify in SDK before relying on rule 1).
  - Whether Google offers a hard project spend cap.
  - Whether Portkey's OSS build includes budgets.
  - The current any-llm version.
  - LiteLLM's provider count.
- **Partly verified:** the AWS IAM scoping detail and the Portkey, Pydantic AI and OpenAI cookbook statements come from search-result excerpts, not full page reads [23][26][34][35]. The Gemini cache-billing discrepancy is a single forum report [30].
- **Currency:** prices, model lists and deprecation dates were read 2026-12-18 and change monthly. Re-check before any ADR is accepted.

## Sources (numbered: title, URL, accessed 2026-12-18)
1. Inspect AI, Model Providers. https://inspect.aisi.org.uk/providers.html
2. Inspect AI, Batch Mode. https://inspect.aisi.org.uk/models-batch.html
3. Inspect AI, Setting Limits. https://inspect.aisi.org.uk/setting-limits.html
4. Inspect AI, Using Models. https://inspect.aisi.org.uk/models.html
5. Inspect AI, Options. https://inspect.aisi.org.uk/options.html
6. PyPI, inspect-ai. https://pypi.org/project/inspect-ai/
7. LiteLLM, Security Update: Suspected Supply Chain Incident (March 2026). https://docs.litellm.ai/blog/security-update-march-2026
8. LiteLLM, Security incident Oct 21 2026. https://docs.litellm.ai/blog/security-incident-oct-21-2026
9. OSV, MAL-2026-2144 (litellm). https://osv.dev/vulnerability/MAL-2026-2144
10. Datadog Security Labs, LiteLLM and Telnyx compromised on PyPI: TeamPCP campaign. https://securitylabs.datadoghq.com/articles/litellm-compromised-pypi-teampcp-supply-chain-campaign/
11. Help Net Security, LiteLLM hit by second supply chain attack this year (2026-10-22). https://www.helpnetsecurity.com/2026/10/22/litellm-compromised-supply-chain-attack-pypi-docker/
12. LiteLLM, Incident Report: Invalid model cost map on main. https://docs.litellm.ai/blog/model-cost-map-incident
13. GitHub BerriAI/litellm issue #27191, Cache Token Cost & Tracking for Custom Pricing. https://github.com/BerriAI/litellm/issues/27191
14. LiteLLM docs, Model cost map. https://docs.litellm.ai/docs/proxy/model_cost_map
15. OpenRouter docs, Provider selection. https://openrouter.ai/docs/guides/routing/provider-selection
16. OpenRouter docs, FAQ. https://openrouter.ai/docs/faq
17. OpenRouter docs, API reference overview. https://openrouter.ai/docs/api-reference/overview
18. Anthropic, Models overview. https://platform.claude.com/docs/en/about-claude/models/overview
19. Anthropic, Pricing. https://platform.claude.com/docs/en/about-claude/pricing
20. Anthropic, Model deprecations. https://platform.claude.com/docs/en/about-claude/model-deprecations
21. Anthropic, Claude in Amazon Bedrock (bedrock-mantle). https://platform.claude.com/docs/en/build-with-claude/claude-in-amazon-bedrock
22. AWS, Amazon Bedrock pricing. https://aws.amazon.com/bedrock/pricing/
23. AWS, Identity-based policy examples for Amazon Bedrock (search excerpt). https://docs.aws.amazon.com/bedrock/latest/userguide/security_iam_id-based-policy-examples.html
24. OpenAI, Deprecations. https://developers.openai.com/api/docs/deprecations
25. OpenAI, Spend limits. https://developers.openai.com/api/docs/guides/spend-limits
26. OpenAI Cookbook, Reproducible outputs with the seed parameter (search excerpt). https://developers.openai.com/cookbook/examples/reproducible_outputs_with_the_seed_parameter
27. Google, Gemini models. https://aistudio.google.com/docs/models
28. Google, Gemini API deprecations. https://aistudio.google.com/docs/deprecations
29. Google, Gemini API context caching (search excerpt). https://ai.google.dev/gemini-api/docs/caching
30. Google AI Developers Forum, gemini-3.1-flash-lite implicit cache stopped applying cost savings (community report). https://discuss.ai.google.dev/t/gemini-3-1-flash-lite-implicit-cache-stopped-applying-cost-savings-june-30-2026/173779
31. Thinking Machines Lab (H. He et al., 2025-09-10), Defeating Nondeterminism in LLM Inference. https://thinkingmachines.ai/blog/defeating-nondeterminism-in-llm-inference/
32. Anthropic API, Spend limits (beta). https://platform.claude.com/docs/en/api/http/beta/organization/spend_limits.md
33. Mozilla.ai, Introducing any-llm. https://blog.mozilla.ai/introducing-any-llm-a-unified-api-to-access-any-llm-provider/
34. Portkey docs, Budget limits (search excerpt). https://portkey.ai/docs/product/ai-gateway-streamline-llm-integrations/virtual-keys/budget-limits
35. Pydantic AI docs, usage / UsageLimits (search excerpt). https://pydantic.dev/docs/ai/api/pydantic-ai/usage/
