# 0006 Local development environment: hybrid Compose and native

Status: accepted (2026-12-21). Revised the same day after review: the isolation controls are stated as acceptance
criteria (not yet in place), credentials are scoped per process, and the Compose file moves to the repo root.
Amended 2026-12-21 by ADR 0010 (the parse services' shape and acceptance criteria), ADR 0013 (the object store)
and ADR 0017 (database roles).

## Context
- **Development machine:** a Windows 11 laptop with Docker Desktop (WSL2 backend), uv, pnpm and Node installed
  natively. The project lives on the Windows filesystem.
- **Container performance on Windows** (`docs/research/2026-12-21-local-dev-environment.md` [1]):
  - Docker's guidance is that files bind-mounted from the Linux filesystem perform much better.
  - Linux containers receive file-change events only for files on the Linux filesystem.
  - The guidance is phrased for `/mnt/c` paths used from a Linux shell. That it applies equally to `C:\` paths used
    from Windows is **our inference**, measured in 0.5 (reload time with a bind mount from `C:\`).
- **Isolation rule (CLAUDE.md §9):** the parse worker runs non-root, with a read-only root filesystem, no network
  egress, no secrets, and CPU, memory and time limits. The Docker socket is never mounted. Being in a container does
  not by itself meet this rule.
- **Sandbox research** (`docs/research/2026-12-18-sandbox-runtime-aws.md`):
  - Docker Desktop's VM is not a security boundary.
  - For untrusted workloads on Windows, it recommends Docker Engine inside a dedicated WSL2 distro with drive
    automount and Windows interop disabled.
  - gVisor needs a Linux host.
  - Deliberately malicious fixtures should run only on an ephemeral host.
- **Data in scope:** the MVP parses public datasets only (PROJECT.md §2). Hostile test fixtures arrive in S5.
- **One machine runs the architecture:** every service runs on the development machine, as designed. Only model
  inference runs elsewhere, on the GPU machine (ADR 0004).
- **Docker Desktop licence:** free for personal use, education, non-commercial open-source projects, and small
  businesses (fewer than 250 employees and less than $10M annual revenue) [2]. This project relies on the personal-use
  and small-business categories, not the open-source one: it is source-available, not open source.

## Options
1. **Do nothing / simplest:** everything native, with Postgres installed on Windows and no Docker. This breaks the
   isolation rule and the reproducibility goal.
2. Everything in Compose, with source bind-mounted for hot reload. One command, identical to CI. But reloads are
   expected to be slow on Windows (to be measured), and debugging is harder.
3. **Hybrid:** Postgres and the parse services in Compose; the API, other workers and web native; a `full` profile
   runs everything in containers.
4. Develop inside WSL2, with the repo moved to the Linux filesystem. Fast, and close to Linux production, but the
   editor and tools work across the WSL boundary.
5. Dev containers (`devcontainer.json`). Easy for contributors, but a second environment to maintain, tied to one
   editor.
6. Hybrid, with the parse services on Docker Engine in a dedicated, hardened WSL2 distro (the 2026-12-18
   recommendation). This gives stronger separation from the Windows drives, but means a second Docker engine to run
   and debug now, for public-data parsing that does not yet need it.

## Decision
Option 3. Option 6 is **proposed** as a step before hostile fixtures. ADR 0010 leaves that choice to the S5 threat
model (see "Revisit when").

**What runs where:**
- **Always in Compose:**
  - Postgres.
  - The parse services, from 1.4. They never run natively.
  - The local S3-compatible object store (ADR 0013), from 1.2.
  - These services have no profile, so `docker compose up` always starts them [3].
- **The parse services' shape** is decided in ADR 0010 (D27): a trusted driver plus an untrusted parser.
- **Native:** the API, the extract, validate and deliver workers, the maintenance worker, the dataset importer (a CLI
  command) and the web app (`uv run`, `pnpm dev`).
- **`full` profile:** `docker compose --profile full up` runs every service as a container. The CI steps that use it
  are **proposed** here and decided in D8.

**Acceptance criteria for the untrusted parser** (CLAUDE.md §9; tested in 1.4; **none is in place yet**). ADR 0010
holds the full list and its tests, and the trusted driver's scoping:
- non-root user;
- read-only root filesystem;
- "no network egress" (CLAUDE.md §9): it cannot reach the internet, Postgres, the host, the LAN or the tailnet. Its
  one permitted peer is the trusted driver, on an internal-only network (ADR 0010);
- no secrets in the environment;
- CPU, memory and time limits;
- no Docker socket;
- no mounts apart from a tmpfs `/tmp` (and `/dev/shm` only if Docling needs it): files arrive as bytes over HTTP from
  the driver, and results go back the same way (ADR 0010).

**Credentials are scoped per process:**
- Each process reads validated environment variables and receives only the variables it needs: one env file per
  process or Compose service (for example `.env.api.local`), never one shared file.
- The untrusted parser gets no env file and no mounts. The trusted driver gets its own env file, with its own database
  role (`parse_driver`, grants in ADR 0017) and object-store keys scoped as in ADR 0013.
- Planned negative test (1.4): the parser container's environment holds only variables on a committed allowlist of
  non-secret names. (Checking for known secret names would prove nothing while the secret inventory is empty.)

**Native and `full` modes differ** in host names, file paths, operating system and how env files are loaded. CI on
Linux covers the `full` side.

**Housekeeping:**
- The Compose file is `compose.yaml` at the repo root, with a top-level `name: intake`. Compose's default file is
  `compose.yaml` in the working directory [9], and the project name otherwise comes from the folder that holds the
  file [10]. So `docker compose up` works from the root, and container and volume names stay the same whatever the
  folder is called. Caveat: two checkouts of the repo (a second clone or a git worktree) then share the same
  containers and Postgres volume, unless one sets `COMPOSE_PROJECT_NAME`. The runbook notes this.
- Postgres's port is published to `127.0.0.1` only.
- Docling stays in the parse image. The native Python environment never installs it.
- Docker Desktop and WSL settings that are set by hand (backend, VM memory limit) get a bootstrap step in
  `docs/runbooks/local-dev.md` (0.5).

## Consequences
- **Easier:**
  - fast edit-reload-debug loops with a small Docker surface;
  - the parse services are containerised from their first line of code;
  - no repo move.
- **Harder:**
  - Two run modes can drift. Mitigation: CI exercises `full`.
  - Native processes share one operating-system user, so credential scoping between them relies on separate env
    files and tests, not on container boundaries.
- **Failure behaviour:** if Docker Desktop is not running, Postgres is down. `/healthz/ready` fails and says so,
  rather than half-working.
- **Security:**
  - A parser that escapes its container reaches the Docker Desktop VM, which is not a security boundary. It may be
    able to see the Windows drives (not verified; checked in 1.4).
  - Mitigation: public data only, now; the §9 controls from 1.4, and one document per parser process (ADR 0010).
  - **Before deliberately hostile files are parsed**, the S5 threat model chooses between two places to run them:
    - option 6, optionally with gVisor inside it (gVisor needs a Linux host);
    - an ephemeral host, as the 2026-12-18 note recommends. That is not available at $0 while AWS is deferred, so
      choosing it needs a budget ADR.
- **Regret risk in 12 months:** Windows-only bugs (paths, line endings, file locks) that Linux CI catches late.
  Mitigation: `.gitattributes` already normalises line endings, and CI runs on Linux.

## Cost
$0 at 1x, 10x and 100x: local development only, and Docker Desktop is free under its current terms [2]. If those
terms stop fitting, Docker Engine inside a WSL2 distro is the $0 fallback (the setup described in the 2026-12-18
sandbox note).

## Revisit when
- **Option 6:** hostile test fixtures are about to be parsed (S5), or D27 needs gVisor or another Linux-only runtime.
- **Option 4:** three or more Windows-only bugs are logged in `docs/reliability-metrics.md` (created in 0.5) within a
  month.
- **Option 2:** the 0.5 measurement shows a code change reaching a running container through a bind mount from `C:\`
  in under 2 seconds. That is a planning threshold, set before measuring.
- **Option 5:** a second contributor joins.
- Docker Desktop's licence terms change.

Sources: `docs/research/2026-12-21-local-dev-environment.md`: [1] Docker WSL best practices, [2] Docker Desktop
licence, [3] Compose profiles, [9] Compose application model, [10] Compose project name.
