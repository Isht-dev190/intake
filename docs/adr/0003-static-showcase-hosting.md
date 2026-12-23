# 0003 Static showcase on Vercel Hobby, with Cloudflare as the fallback

Status: accepted (2026-12-19). Amended 2026-12-20: commercial-use trigger defined.

## Context
The public showcase is a read-only static site built from real recorded runs. There is no live backend and no processing of strangers' documents. Facts verified 2026-12-19 (sources: `docs/research/2026-12-19-free-tier-limits-and-ci.md`):
- **Vercel Hobby:**
  - limits: 100 GB transfer a month, 100 deployments a day, 1 concurrent build;
  - terms: personal or non-commercial use only;
  - going over a limit pauses the account, usually for 30 days, and it does not resume on its own.
  - Whether a showcase used to sell services counts as "commercial" is not settled, so this ADR defines its own trigger (below).
- **Cloudflare:** static assets are free and unlimited; Pages allows 500 builds a month. No non-commercial clause was found for static hosting.
- **GitHub Pages:** its terms forbid running an online business on it.
- **Netlify Free:** 300 credits a month at 15 credits per production deploy, so about 20 production deploys.

## Options
1. **Do nothing / simplest:** no hosted showcase, only screenshots and a video in the README.
2. Vercel Hobby only.
3. Cloudflare only.
4. GitHub Pages or Netlify.
5. **Vercel Hobby now, with the build kept host-agnostic and Cloudflare as a ready fallback.**

## Decision
Option 5.
- Build with Next.js `output: 'export'` and use no Vercel-only features. The result is a plain `out/` folder that any static host can serve.
- Use Vercel for previews on every PR and for production while the site is personal and non-commercial.
- **Commercial-use trigger.** The site counts as used commercially from the first time its URL is used to seek paid work of any kind, sell a service or advertise a product. This is the broad reading of "financial gain of anyone involved" (the definition as quoted in a Vercel community answer), chosen because moving hosts is cheap. On that day all deployments (production and previews) move to Cloudflare.
- **Only the host changes.** Same static export, same build, same CI pipeline, same product architecture. The other free plans in the stack (Tailscale Personal, Gemini free tier) are used only for this project's own development on public data, which in our reading the trigger does not change (ADR 0004). n8n is a client of Intake's API, not part of it (D23).
- Also move to Cloudflare when usage passes 50% of any Vercel Hobby limit.
- A Cloudflare dry run is part of subsection 0.7, so the fallback is proven, not assumed.

## Consequences
- Easier: $0, no server to patch or attack, no downtime from backend failures. Every number on the site traces to a run ID. Moving hosts is a configuration change, not a rewrite.
- Harder: the showcase cannot process new documents live. Interactive moments must replay recorded runs (D25). Static export has no server features (rewrites, headers config, Server Actions, image optimisation).
- Regret risk: depending on Vercel's preview workflow and then needing to move. Mitigation: the dry run in 0.7.

## Cost
$0 at 1x and 10x. At 100x traffic, Vercel's 100 GB a month may be exceeded (not measured). The trigger is to move to Cloudflare static assets, which are unlimited and free.

## Revisit when
The commercial-use trigger fires, usage passes 50% of any Vercel Hobby limit, or a live backend is approved.
