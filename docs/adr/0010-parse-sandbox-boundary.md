# 0010 Parse sandbox boundary: a trusted driver and an untrusted parser

Status: accepted (2026-12-21). Amended the same day after review: the driver's database role, one document per parser
process, models baked into the image, and the residual-risk wording. Later review rounds the same day: the in-container
supervisor, file and process cleanup between documents, and the driver's readiness wait.

## Context
- **CLAUDE.md §9:** untrusted files are parsed in an isolated worker. It runs non-root, with a read-only root
  filesystem, no network egress, no secrets, and CPU, memory and time limits. The Docker socket is never mounted. The
  parser therefore cannot hold the database password; something trusted must hand it work and take the result.
- **ADR 0006:** the parse services always run in Compose, while the other workers run natively on Windows.
- **Facts and beliefs** (`docs/research/2026-12-21-local-dev-environment.md` §1–2):
  - `internal: true` networks are "externally isolated".
  - `network_mode: none` "turns off all container networking".
  - Folders bind-mounted from the Windows side give containers no file-change events.
  - We believe, but have not verified, that ports are not published for containers attached only to an internal
    network. If so, a native process cannot reach such a container. To be tested in 0.5.
- **Docker Desktop's VM is not a security boundary** (`docs/research/2026-12-18-sandbox-runtime-aws.md`).

## Options
1. **Do nothing:** parse inside the extract worker's process. This breaks §9.
2. File hand-off with no network: the parser runs with `network_mode: none`, and a native driver passes files through
   shared folders. Zero network, but it means polling, a writable shared folder that can be tampered with, and file
   messaging to design.
3. **Two containers:** a trusted driver and an untrusted parser on an internal-only network, talking HTTP.
4. The parser talks to Postgres with a narrow login. This breaks "no secrets".
5. A fresh container per document via the Docker API. This needs the Docker socket, which §9 forbids. Rejected.
6. Option 3, run on Docker Engine in a dedicated hardened WSL2 distro from day one.

## Decision
Option 3.

**Driver** (trusted, always on in Compose):
- has its own env file and its own database role, `parse_driver` (ADR 0017). Its grants cover reading the document,
  writing parse artefacts, the parse state transition and enqueueing the extract job. Like every worker role, it can
  also read and update Procrastinate's job table, which holds every tenant's jobs: a documented exception (ADR 0017);
- has read access to uploads and write access to parse artefacts in the object store (ADR 0013);
- sits on the default network and on the parser's internal network;
- sends each file's bytes to the parser over HTTP, with a timeout;
- validates the response against a schema and treats it as untrusted data;
- listens on no port on the internal network: only the driver opens connections, to the parser;
- waits until the parser reports ready before sending, and that wait does not count as a job attempt (ADR 0015).

**Parser** (untrusted, always on in Compose):
- on the internal network only, with no env file and no mounts apart from a tmpfs `/tmp` (and `/dev/shm` only if
  Docling needs it, below);
