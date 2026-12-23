# 0001 Pivot from a skill-testing tool to a document-to-data platform (Intake)

Status: accepted (2026-12-19)

## Context
The first concept was a tool that tests whether agent skills (SKILL.md packages) improve results against a no-skill baseline. Research notes from 2026-12-18 cover it. Forces:
- **Budget is $0.** Credible skill-testing results need a high volume of repeated runs on strong models, which free tiers do not cover. In Intake the model is one stage and can run on free or local models (ADR 0004).
- **Team of one.** Most of the skill tester's hard parts (sandboxed eval execution, scoring, logs) would be delegated to Inspect AI, leaving little system of our own to build and operate.
- **Audience.** The skill tester serves a small, specialised audience. Turning documents into validated data is an established product category with commercial and open-source tools (PROJECT.md §3), which suggests broader need. This project has not measured demand itself.
- **Ground truth.** Both concepts have public datasets with labels. For documents these include receipts and forms datasets such as CORD, SROIE and FUNSD; licences are checked in D14.

## Options
1. **Do nothing:** continue the skill tester. Its research is done, but the problems above remain.
2. **Document-to-data platform (Intake).** Covers ingest, parsing, LLM extraction, deterministic validation, human review, and delivery through signed webhooks. Includes an eval harness.
3. **Durable workflow engine** (a small Temporal-like system on Postgres). Deep backend work, but no natural UI or end users.
4. **Real-time collaborative editor with CRDTs and AI.** Strong frontend depth, but very hard to finish solo, with a narrow user story.

## Decision
Option 2, for three reasons.
1. **It has the most system of its own to build and operate:** a queue, a state machine, idempotency, an outbox, multi-tenancy, OAuth and a review UI.
2. **The model is one replaceable stage, not the whole product,** so the $0 budget is workable.
3. **The skill tester's best ideas carry over:** measured accuracy with run IDs, honest negative results, and treating inputs as untrusted.

## Consequences
- Easier: a clear user story, public ground-truth data, and reuse of the CI, provider and incident-automation research.
- Harder: a crowded product category, so we claim rigor rather than novelty. More moving parts: OAuth, webhooks, tenancy.
- Regret risk in 12 months: building too many integrations before the core pipeline is reliable. Mitigation: the roadmap puts reliability (S2) and evals (S3) before integrations (S6).

## Cost
$0 per month at 1x, 10x and 100x for development and the static showcase. A live hosted backend would need a new ADR and a budget.

## Revisit when
The core pipeline (S1–S3) is done and the eval results show where the product is weakest.
