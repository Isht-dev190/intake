# Research: Running the project at $0
Date: 2026-12-18 | Feeds: budget, provider ADR, hosting ADR | Status: research note

## Question
Which free options exist today for model calls, hosting, CI and observability, and what are their catches?
Budget constraint: $0 spend until further notice.

## Bottom line
- Model calls are the only part of this project that cannot be free by default. Two $0 routes remain: local open-weight
  models through Ollama (Inspect supports `ollama/<model>` [3]), and the Gemini API free tier [1]. GitHub Models is
  retired and no longer an option [2].
- Gemini free-tier prompts may be "used to improve our products" [1]. Acceptable for public datasets such as CASTLE;
  never send private code through it.
- Hosting the read-only demo: a private repo cannot use free GitHub Pages [5]; Cloudflare Pages or Workers static assets
  are free [6][7]. GitHub Pages becomes an option once the repo is public.
- AWS Free plan promises no charges, gives $100 + up to $100 credits for six months, then closes the account (90-day
  grace) [4]. Save it for a planned demo window rather than starting the six-month clock now.
- Errors and dashboards: Sentry Developer plan and Grafana Cloud Free are $0 [9][10].

## Findings
| Item | Status on 2026-12-18 | Catch |
|---|---|---|
| Gemini API free tier | Exists; free models include several Flash and Flash-Lite versions; Pro-class models not free [1] | Flash RPM/RPD not published on the rate-limits page ("aren't guaranteed") [1]; free-tier data used to improve products [1] |
| GitHub Models | "Fully retired" on July 30, 2026 [2] | Not available |
| Ollama with Intel Arc iGPU (Windows) | Intel GPUs only through Vulkan, "enabled by default"; Intel Arc iGPUs not named in support tables; docs warn some Vulkan iGPUs are unstable [3a] | Speed on this hardware unmeasured: spike needed |
| Inspect + Ollama | Supported, `ollama/<model>`, default base URL `http://localhost:11434/v1` [3] | none found |
| AWS Free plan | "ensures you won't incur any charges"; $100 + up to $100 credits; ends after six months or when credits run out; account then closes with 90-day data retention [4] | Joining AWS Organizations/Control Tower forces the paid plan [4]; some services excluded [4] |
| GitHub Pages | Free plan: public repositories only [5]; 1 GB site, 100 GB/month soft bandwidth [5b] | Blocked while the repo is private |
| Cloudflare Pages Free | 500 builds/month, 20,000 files, 25 MiB per file [6] | Outside AWS (record in hosting ADR) |
| Cloudflare Workers static assets | "Requests to static assets are free and unlimited"; 100,000 Worker requests/day on Free [7] | as above |
| GitHub Actions, private repo, Free plan | "$12 USD of compute per month" [8]; about 2,000 Linux minutes at $0.006/min (arithmetic, not a quoted figure); 500 MB artifacts [8] | Public repos are free [8]; keep CI lean while private |
| LocalStack Hobby | $0, non-commercial, includes S3, IAM, Lambda; auth token mandatory [11][12] | Requires an account |
| Sentry Developer | Free; 5,000 errors, 5M spans, 50 replays, 1 user, 30-day lookback [9] | Payment-method requirement unverified |
| Grafana Cloud Free | "No credit card required"; 10k active series, 50 GB logs, 50 GB traces, 14-day retention [10] | none found |

## Glossary
- **Open-weight model**: a model whose weights can be downloaded and run locally (e.g. through Ollama).
- **RPM / RPD**: requests per minute / per day, the usual free-tier rate limits.
- **LocalStack**: an emulator that imitates AWS services on your own machine, so IaC can be practised without an AWS bill.

## Confidence / what I could not verify
- Gemini Flash free-tier rate limits: unverified (not published on the page read).
- Whether Ollama's Vulkan backend works on an Intel Arc 140T: unverified; must be measured locally.
- Whether Sentry's free plan asks for a payment method: unverified.
- Checked by a research agent in one pass on official pages only; prices and free tiers change often, so re-check before
  each decision that depends on them.

## Sources (all accessed 2026-12-18)
1. Gemini API pricing and rate limits, https://aistudio.google.com/docs/pricing ; https://aistudio.google.com/docs/rate-limits
2. GitHub Models docs and retirement notice, https://docs.github.com/en/github-models ; https://github.blog/changelog/2026-07-01-github-models-is-being-fully-retired-on-july-30-2026/
3. Inspect AI model providers, https://inspect.aisi.org.uk/providers.html
3a. Ollama GPU support, https://docs.ollama.com/gpu
4. AWS Free plan, https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html
5. GitHub plans, https://docs.github.com/en/get-started/learning-about-github/githubs-plans
5b. GitHub Pages limits, https://docs.github.com/en/pages/getting-started-with-github-pages/github-pages-limits
6. Cloudflare Pages limits, https://developers.cloudflare.com/pages/platform/limits/
7. Cloudflare Workers static assets billing, https://developers.cloudflare.com/workers/static-assets/billing-and-limitations/
8. GitHub Actions billing, https://docs.github.com/en/billing/concepts/product-billing/github-actions
9. Sentry pricing, https://sentry.io/pricing/
10. Grafana Cloud pricing, https://grafana.com/pricing/
11. LocalStack pricing, https://www.localstack.cloud/pricing
12. LocalStack auth token, https://docs.localstack.cloud/aws/getting-started/auth-token/