- non-root, read-only root filesystem, all capabilities dropped, `no-new-privileges`;
- process, memory and CPU limits;
- a per-request time limit enforced inside the service as well as by the driver's timeout;
- the server is our own thin wrapper around Docling and Tesseract, with docling-serve as the fallback;
- **one document per process:** a small supervisor inside the container, which never opens documents itself, starts a
  fresh child process for each document, one child at a time. Each child runs in its own process group. When it exits,
  the supervisor kills every other process in the container, confirms through `/proc` that none remain (or recycles the
  container if it can't), and empties all of `/tmp`.
  `/dev/shm` is turned off (`ipc: none`) if Docling runs without it; otherwise the supervisor empties it too (Docker
  mounts a writable `/dev/shm` by default; not verified, tested in 1.4). The design aim is that nothing a child writes
  survives into the next document; 1.4 has to prove it. The container is also recycled every N documents (N set in
  1.4).
  - Why not restart the container per document: Docker's docs say a restart policy "only takes effect after a
    container starts successfully", meaning "up for at least 10 seconds"
    (https://docs.docker.com/engine/containers/start-containers-automatically/, accessed 2026-12-21). Quick receipts
    would exit sooner than that.
  - Residual risk: children share a user ID and the tmpfs with the supervisor, so a compromised child might interfere
    with the supervisor or leave something the cleanup misses. Whether a same-user process can trace another depends on
    the kernel and seccomp profile (not verified). 1.4 tests that a child cannot signal or trace the supervisor; the S5 threat model records the rest;
- Docling's and Tesseract's models are baked into the image at build time, because the parser has no network access
  at run time.

**CLAUDE.md §9 is clarified to match:** the only permitted network peer is the trusted parse driver, on an
internal-only network; the untrusted parser holds no credentials, and the trusted driver holds only its scoped
database and object-store credentials.

**Acceptance tests (1.4):** each of these is proven by a test before 1.4 is done.
- The parser cannot reach the internet, Postgres, the host, the LAN, the tailnet or the object store.
- Its environment holds only variables on a committed allowlist of non-secret names.
- A fixture parses with all networking turned off, which proves the models are in the image.
- After each document, the next request is served by a new child process with an empty temporary folder.
- A file that child N writes anywhere it can write (`/tmp`, `/dev/shm`) is gone before child N+1 starts.
- A child that double-forks a background process leaves no live process when child N+1 starts.
- A child process cannot signal or trace the supervisor.
- The parser cannot open a connection to the driver (the driver listens on no internal port).
- 20 or more consecutive documents parse end to end, measured, before the per-document cost is accepted.
- It runs as non-root, and its root filesystem is read-only.
- No other container is attached to its network.

**Where hostile test fixtures run:** the S5 threat model decides. The choices are option 6 on this machine, or an
ephemeral host, which needs a budget ADR. Until then, only public datasets are parsed.

## Consequences
- **Easier:** no shared folders at all; standard HTTP timeouts; scale-out by adding parser replicas; the pattern maps
  to Kubernetes network policies later.
- **Harder:** two services instead of one, and a test must keep the internal network to two members.
- **Failure behaviour:**
  - A poison file hangs or crashes the parser. The driver times out, and the job retries with backoff, then goes
    dead (ADR 0015).
  - The supervisor starts a fresh child with a clean temporary folder, as it does after every document.
  - Other stages are unaffected.
- **Security:** known residual risks include:
  - a container escape into the Docker Desktop VM, which may see the Windows drives (not verified; checked in 1.4);
  - crafted output for the document the parser was given. The driver's schema validation, and later stages treating
    parsed text as untrusted data, limit this one.
  - The S5 threat model lists the rest.
- **Regret risk in 12 months:** per-document child processes make the parser the bottleneck. Mitigation: more
  replicas (the driver load-balances), or models loaded once in the supervisor if 1.4 shows start-up dominates.

## Cost
$0 at 1x and 10x (local containers). 100x needs a deployed backend, which is not costed here (a future hosting ADR).

## Revisit when
- Hostile fixtures are about to be parsed (S5): move to option 6 or an ephemeral host.
- A test shows another container can join the parser's network.
- The 0.5 test shows a native process can reach a container on an internal-only network. That is an isolation
  finding, not an opportunity: the parse network design is re-checked before 1.4, and the parser must also be shown
  unable to reach the host.
- The oldest parse job stays older than 5 minutes under normal load (a planning threshold).

## Outcome of 1.4 (2026-12-24)
Built as decided: `apps/parser` (supervisor, child, image) and `intake_api.parse` (the driver); Compose services
`parser` and `parse-driver` on the internal network `parse`. Choices and findings from 1.4 and its review:
- **Our own wrapper**, not docling-serve: a standard-library supervisor and a Docling child. Docling 2.159.2
  (`docling-slim` with only the PDF, image and local-model extras), CPU-only torch, OCR through the Tesseract CLI
  (5.5.0, English) from Debian. Only the layout model is baked in. The build fails unless the models match the
  committed SHA-256 manifest `apps/parser/models.sha256`, and every parse records the manifest digest and the Tesseract
  version.
- **`/dev/shm` and IPC:** `ipc: none` gives the container no `/dev/shm` and a private IPC namespace; Docling runs
  without it. After each child the supervisor empties `/tmp`, `/dev/mqueue` and `/dev/shm` (if present) and removes
  every SysV IPC object. A test checks that these are the only mounts a child can write to.
- **Cleanup fails closed:** any cleanup error recycles the container. Recycling also happens after
  `INTAKE_PARSER_RECYCLE_AFTER` documents (200, a first value); that `restart: unless-stopped` brings the container back
  is untested (follow-up 7). Cleanup refuses to run outside the image (a marker variable and `/.dockerenv`).
- **Orphans:** `init: true` (tini as PID 1) reaps them; the supervisor kills every other process after each child,
  zombies included, and counts a process as gone only when none of its threads is alive. The re-review found a process
  whose main thread had exited (a zombie leader) with another thread still running: the first kill loop skipped
  zombies, so it survived and could read the next document's input and forge its output. Fixed and tested. The
  child's input and output go through files in `/tmp`, read with a cap, so a process that keeps a pipe open can't stall
  the supervisor.
- **PID 1 is never killed** and ran as the children's user (root since the amendment below), so only the kernel's
  Yama ptrace restriction stopped a child attaching to it. The supervisor refuses to start unless `kernel.yama.ptrace_scope` is 1 or more (it is 1 on Docker
  Desktop); a host where it is 0 can't run the parser.
- **The parse network's gateway was reachable.** An internal network's bridge still holds the IPAM gateway address on
  the Docker host, and the host answered there on every port probed. The bridge now takes no IPv4 address
  (`com.docker.network.bridge.inhibit_ipv4`), so the parser has no gateway and no route off its subnet (tested).
- **The driver bounds what it reads:** identity encoding only, raw bytes counted against a cap, content-length checked
  first; `parse-driver` has a 512 MB memory and 128-process limit.
- **Amendment (2026-12-24, maintainer decision; closes follow-up 24): two user IDs.** Children now run as uid/gid 10010
  (`parse-child`, no supplementary groups, no capabilities); the supervisor and tini (PID 1) run as root holding only
  `CAP_SETUID`, `CAP_SETGID` and `CAP_KILL` (`cap_drop: [ALL]` plus those three; read-only root, `no-new-privileges`
  and the other limits unchanged). Why root: Docker gives no capabilities to a non-root user's process (no ambient
  capabilities, and `no-new-privileges` blocks file capabilities), and starting children as another user needs
  SETUID/SETGID. The supervisor refuses to start with any other capability or without `no_new_privs`. This closes:
  a child signalling, stopping or tracing the supervisor or PID 1, reading their `/proc` entries, and opening the
  supervisor's files (input, output, errors live in a root-only `0700` directory in sticky `/tmp`, which a child can't
  remove or rename; the child holds them only as inherited descriptors, and each document gets new files). Root
  without `CAP_DAC_OVERRIDE`/`CAP_FOWNER`/`CAP_SYS_ADMIN` can't delete a child's files or IPC objects, so cleanup runs
  a short helper as uid 10010 (`kill(-1, SIGKILL)`, then it empties `/tmp` but the supervisor's directory,
  `/dev/mqueue`, `/dev/shm` and SysV IPC); the supervisor then checks, as root, that no other process has a live
  thread and that all of those are empty, and recycles otherwise. Residual risks: the supervisor is uid 0, so a bug
  in it (it never opens documents) runs as root with those three capabilities, inside the same container limits;
  `CAP_KILL` lets it kill any process in the container, by design; children still share the kernel, the tmpfs and
  each other's uid (one child at a time, and nothing survives a document); a kernel exploit from a child is not
  addressed by user IDs (S5 threat model).

