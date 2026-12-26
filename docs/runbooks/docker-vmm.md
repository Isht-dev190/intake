# Runbook: Docker Desktop on Docker VMM, sharing only `infra/` (follow-up 29)

Why: on the WSL 2 engine the Docker Desktop VM mounts `C:\` read-write as root at `/mnt/host/c`,
so a container escape from the parser would reach the whole Windows drive. Maintainer decision
2026-12-24: fix it, but not with a dedicated parser VM (too much to run by hand). Docker VMM runs
the engine in its own VM, separate from the WSL distributions, and containers can bind-mount only
the folders listed in File sharing, which starts empty (docs.docker.com/desktop/features/vmm/,
read 2026-12-24). Every host bind mount in `compose.yaml` is under `infra/`, so that is the only
folder shared.

What it does not do: the parser still shares a VM with Postgres, the object store and the
credentials under `infra/local/`. The docs don't say whether the VM itself holds a mount of all of
`C:\` or only the shared folders: step 5 checks it.

## Steps
1. **(admin)** `Enable-WindowsOptionalFeature -Online -FeatureName HypervisorPlatform -All`, then restart Windows.
2. Docker Desktop: Settings > General > Virtual Machine Manager > **Docker VMM** > Apply & restart.
   If it isn't offered, update Docker Desktop first.
3. Settings > Resources > File sharing: add only `C:\dev\skill-lab\infra`. Nothing else.
4. Rebuild the stack in the new VM: images, containers and volumes don't move between VM managers
   (the WSL 2 engine's data stays on its own disk; switching back brings it back).
   `uv run intake-dev credentials`, `docker compose up -d --build --wait`, `uv run intake-db setup`.
5. Check: a throwaway privileged container lists the VM's mounts; no drive other than the shared
   `infra` folder may appear, and a bind mount of another path must fail with "not shared from the host".
6. Re-run the parse sandbox tests and a soak run (record it in PROJECT.md section 12).
