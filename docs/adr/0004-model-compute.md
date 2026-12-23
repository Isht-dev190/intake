# 0004 Where models run: Gemini free tier day to day, remote Ollama for eval batches

Status: accepted (2026-12-20). Amended 2026-12-20 after review: code-enforced data guard, Ollama hardening. Amended
2026-12-21 by ADR 0017: `is_public_sample` is a generated column, and only the `importer` role can create documents
in `public-samples`.

## Context
- **One call site.** The model is called only in the extract stage of the worker.
- **Most development needs no live model.** Tests use recorded model responses, replayed offline. A live model is needed to tune extraction and to run eval batches.
- **Hardware.** The development machine has an integrated GPU, and local model speed on it is unmeasured. A separate machine with a discrete NVIDIA GPU is available, but not always on, and it moves between networks.
- **Gemini API free tier** (verified 2026-12-19):
  - Flash and Flash-Lite models only;
  - rate limits are not published;
  - free-tier content may be reviewed by humans and used to improve Google's products;
  - only paid services may be offered to users in the EEA, Switzerland or UK. This project offers no Gemini-backed processing to anyone; the showcase replays recorded runs.
- **Tailscale Personal** (verified 2026-12-20): "only suitable for non-commercial use"; up to 6 users; unlimited user devices; 3 ACL groups. It connects machines across networks. Its relay fallback when a direct connection fails was not re-verified.
- **Ollama has no authentication on its local server** (its local FAQ documents none). It binds 127.0.0.1:11434 by default, and `OLLAMA_HOST` changes that. Anyone who can reach the port can use its whole API, which includes model management as well as prompts (API reference not re-read). A search result reports large numbers of exposed servers.
- Sources: `docs/research/2026-12-19-free-tier-limits-and-ci.md` (rows and sources 14–16, 45–48).

## Options
1. **Do nothing / simplest:** Gemini only.
2. Move all development to the GPU machine.
3. Ollama on the GPU machine as the only provider, always on.
4. Small models on the development machine's CPU or integrated GPU. Quality would suffer.
5. **Gemini free tier day to day; Ollama on the GPU machine over Tailscale for eval batches; provider chosen by configuration.**

## Decision
Option 5.
- **Data guard in code, not policy.**
  - Each provider configuration carries a static flag, `allows_human_review`. It is true for the Gemini free tier.
  - The router refuses a flagged provider for any document unless `document.is_public_sample` is true.
  - `is_public_sample` is a generated column (ADR 0017): true exactly when the document belongs to the `public-samples` tenant. Only the `importer` role can create documents in that tenant, which a restrictive row-level policy enforces (ADR 0017). Nobody sets the column itself, and the public API never accepts it.
  - Negative tests: a non-public document is refused by a flagged provider, an upload request that sets `is_public_sample` is ignored, a database insert that sets the column directly fails, and a document insert into `public-samples` by any role other than `importer` fails.
  - "Public datasets only" is the policy; these checks are the control.
- **Ollama reachable only by the development machine:**
  - `OLLAMA_HOST` is bound to the GPU machine's Tailscale IP, never `0.0.0.0`, never port-forwarded or exposed publicly;
  - a Tailscale ACL lets only the development machine reach port 11434. The policy committed to the repo uses tags only (`tag:dev`, `tag:gpu`), with no login emails or tailnet IPs;
  - a host firewall rule limits the port to the Tailscale interface, as a second layer;
  - Ollama is updated as part of the monthly tripwire check (PROJECT.md §7).
- Every run records the provider, the requested model ID, the served model ID and, for Ollama, the model digest (tags can change on re-pull).
- If a provider is unreachable, the extract stage pauses that provider and jobs wait in the durable queue. The UI keeps working because it reads only the database.
- These free plans are used only for this project's own development on public data. Any other use needs a new ADR.
- That this use is "non-commercial" under Tailscale Personal is our reading: Tailscale's pricing pages do not define the term, and its Terms of Service are read before the tailnet is first used (S1.5). If the reading is wrong, the $0 fallback is to run eval batches only when both machines are on the same LAN.

## Consequences
- Easier: the development workflow stays on one machine. Comparing a hosted model with a local model on the same eval is a publishable result. Local models pinned by digest help reproducibility.
- Harder: two providers to keep behind one interface. Gemini models are retired over time, so old runs may not be repeatable on Gemini. The GPU machine must be awake for batches, so its sleep settings must allow that.
- Regret risk: Gemini free-tier limits turn out too low or change. Mitigation: measure early (S1.5), and Ollama is the batch path.
- Security: an exposed Ollama port would give anyone use of the GPU and control of its models. Controls: the Tailscale-IP bind, the ACL and the firewall rule. In S1.5, verify from a device outside the tailnet and from a tailnet device the ACL does not allow.

## Cost
$0 at 1x, 10x and 100x for development and evals, apart from electricity. Commercial use over Tailscale would need a paid plan; none is planned.

## Revisit when
Gemini free-tier terms change, measured limits block an eval batch, Tailscale's terms define non-commercial use differently from our reading, or real (non-public) documents need processing.