Acceptance tests (`apps/parser/tests` in the image with `--network none` and the Compose restrictions;
`apps/api/tests/test_parse_sandbox.py` against the running stack; `apps/api/tests/test_parse.py` for the driver):

| Test | Status |
|---|---|
| Can't reach the internet, Postgres, the host, the LAN, the tailnet or the object store | Passed on Docker Desktop after the gateway fix: Postgres, the object store, public, LAN and tailnet addresses by IP, `host.docker.internal` on 22, 5432, 8333, 2375 and 8000; outside names don't resolve; the network has no gateway, the parser no route off its subnet and no IPv6. The former gateway address (.1) now belongs to a member of the network, so it is not probed. "Connection refused" counts as reached. One probe per target, not a port scan |
| Environment only on a committed allowlist | Passed: container and child |
| A fixture parses with all networking off | Passed: drawn PNG and PDF receipts, `--network none` |
| Each document gets a new child and an empty `/tmp` | Passed |
| Nothing child N writes survives into N+1 | Passed for `/tmp` (including read-only and 1500-level trees), `/dev/mqueue`, SysV IPC, and a process behind a zombie leader; there is no `/dev/shm`. A tree deeper than PATH_MAX should make cleanup fail and recycle the container (fails closed by design; untested) |
| A double-forked background process doesn't outlive its document | Passed |
| A child can't trace the supervisor | Passed (EPERM, from Yama); the supervisor is also not dumpable, so its `/proc` environment and open files are denied to children (tested) |
| A child can't signal the supervisor | Passed after the 2026-12-24 amendment (children as uid 10010): EPERM for the supervisor and PID 1 (`test_a_child_cannot_signal_the_supervisor`); also `test_a_child_cannot_open_the_supervisors_files` and `test_a_child_cannot_read_the_supervisor_through_proc` |
| The parser can't open a connection to the driver | Passed: refused; the driver listens on nothing but Docker's embedded DNS resolver (127.0.0.11) |
| 20+ consecutive documents end to end, measured | Passed: run `parse-soak-20261224-054907` (PROJECT.md §12) |
| Non-root, read-only root | Passed: read-only root; since the 2026-12-24 amendment the children are non-root (uid 10010, no capabilities) and the supervisor is root with only SETUID, SETGID and KILL (tested in the image and on the running container) |
| No other container on its network | Passed |

