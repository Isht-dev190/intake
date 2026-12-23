# 0007 Repo layout: plain monorepo

Status: accepted (2026-12-21). Revised the same day after review: the Compose file moves to the root, and the schema
direction and CI details are marked as proposals. Amended 2026-12-21: Pydantic is the schema source (ADR 0014), the
object store joins Compose (ADR 0013), and API client types come from OpenAPI (D31).

## Context
- **What has to live together:**
  - one JavaScript app (Next.js, used live locally and as a static export for the showcase);
  - one Python modular monolith (the FastAPI API, plus worker entrypoints per stage);
  - the shared field schemas (invoice, receipt);
  - the eval harness and its recorded outputs;
  - the infrastructure files.
- **Shared schemas:** one schema has four consumers: the model's structured-output format, Pydantic validation, the
  review-screen form and eval scoring. If they drift apart, accuracy numbers stop meaning anything.
- **Prior art** (`docs/research/2026-12-19-intake-architecture-options.md` section 8):
  - Langfuse uses pnpm and Turborepo with `web/`, `worker/` and `packages/`. Documenso uses Turborepo with `apps/` and
    `packages/`. Both are TypeScript-heavy, with many JS packages.
  - The FastAPI full-stack template uses `backend/` and `frontend/`.
  - uv workspaces share one lockfile, which suits members with conflicting requirements poorly.
- **uv dependency groups** (PEP 735) let an install include or leave out named groups (`--group`, `--only-group`,
  `--no-group`). Source: `docs/research/2026-12-21-local-dev-environment.md` [4].
- Docker images, and CI path filters if D8 adopts them, key off folders.

## Options
1. **Do nothing / simplest:** a flat layout at the root. Fastest for the first hour, messy by S1, and CI cannot filter
   by path.
2. **Plain monorepo:** `apps/`, `packages/`, `evals/`, `infra/` and a root `compose.yaml`; one uv project and one pnpm
   app; no build orchestrator.
3. Monorepo with Turborepo and a uv workspace (a package per worker). It brings caching and strict boundaries, but
   Turborepo has nothing to cache with one JS app. A uv workspace still resolves one shared lockfile, as a single
   project does, so it adds per-package boilerplate without solving conflicting parser dependencies. In either
   layout, the fix for those is a separate uv project.
4. Two folders, `backend/` and `frontend/`. Familiar, but evals and shared schemas have no natural home, and the
   layout is outgrown by S3.
5. Polyrepo: separate repos for web, API and evals. Clean boundaries, but cross-repo changes, three CI setups, and a
   reviewer cannot see the whole system.

## Decision
Option 2:
```
apps/web/            Next.js (pnpm): live local mode and static export for the showcase
apps/api/            one uv project: FastAPI app, worker entrypoints (parse, extract, validate, deliver,
                     maintenance) and the dataset-importer CLI
packages/schemas/    the field schemas: Pydantic models (a small Python package that apps/api depends on by path)
                     and the JSON Schema emitted from them, for the model format, UI forms and eval scoring
                     (ADR 0014)
evals/               dataset manifests (no redistributed data unless its licence allows), harness, recorded outputs;
                     runs in the apps/api environment, so there is one lockfile and one Pydantic version
compose.yaml         at the root, `name: intake`: Postgres, the object store and the parse services; a `full`
                     profile for everything (ADR 0006)
infra/               other infrastructure files (included from compose.yaml if it grows)
docs/                ADRs, research, runbooks, incidents
.github/workflows/   CI (D8)
```
- **Heavy parser libraries** (Docling and its PyTorch dependency) go in their own uv dependency group. Only the parse
  image installs that group; the API image and the native environment leave it out.
- **Schema direction: decided in ADR 0014.** Pydantic models are the source and emit JSON Schema. Gemini and Ollama
  may each support only part of JSON Schema in structured output, so the shared schemas are kept to the subset both
  accept (checked in 1.5).
- **API client types (D31):** TypeScript types for every endpoint, including the field schemas, are generated from
  FastAPI's OpenAPI document (openapi-typescript) and called through a thin typed fetch wrapper (openapi-fetch). The
  generated file is committed, and CI fails if it drifts from the API. The drift checks run whenever `apps/api/**` or
  `packages/schemas/**` change (ADR 0008). The static showcase reads recorded JSON with
  the same types. Licences are checked when the packages are added.
- **Boundaries:** folder boundaries are kept by review at first. An automated import-boundary check may be added later
  (a new dependency, so it needs approval then).

## Consequences
- **Easier:** the whole system is visible in one place. Folders map cleanly to CI jobs if D8 adopts path filters. A
  schema change breaks both sides in one PR, where CI catches it.
- **Harder:** boundaries rely on discipline until a check exists. The one uv project grows as workers are added.
- **Regret risk in 12 months:** workers need conflicting Python dependencies (for example, two parsers that pin
  different PyTorch versions). Mitigation: split that worker into its own uv project inside `apps/`. No workspace is
  needed for that.

## Cost
$0 at 1x, 10x and 100x. No hosted build service is used.

## Revisit when
A second JS package appears (add pnpm workspaces, then Turborepo if builds get slow), a worker needs dependencies that
conflict with the rest, or jobs for unchanged folders add more than 2 minutes to a CI run (measured from CI logs once
D8 is built).
