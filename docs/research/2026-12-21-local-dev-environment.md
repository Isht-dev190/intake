# Local development environment, repo layout and parse-container isolation
Date: 2026-12-21 | Feeds: ADR 0006 (D6), ADR 0007 (D7), decision D27 (parse sandbox boundary)
Sources are numbered [n] and listed at the end with access dates. Anything we choose ourselves is labelled **proposal**.

## 1. Docker Desktop on Windows (WSL2 backend)
- Docker recommends storing "source code and other data that is bind-mounted into Linux containers" in the Linux
  filesystem. "Performance is much higher when files are bind-mounted from the Linux filesystem" [1].
- It advises against bind mounts from `/mnt/c` paths [1]. The page does not mention `C:\` paths as such.
- "Linux containers only receive file change events" when the files are on the Linux filesystem. Docker gives web
  workflows that "rely on inotify events for automatic reloading" as an example of what depends on this [1].
  **Inference, not stated by Docker:** hot reload inside a container, with source code kept on `C:\` and used from
  Windows, is likely slow or unreliable. Measured in 0.5 with a bind mount from `C:\`.
- Docker Desktop is free for personal use, education, non-commercial open-source projects, and "small businesses
  (fewer than 250 employees AND less than $10 million in annual revenue)". Professional use in larger organisations,
  government use and "commercial use beyond the free tier limits" need a paid subscription [2].
- Docker Desktop's VM is not a security boundary (carried over from the 2026-12-18 sandbox note [8]).

## 2. Compose features we rely on
- **Profiles:** "Services without a `profiles` attribute are always enabled." A profile is switched on with
  `docker compose --profile <name> up` or `COMPOSE_PROFILES=<name>`; `--profile "*"` enables all of them [3].
  Running a service by name starts it even when its profile is off, along with its `depends_on` services [3].
- **Internal networks:** "`internal`, when set to `true`, lets you create an externally isolated network" [5].
  We believe (not verified) that ports are not published for a container attached only to an internal network. A
  native process on Windows then could not reach it, so anything that talks to the parser over such a network must
  itself be a container. To be tested in 0.5.
- **Default file and project name:** "The default path for a Compose file is `compose.yaml` (preferred) or
  `compose.yml` that is placed in the working directory" [9]. Whether parent directories are searched was not
  confirmed. "By default, Compose assigns the project name based on the name of the directory that contains the
  Compose file"; a top-level `name:` overrides that default [10]. A top-level `include:` can pull in other Compose
  files [11].
- **Service hardening attributes** [6]:
  - `network_mode: "none"`: "Turns off all container networking."
  - `read_only`: the container is created "with a read-only filesystem".
  - `cap_drop`: "specifies container capabilities to drop".
  - `pids_limit`, `mem_limit` and `cpus`: limits on processes, memory and CPUs.
  - `tmpfs`, `security_opt` and `user`: documented on the same page, but not checked word for word in this pass.

## 3. Python packaging: uv
- uv declares development dependencies in the `[dependency-groups]` table (PEP 735). The `dev` group is included by
  default in `uv run` and `uv sync`. Installs can be narrowed with `--group`, `--only-group`, `--no-group`,
  `--no-default-groups` and `--all-groups` [4].
- uv workspaces share one lockfile. They are a poor fit when members have conflicting requirements (2026-12-19
  architecture note [7], source [49] there).
- **Proposal:** one uv project for the API and the workers, with the heavy parser libraries (Docling and its
  PyTorch dependency) in their own group. Only the parse image installs that group.

## 4. Repo layout prior art
Carried over from `2026-12-19-intake-architecture-options.md` section 8 [7]:
- Langfuse uses pnpm and Turborepo with `web/`, `worker/` and `packages/`. Documenso uses Turborepo with `apps/` and
  `packages/`. Both are TypeScript-heavy, with many JS packages.
- The FastAPI full-stack template uses `backend/` and `frontend/`.

Intake has one JS app, so Turborepo has nothing to speed up yet.

## 5. What this means for Intake (proposals)
- **Hybrid local setup (D6):**
  - `compose.yaml` sits at the repo root with `name: intake`, so `docker compose up` works from the root.
  - Postgres and the parse services run in Compose with no profile, so they always start.
  - API, other workers and web run natively for fast reloads and debugging.
  - A `full` profile runs everything in containers, the same way CI does.
- **Parse isolation (D27):**
  - The parse worker never runs natively, in any mode.
  - Its hardening uses the attributes in section 2.
  - Whether it gets `network_mode: "none"` (file hand-off) or an `internal: true` network shared only with its
    driver (HTTP) is decision D27.

## Confidence / what I could not verify
- **High:** the quoted text in sections 1 to 3, from Docker's and uv's documentation ([1]–[6], [9]–[11]). The
  "we believe" item about internal networks in section 2 is not verified.
- **Not verified:**
  - The exact wording for `tmpfs`, `security_opt` and `user`.
  - Whether `uv sync --only-group` leaves out the project itself (check when writing the parse Dockerfile).
  - Docling install size and time inside the parse image (measure in 1.4).
  - Reload speed with a bind mount from `C:\` (measured in 0.5 to test the reason for rejecting all-in-Compose).
  - Port publishing for internal-only networks, and whether Docker Desktop's VM can see the Windows drives (tested
    in 0.5 and 1.4).

## Sources
1. Docker Desktop WSL 2 best practices, https://docs.docker.com/desktop/features/wsl/best-practices/ (accessed 2026-12-21)
2. Docker Desktop licence agreement, https://docs.docker.com/subscription/desktop-license/ (accessed 2026-12-21)
3. Compose profiles, https://docs.docker.com/compose/how-tos/profiles/ (accessed 2026-12-21)
4. uv: managing dependencies (dependency groups), https://docs.astral.sh/uv/concepts/projects/dependencies/ (accessed 2026-12-21)
5. Compose file reference, networks, https://docs.docker.com/reference/compose-file/networks/ (accessed 2026-12-21)
6. Compose file reference, container spec, https://docs.docker.com/reference/compose-file/container-spec/ (accessed 2026-12-21)
7. Internal: `docs/research/2026-12-19-intake-architecture-options.md` (sections 8 and 11)
8. Internal: `docs/research/2026-12-18-sandbox-runtime-aws.md` (Docker Desktop VM is not a boundary; dedicated WSL2
   distro recommendation)
9. Compose application model, https://docs.docker.com/compose/intro/compose-application-model/ (accessed 2026-12-21)
10. Compose project name, https://docs.docker.com/compose/how-tos/project-name/ (accessed 2026-12-21)
11. Compose `include`, https://docs.docker.com/compose/how-tos/multiple-compose-files/include/ (accessed 2026-12-21)