The Compose-level tests run only on the dev machine, not in CI (follow-up 25). (Update 2026-12-28: CI's `parser`
job now runs them on a Linux runner and fails on any skip; first green run 52358189327 on 53a92c1. Follow-up 25 closed.)

**Per-document cost** (measurements, not results, quoted under PROJECT.md §12's amendment of 2026-12-29; run `parse-soak-20261224-054907` at fee151f, 25 synthetic receipts, one at a time, upload to
`parsed`, no retries): median 8.22 s, range 7.78 to 9.42 s, with the parser limited to 2 CPUs. Earlier runs: 6.92 s
median before the review fixes (`parse-soak-20261224-043244`, dd03110, with a test load running at the same time) and
8.27 s after the first fixes (`parse-soak-20261224-051116`, 5421bcf). One pass each under different conditions: the
later runs were slower, and the cause is not measured (follow-up 31). Accepting this cost for the MVP is the
maintainer's call.

**Residual risks found in 1.4:**
- **The Docker Desktop VM mounts the Windows C: drive read-write as root** (`/mnt/host/c`, 9p drvfs; checked
  2026-12-24 with a privileged throwaway container). A container escape from the parser would reach the whole drive.
  This is why hostile fixtures stay off this machine until S5 decides (above). Maintainer decision 2026-12-24: not
  accepted. Options reviewed the same day: no Docker Desktop setting drops the mount on the WSL 2 engine; a second WSL 2
  distro doesn't isolate (all distros share one kernel, and root can mount drvfs again); Enhanced Container Isolation
  needs Docker Business; a dedicated Hyper-V VM for the parser works but was judged too much to run by hand. Chosen:
  Docker Desktop's Docker VMM engine, which runs in its own VM and lets containers bind-mount only the folders in File
  sharing, set to `infra/` alone (runbook `docs/runbooks/docker-vmm.md`). Open until the switch is made and the VM's
  mounts are checked (follow-up 29); the parser would still share that VM with Postgres and the dev credentials.
- **The dev Postgres trusted every connection** (fixed 2026-12-24, follow-up 28): generated passwords per role and for
  the superuser, scram-sha-256 for every TCP connection, trust only on the container's own Unix socket (runbook
  `docs/runbooks/local-db-auth.md`; test `tests/test_db_auth.py`).
- **`inhibit_ipv4`** is verified only on Docker Desktop (engine 29.9.3); on a Linux engine it is untested.
