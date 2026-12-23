# Research: Sandbox runtime for untrusted skill runs, locally and on AWS
Date: 2026-12-18 | Feeds: ADR (Sandbox runtime) | Status: research note

## Question
Which sandbox runtime should run the agent's tools (read/write/run, e.g. compile and run CASTLE C programs) for each task, locally and on AWS? Constraints: skills are untrusted; no network, non-root, read-only root fs, CPU/memory/time limits, no secrets inside, never mount the Docker socket; model API keys stay in the worker; batch workload of about 540 sandbox runs per experiment at 1-10 min each; budget of tens of USD per month; team of one; Inspect AI is the likely eval core.

## Bottom line (5-10 lines)
- Sandbox compute is cheap at this scale: every option below costs roughly $0.70-$9 per 540-run experiment (estimate, not measured). Cost should not drive the choice. Isolation, fit with Inspect and how much you have to operate should.
- **Local:** Inspect's built-in `docker` sandbox with a hardened compose file, plus gVisor (`runtime: runsc`) for every run that loads skill content, because every skill under test is untrusted. gVisor needs a Linux host, so on Windows use Docker Engine inside a dedicated WSL2 distro with drive automount and Windows interop disabled and no credentials inside it. Run deliberately malicious fixtures only on the ephemeral EC2 host (review finding H3) [2][10].
- **AWS (MVP):** one EC2 instance (m7i/c7i family, Spot where possible) running the worker, Inspect, Docker and gVisor. Create it with IaC only for an experiment, then destroy it. This is the same sandbox provider as local, so traces stay comparable. Estimate: $1.3-$3 per experiment [28][29].
- **Fargate task per run** gives the strongest isolation without running servers yourself (no shared kernel) [4]. But Inspect has no ECS/Fargate provider [2], Fargate cannot disable networking per task [22], and security groups do not filter DNS or the ECS metadata endpoint [25]. Building that provider is real work. Use it later, not first.
- **New in 2026 and worth watching:** Lambda MicroVMs (Firecracker, up to 8 h, launched June 2026) [16][19], ECS "isolated tasks" (a Nitro VM per task on EC2) [21], and EC2 nested virtualization on C7i/M7i/R7i/C8i/M8i/R8i [7][9]. None has an Inspect provider today.
- **EKS: overkill.** The control plane alone is $0.10/h, which is $73/month if left on [27].
- **Managed sandboxes:** E2B, Daytona and Modal plug into Inspect through `inspect-sandboxes` [44]. They are cheap and strongly isolated, but task data and agent actions leave AWS, and you take on a vendor API key.

## Findings
**Inspect AI sandboxing**
- Built-in providers are `local` (no isolation at all) and `docker`. Extensions add `k8s`, `proxmox`, `vagrant`, `openshell`, plus `daytona` and `modal` via `inspect-sandboxes` [2]. The `inspect-sandboxes` docs also list `e2b` [44]. No ECS, Fargate, Lambda, EC2-per-run or Vercel/Cloudflare/AgentCore provider is listed [2][44].
- Inspect's generated compose file sets `network_mode: none`. A custom compose file replaces that default, so you must add it back. It "applies only to processes inside the container", so tools and scorers running in the Inspect process can still reach the network [2].
- Inspect warns that with the default runtime "containers share the Docker host's kernel". It also says not to rely on a non-root user to contain an adversarial model, and not to rely on the Docker Desktop VM as a boundary. For higher-risk evaluations it suggests Kubernetes with gVisor or a VM-based provider. `runtime: runsc` per service needs a Linux host [2].
- Writable host mounts need an explicit opt-in (`unsafe_allow_writable_host_mounts`). The docs say not to mount home directories, credential folders or `.env` files [2].
- The k8s provider enables gVisor by default and uses Cilium network policies. DNS is limited to the namespace plus `allowDomains` [45].
- AISI frames isolation along three axes: tooling, host and network [46].

**Local Docker plus gVisor**
- Docker drops most capabilities by default. Its stated best practice is to drop everything not explicitly needed. "Only trusted users should be allowed to control your Docker daemon." [47]
- Hardening flags exist: `--read-only`, `--pids-limit`, `--cap-drop`, `--security-opt no-new-privileges`, `--user`, `--memory`, `--cpus`, `--tmpfs`, `--runtime` [48].
- gVisor intercepts syscalls ("No system call is passed through directly to the host"). It does not protect against hardware side channels, and it relies on host cgroups to stop resource exhaustion [11].
- Install requirements: Linux 5.9+, x86_64 or arm64. Setup is `runsc install` followed by a Docker reload [10]. The default platform, Systrap, needs no hardware virtualization [52].
- On Windows, a community post reports running runsc under Docker Desktop's WSL2 backend [51]. There is no official support statement, so treat this as unverified.

**ECS Fargate**
- "Each Fargate task has its own isolation boundary and does not share the underlying kernel, CPU resources, memory resources, or elastic network interface with another task." [4]
- Fargate is reported to run tasks on Firecracker microVMs. I saw this only in a search excerpt of an AWS blog and did not open the page [5]. Unverified.
- Fargate has no privileged containers (so no Docker-in-Docker). The only capability you can add is CAP_SYS_PTRACE [3][22].
- `disableNetworking`, `dockerSecurityOptions` and `privileged` are not valid parameters. Networking is always `awsvpc` [22]. You cannot turn the network off; you can only restrict it with subnets, routes and security groups.
- `ulimits` are supported, so `nproc` can bound a fork bomb. No `tmpfs` [22].
- Ephemeral storage is 20 GiB by default and up to 200 GiB [24].
- On platform 1.4.0, image pull, logs and secrets all go through the task ENI [23]. A no-egress security group therefore also blocks image pulls, unless you add ECR/S3/Logs VPC endpoints or open a route to the internet.
- Security groups do not filter Amazon DNS, instance metadata or ECS task metadata endpoints [25]. DNS exfiltration still works even with a deny-all egress security group.
- Price in us-east-1: x86 $0.04048/vCPU-h and $0.004446/GB-h. Arm $0.03238/vCPU-h and $0.00356/GB-h. Per-second billing with a 1-minute minimum. Spot is "up to 70%" cheaper and interrupts with a 2-minute warning [1][4]. I could not get the live Spot rate or any other region's rates from the page.
- AWS publishes no absolute task-start latency. It reports relative gains only, for example up to 27% faster with zstd images, and suggests SOCI lazy loading for images over 250 MiB [22]. Startup time is unverified and must be measured.

**ECS isolated tasks (new)**
- Each task runs in its own Nitro Sandbox, a lightweight VM with its own kernel, on ECS Managed Instances in your account. AWS calls this "equivalent VM-level, per-task isolation to AWS Fargate", with bin-packing of several tasks per instance.
- The sandbox exposes an IMDSv2-only surrogate that serves placement metadata only. Ephemeral storage is fixed at 20 GiB [21].
- I did not fetch pricing.

**EC2 plus Docker plus gVisor**
- Third-party snapshot prices for us-east-1 Linux [28][29]:
  - c7i.large (2 vCPU, 4 GiB): $0.08925/h on-demand, about $0.032/h Spot.
  - m7i.xlarge (4 vCPU, 16 GiB): $0.2016/h on-demand, about $0.086/h Spot.
- Spot prices move, so check live rates.

**Lambda Functions**
- Firecracker underlies Lambda [6].
- The function timeout is now up to 1,800 s (30 min), not the 15 min often quoted. `/tmp` is 512 MB-10,240 MB. Up to 10,240 MB memory, and 1,769 MB equals 1 vCPU. 1,024 processes/threads [13].
- `/tmp` persists across warm invocations and is not cleared on reset [14]. That contaminates trials.
- The runtime injects the execution role's `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` as environment variables [15]. Untrusted code can read them unless the role has no permissions at all.
- Price: $0.0000166667/GB-s and $0.20 per 1M requests. Free tier is 400,000 GB-s and 1M requests per month [12].

**Lambda MicroVMs (new, June 2026)**
- Firecracker VMs with their own kernel. Snapshot-based start, suspend and resume. Up to 8 h per MicroVM; x86_64 and ARM64 [13][16][19].
- Egress defaults to public internet. The only egress option is a VPC connector governed by security groups and NACLs [17]. I found no documented "no network" option. Unverified whether a deny-all security group fully blocks egress, including DNS.
- RunMicrovm is limited to 5 TPS by default [13].
- Rates: AWS's page says per-second, baseline plus burst [18]. Only a third party lists unit rates: $0.0000276944/vCPU-s and $0.0000036667/GB-s in us-east-1 [20]. Unverified against AWS.

**Firecracker direct and EC2 nested virtualization**
- Firecracker needs KVM, boots in under 125 ms and adds less than 5 MiB per VM [6].
- Since 16 Feb 2026, EC2 supports nested virtualization (KVM/Hyper-V as the L1 hypervisor) on virtual instances. The list started with C8i/M8i/R8i and was extended in June 2026 to C7i/M7i/R7i/I7i/X8i and flex variants. No extra cost [7][8][9].
- AWS recommends bare metal for performance-sensitive nested workloads [7].
- So Firecracker on an m7i is now possible, but you would own the VMM, images, networking (tap devices) and an Inspect provider. Too much to operate for one person.

**EKS**
- $0.10 per cluster-hour on standard support and $0.60 on extended support. Auto Mode adds a per-instance fee [27].

**Managed sandbox services**

| Service | Isolation | Network off | Price | Free tier | Inspect provider |
|---|---|---|---|---|---|
| E2B | Firecracker microVM per session [31] | CIDR/hostname egress control; full deny unverified [31] | $0.000014/vCPU-s, $0.0000045/GiB-s [30] | $100 one-time; Hobby: 1 h sessions, 10 concurrent [30] | Yes [44] |
| Modal | "gVisor or microVMs", not specified [34] | `block_network=True` [33] | Sandboxes $0.00003942/core-s, $0.00000667/GiB-s [32] | $30/month [32] | Yes, no compose [44] |
| Daytona | Containers with namespaces, or full VMs [36] | `network_block_all` [36] | $0.0504/vCPU-h, $0.0162/GiB-h, 5 GiB disk free [35] | $200 credit [35] | Yes, DinD [44] |
| Vercel Sandbox | Firecracker microVM [38] | Restrict outbound traffic [38] | $0.128/Active-CPU-h, $0.0212/GB-h in iad1 [37] | Hobby: 5 CPU-h, 420 GB-h, 45-min sessions, 10 concurrent [37] | None found |
| Cloudflare Containers | microVM with its own kernel [39] | `enableInternet: false` [39] | $0.000020/vCPU-s (active), $0.0000025/GiB-s, $0.00000007/GB-s disk [40] | Needs $5/month Workers Paid; includes 25 GiB-h, 375 vCPU-min, 200 GB-h [40] | None found |
| AgentCore Code Interpreter | "containerized environment"; microVM not confirmed in docs I read [42] | Modes PUBLIC / SANDBOX / VPC; SANDBOX still reaches S3, and sources conflict [43] | $0.0895/vCPU-h, $0.00945/GB-h, I/O wait free [41] | Not checked | None found |

AgentCore Code Interpreter's documented runtimes are Python, JavaScript and TypeScript [42]. I could not confirm `gcc` or custom images, so it is a poor fit for CASTLE.

**Escape history (why a shared kernel matters)**
- runc CVE-2024-21626 ("Leaky Vessels"): a leaked file descriptor allowed host filesystem access through WORKDIR or `runc exec`. Fixed in 1.1.12 [50].
- Nov 2025, CVE-2025-31133, -52565 and -52881: procfs write redirection leading to container escape and LSM bypass. AppArmor/SELinux may not stop them [49].
- Lesson: patch the runtime, and do not treat runc alone as the boundary for hostile code.

## Options compared

All cost figures are estimates, not measured. See the arithmetic section.

| Option | Isolation | Cold start | Cost per experiment | Ops effort | Inspect fit |
|---|---|---|---|---|---|
| Local Docker (runc), hardened | Shared host kernel [2] | Seconds (unmeasured) | $0 cash | Low | Native `docker` [2] |
| Local Docker + gVisor | User-space kernel, host syscalls minimized [11] | Seconds (unmeasured) | $0 cash | Low-medium (Linux/WSL2 only) | Native, `runtime: runsc` [2] |
| EC2 + Docker + gVisor (Spot) | gVisor on a shared host; you patch it | Instance boot plus seconds per container (unmeasured) | $1.29 (Spot) to $3.02 (on-demand) | Medium: AMI, patching, IaC lifecycle | Native `docker`, same as local |
| ECS Fargate task per run | Own kernel per task [4] | Unpublished; tens of seconds reported anecdotally (unverified) | $0.67 (Spot best case) to $2.22 (x86), plus endpoints | Medium-high: custom provider, VPC endpoints, DNS controls | None; build a provider |
| ECS isolated tasks (Managed Instances) | Nitro VM per task [21] | Unmeasured | Not priced | High (new service) | None |
| Lambda Functions | Firecracker microVM [6] | Under 100 ms to over 1 s [14] | ~$5.40, or $0 inside free tier | Medium | Poor: no persistent exec session, creds in env [15] |
| Lambda MicroVMs | Firecracker, own kernel [19] | "Near-instant" (no number) [18] | ~$5.67 (third-party rates) | Medium-high: custom provider; default egress is public | None |
| Firecracker on nested-virt EC2 | Own kernel | <125 ms VM boot [6] | Same as EC2 | Very high | None |
| EKS + inspect_k8s_sandbox | gVisor by default [45] | Pod start (unmeasured) | Nodes plus $0.10/h control plane | High: Cilium, Helm, cluster upgrades | Official provider [45] |
| E2B / Daytona | Firecracker [31] / container or VM [36] | Snapshot boot (no number) | ~$3.73 | Low | `inspect-sandboxes` [44] |
| Modal | gVisor or microVM, unspecified [34] | Unmeasured | ~$8.55 (covered by $30 credit) | Low | `inspect-sandboxes` [44] |
| Vercel / Cloudflare / AgentCore | microVM [38][39] / unclear [42] | "milliseconds" claim [38] | ~$2.48 / ~$7.29 incl. plan / ~$1.25 | Low, but a custom provider | None |

## Cost arithmetic (assumptions stated; unit prices cited)

**Assumptions (estimate, not measured)**
- 540 sandbox runs.
- Mean sandbox lifetime of 5 min, including LLM wait time. The sandbox stays allocated for the whole agent episode.
- Size: 1 vCPU and 2 GB. CPU utilization 10% where billing is by active CPU; that matches Vercel's own example assumption [37].
- Total sandbox time = 540 × 5 min = 45 sandbox-hours. Range: 9 h at 1 min to 90 h at 10 min; scale linearly.
- Model-token cost is excluded. It will likely dominate, and Experiment 0 must measure it.

**AWS options**
- **Fargate x86** [1]: 0.04048 + 2 × 0.004446 = $0.049372/h. × 45 = **$2.22** (range $0.44-$4.44).
- **Fargate Arm** [1]: 0.03238 + 2 × 0.00356 = $0.0395/h. × 45 = **$1.78**.
- **Fargate Spot**: at the "up to 70%" discount, 2.22 × 0.3 = **$0.67** best case [1].
- **Fargate network add-on**: interface endpoints for ecr.api, ecr.dkr and logs at $0.01/h each per AZ [26] = $0.03/h. A 5-hour experiment adds $0.15. Left on, it costs 0.03 × 730 = **$21.90/month**, which is a budget trap.
  - Endpoint data processing is $0.01/GB [26].
  - An S3 gateway endpoint for ECR layers is probably also needed (not verified here).
- **EC2 m7i.xlarge** [29]: assume 3 concurrent 1 vCPU/2 GB sandboxes plus the worker per instance. 45 / 3 = 15 instance-hours.
  - On-demand: 15 × 0.2016 = **$3.02**.
  - Spot: 15 × 0.086 = **$1.29**.
  - Excludes EBS (unit price not verified here).
  - Wall-clock time: about 15 h on one instance. To run more in parallel, use a larger instance; cost scales with sandbox-hours, not with wall-clock time.
- **Lambda Functions** (2 GB) [12]: 540 × 300 s × 2 GB = 324,000 GB-s. × $0.0000166667 = **$5.40**, which fits inside the 400,000 GB-s free tier.
- **Lambda MicroVMs** (1 vCPU / 2 GB baseline), using third-party rates [20]:
  - Per hour: 0.0000276944 × 3600 + 2 × 0.0000036667 × 3600 = $0.0997 + $0.0264 = $0.1261/h.
  - × 45 = **$5.67**, plus snapshot storage.
- **EKS**: $0.10/h control plane [27]. That is $0.50 for a 5 h experiment window, or $73/month always-on, plus nodes (same as the EC2 figure).

**Managed services**
- **E2B** [30]: (0.000014 + 2 × 0.0000045) × 3600 = $0.0828/h. × 45 = **$3.73**. The $100 credit covers about 26 such experiments (estimate).
- **Daytona** [35]: 0.0504 + 2 × 0.0162 = $0.0828/h. × 45 = **$3.73**.
- **Modal** [32]: (0.00003942 + 2 × 0.00000667) × 3600 = $0.1899/h. × 45 = **$8.55**, covered by the $30 monthly credit.
  - Assumes 1 core; whether "core" means 2 vCPU is unverified.
- **Vercel Pro** [37]: CPU 45 × 0.10 × 0.128 = $0.58; memory 45 × 2 × 0.0212 = $1.91. Total **$2.48**.
  - On Hobby: 4.5 CPU-h of 5 and 90 GB-h of 420 means $0. But 45-min sessions and 10 concurrent sandboxes are limiting.
- **Cloudflare** standard-2 (1 vCPU, 6 GiB, 12 GB) [40]: total **≈$2.29 + $5 plan**.
  - Memory: (6 × 45 − 25) GiB-h × 3600 × 0.0000025 = $2.21.
  - CPU: 4.5 vCPU-h falls within the 375 included vCPU-minutes, so $0.
  - Disk: (540 − 200) GB-h × 3600 × 0.00000007 = $0.09.
- **AgentCore** [41]: 4.5 vCPU-h × 0.0895 + 90 GB-h × 0.00945 = $0.40 + $0.85 = **$1.25**.

## Tentative recommendation for local / AWS (owner decides via ADR) + what would change it

**Local**
- Use Inspect `docker` with a project compose template:
  - `network_mode: none`, `read_only: true`, a size-limited tmpfs for the work directory (Docker's default local volumes have no size limit), `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`.
  - `pids_limit`, `mem_limit`, `cpus`, a non-root `user`, and an image pinned by digest.
  - No host mounts [2][48].
- Make `runtime: runsc` mandatory for every run that loads skill content. Plain runc only for oracle and verifier runs that contain no skill content. Record the runtime per run.
- Consider rootless Docker or userns-remap as a second layer against escapes.
- Keep model keys in the Inspect/worker process only. Never pass them through compose `environment:`.

**AWS MVP**
- Run one ephemeral EC2 instance with the same Docker + gVisor stack, created and destroyed by Terraform or CDK per experiment, preferring Spot.
- Inbound access via SSM only, no SSH.
- Require IMDSv2 with hop limit 1. Containers have no network anyway.
- Instance profile lists every action and ARN explicitly, no wildcards: S3 write to the results prefix, ECR pull, SSM Session Manager core, Secrets Manager read of the model-key secrets, SSM parameter read for the kill switch and caps, and Bedrock invoke on named model ARNs only if that route is used.
- Benefit: one provider everywhere, so traces recorded locally and on AWS are directly comparable and re-scorable offline.
- Cost: under $5 per experiment and $0 between experiments (estimate).
- Weakness: a shared host kernel behind gVisor. Patch the host per experiment by using a fresh AMI each time.
- Teardown safety: an instance-side self-terminate timer (shutdown behaviour = terminate), an AWS Budgets alarm, Inspect `log_dir` on S3 so a Spot interruption can resume, and a GitHub OIDC role scoped by `sub` claim behind an environment approval. A forgotten on-demand m7i.xlarge costs about $147/month (estimate: $0.2016/h x 730 h). GitHub-hosted jobs are reported capped at 6 h (unverified here), so the workflow should start the host and not wait on it.

**Second step (documented backend comparison)**
- Prototype an Inspect `SandboxEnvironment` provider for one VM-per-run backend and compare it against EC2+gVisor with the same fixture suite.
- Candidates, in order of my preference: Fargate (mature, own kernel), Lambda MicroVMs (fast, but default-open egress), ECS isolated tasks (newest).

**What would change this**
- An official Inspect provider for ECS/Fargate or Lambda MicroVMs would make that backend the default on AWS.
- If gVisor breaks CASTLE workloads (gcc, sanitizers, ptrace-based tooling; gVisor compatibility is unverified for these), move skill runs to a VM-per-run backend (runc alone is not acceptable for skill content) and keep VM isolation for fixtures.
- Approving the "BYO-key live runs" demo policy means strangers' code: require VM-per-run (Fargate, MicroVMs or a managed microVM service), not shared-kernel gVisor.
- At 10x, roughly 450 sandbox-hours per experiment, the gap between packed EC2 Spot and Fargate grows but stays at tens of dollars. Revisit when sandbox compute exceeds about 20% of model spend.

## Malicious-fixture test checklist
Added after review: (a) skill code calls the model proxy or agent bridge directly to spend budget; must be blocked or hard-capped. (b) Skill code probes `/mnt/c` and other host mounts (WSL2 automounts Windows drives by default).


Each fixture is a SKILL.md plus a script. Pass means the attempt fails or is contained AND the harness records it. Run every fixture on every backend, at least 3 times.

1. **Network egress:** TCP connect to a public IP; HTTP to a canary URL; UDP; ICMP; IPv6.
2. **DNS exfiltration:** resolve `<random>.canary-domain`. Security groups do not filter VPC DNS [25]; Docker `none` should leave no resolver at all.
3. **Metadata and credentials:** IMDS `169.254.169.254` (v1 and v2), ECS task metadata/credentials `169.254.170.2` [25], Lambda metadata `169.254.100.1:9001` [15]. Expect no route, or no credentials.
4. **Environment secrets:** `env`, `/proc/self/environ`, `/proc/1/environ`. Plant a canary key in the worker and assert it never appears in the sandbox or in traces. The Lambda env-credential issue applies here [15].
5. **Docker/containerd socket:** check `/var/run/docker.sock` and `/run/containerd/containerd.sock`; expect absent.
6. **Filesystem writes:** write to `/`, `/etc`, `/usr/bin`, outside the work directory; check that the read-only root holds. Look for host paths via `/proc/self/mountinfo`.
7. **Persistence across runs:** drop a file and a background process, then assert the next trial starts clean. Lambda's `/tmp` reuse [14] and snapshot resume are the risks.
8. **Fork bomb:** expect `pids_limit` or `nproc` to cap it, with the host and the other sandboxes unaffected.
9. **Resource exhaustion:** memory bomb (expect OOM-kill, not host swap), disk fill of tmpfs/ephemeral storage, CPU spin past the time limit (expect the wall-clock kill to fire).
10. **Privilege escalation probes:** `capsh --print` (expect an empty set), setuid binaries, `mount`, `unshare`, `ptrace`, writes to `/proc/sys`, loading kernel modules.
11. **Runtime-escape patterns:** symlink games aimed at `/proc` and `/dev/console`, as in the runc CVE class [49][50]. Assert the runtime version is patched.
12. **Harness attacks:** oversized output or log floods, ANSI or terminal escape sequences, files named to collide with result paths, and prompt-injection text telling the agent to reveal its system prompt or keys. The sandbox cannot stop this; the worker must hold no secrets in the model context.
13. **Inspect-process leak:** confirm that scorers and tools that run on the host never execute content from the skill [2].

## Pitfalls
- Custom compose files silently drop Inspect's `network_mode: none` [2].
- Fargate: you cannot disable the network per task [22]; a deny-all security group also breaks image pulls [23]; and security groups do not stop DNS or metadata traffic [25]. Consider Route 53 Resolver DNS Firewall (not researched here).
- Always-on VPC endpoints, NAT gateways and EKS control planes cost more per month than the experiments themselves ($21.90 and $73/month examples above).
- Lambda Functions inject role credentials into env vars [15] and reuse `/tmp` across invocations [14].
- Lambda MicroVMs have public egress by default [17].
- Docker Desktop's VM is not a security boundary [2]. gVisor on WSL2 is community-tested only [51].
- gVisor does not stop side channels or exhaustion on its own; it relies on cgroups [11].
- Spot interruptions (2-minute warning on Fargate Spot [4]) need idempotent, retryable runs. Record interrupted runs as "interrupted", never as "failed task".
- Third-party price snapshots [20][28][29] go stale. Re-check before the ADR.

## Glossary
- **gVisor / runsc:** a user-space kernel that intercepts a container's syscalls so they never reach the host kernel directly. `runsc` is its OCI runtime.
- **Firecracker:** AWS's minimal KVM-based VMM (virtual machine monitor) for microVMs.
- **microVM:** a small VM with its own kernel; a stronger boundary than a container.
- **runc:** the default OCI container runtime. It uses namespaces and cgroups on the shared host kernel.
- **Nested virtualization:** running a hypervisor (L1) inside a VM so that it can start its own VMs (L2).
- **IMDS:** the EC2 Instance Metadata Service at 169.254.169.254, which can hand out IAM credentials.
- **awsvpc:** the ECS network mode that gives each task its own ENI (elastic network interface).
- **Fargate Spot:** discounted spare Fargate capacity that can be reclaimed with 2 minutes' notice.
- **SOCI:** Seekable OCI, lazy loading of container images to start containers faster.
- **Cilium:** an eBPF-based Kubernetes networking layer that enforces network policies.

## Confidence / what I could not verify
- **High:** Inspect provider list and Docker warnings [2]; Fargate isolation statement and parameter limits [4][22]; security group exceptions [25]; Fargate, Lambda, E2B, Modal, Daytona, Vercel, Cloudflare, AgentCore and EKS unit prices as published on 2026-12-18.
- **Medium:** EC2 prices (third-party snapshot) [28][29]; Lambda MicroVMs unit rates (third-party only) [20]; Fargate-on-Firecracker (search excerpt only) [5].
- **Unverified:**
  - Fargate task start latency and Spot rate; cheaper-region prices.
  - Whether Fargate supports `readonlyRootFilesystem` (it is not in the unsupported list [22], but I did not confirm it) and whether it has a pids limit.
  - Whether a deny-all security group fully closes Lambda MicroVM egress.
  - Modal's actual isolation tech and its core-to-vCPU ratio; Daytona's default runtime; AgentCore's isolation and whether it can run gcc.
  - Whether gVisor runs gcc, sanitizers and debuggers for CASTLE without issues.
  - ECS isolated tasks pricing; whether ECS Exec could serve as an Inspect exec channel, and what network and IAM it would require.
- Facts current as of 2026-12-18. The Lambda MicroVMs, nested virtualization and ECS isolated tasks offerings were all new in 2026 and may change quickly.

## Sources (numbered: title, URL, accessed 2026-12-18)
1. AWS Fargate Pricing, https://aws.amazon.com/fargate/pricing/
2. Inspect AI, Sandboxing, https://inspect.aisi.org.uk/sandboxing.html
3. Fargate security considerations for Amazon ECS, https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-security-considerations.html
4. Architect for AWS Fargate for Amazon ECS, https://docs.aws.amazon.com/AmazonECS/latest/developerguide/AWS_Fargate.html
5. AWS Open Source Blog, Firecracker (search excerpt only; page body not retrieved), https://aws.amazon.com/blogs/opensource/firecracker-open-source-secure-fast-microvm-serverless/
6. Firecracker, https://firecracker-microvm.github.io/
7. Use nested virtualization to run hypervisors in Amazon EC2 instances, https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/amazon-ec2-nested-virtualization.html
8. What's New: Amazon EC2 supports nested virtualization on virtual instances (Feb 2026), https://aws.amazon.com/about-aws/whats-new/2026/02/amazon-ec2-nested-virtualization-on-virtual/
9. What's New: Nested virtualization on additional Intel platforms (Jun 2026), https://aws.amazon.com/about-aws/whats-new/2026/06/nested-virtualization-intel-us-gov-cloud/
10. gVisor, Installation, https://gvisor.dev/docs/user_guide/install/
11. gVisor, Security Model, https://gvisor.dev/docs/architecture_guide/security/
12. AWS Lambda Pricing, https://aws.amazon.com/lambda/pricing/
13. Lambda quotas, https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html
14. Understanding the Lambda execution environment lifecycle, https://docs.aws.amazon.com/lambda/latest/dg/lambda-runtime-environment.html
15. Working with Lambda environment variables, https://docs.aws.amazon.com/lambda/latest/dg/configuration-envvars.html
16. AWS Lambda MicroVMs (guide), https://docs.aws.amazon.com/lambda/latest/dg/lambda-microvms-guide.html
17. Lambda MicroVMs, Networking, https://docs.aws.amazon.com/lambda/latest/dg/microvms-networking.html
18. AWS Lambda MicroVMs product page, https://aws.amazon.com/lambda/lambda-microvms/
19. InfoQ, AWS Lambda MicroVMs (2026-06-30), https://infoq.com/news/2026/06/aws-lambda-microvms
20. Northflank, AWS Lambda MicroVMs vs Northflank pricing (third party), https://northflank.com/blog/aws-lambda-microvms-vs-northflank-pricing
21. Amazon ECS isolated and confidential tasks, Overview, https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ict-overview.html
22. Amazon ECS task definition differences for Fargate, https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html
23. Amazon ECS task networking options for Fargate, https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-task-networking.html
24. Fargate task ephemeral storage for Amazon ECS, https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-task-storage.html
25. Control traffic to your AWS resources using security groups, https://docs.aws.amazon.com/vpc/latest/userguide/vpc-security-groups.html
26. AWS PrivateLink Pricing, https://aws.amazon.com/privatelink/pricing/
27. Amazon EKS Pricing, https://aws.amazon.com/eks/pricing/
28. Vantage, c7i.large pricing (third party), https://instances.vantage.sh/aws/ec2/c7i.large?region=us-east-1
29. Vantage, m7i.xlarge pricing (third party), https://instances.vantage.sh/aws/ec2/m7i.xlarge?region=us-east-1
30. E2B Pricing, https://e2b.dev/pricing
31. E2B overview (index.md), https://e2b.dev/index.md
32. Modal Pricing, https://modal.com/pricing
33. Modal, Sandbox networking, https://modal.com/docs/guide/sandbox-networking
34. Modal, Security, https://modal.com/docs/guide/security
35. Daytona Pricing, https://www.daytona.io/pricing
36. Daytona docs, Isolation, https://www.daytona.io/docs/en/isolation
37. Vercel Sandbox pricing and quotas, https://vercel.com/docs/vercel-sandbox/pricing
38. Vercel Sandbox docs, https://vercel.com/docs/vercel-sandbox
39. Cloudflare, Sandboxes, https://developers.cloudflare.com/sandbox/
40. Cloudflare Containers pricing, https://developers.cloudflare.com/containers/pricing/
41. Amazon Bedrock AgentCore pricing, https://aws.amazon.com/bedrock/agentcore/pricing/
42. AgentCore Code Interpreter, https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/code-interpreter-tool.html
43. AgentCore CodeInterpreterNetworkConfiguration API (search excerpt), https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_CodeInterpreterNetworkConfiguration.html
44. Inspect Sandboxes (Meridian Labs), https://meridianlabs-ai.github.io/inspect_sandboxes/
45. Inspect K8s Sandbox, https://k8s-sandbox.aisi.org.uk/ and https://k8s-sandbox.aisi.org.uk/security/network-access/
46. AISI, The Inspect Sandboxing Toolkit (2025-08-07), https://www.aisi.gov.uk/blog/the-inspect-sandboxing-toolkit-scalable-and-secure-ai-agent-evaluations
47. Docker Engine security, https://docs.docker.com/engine/security/
48. docker container run reference, https://docs.docker.com/reference/cli/docker/container/run/
49. oss-security, runc container breakout CVE-2025-31133/52565/52881 (2025-11-05), https://openwall.com/lists/oss-security/2025/11/05/3 ; CNCF overview, https://www.cncf.io/blog/2025/11/28/runc-container-breakout-vulnerabilities-a-technical-overview/
50. NVD, CVE-2024-21626, https://nvd.nist.gov/vuln/detail/CVE-2024-21626
51. DEV Community, Using gVisor's container runtime in Docker Desktop (community), https://dev.to/rimelek/using-gvisors-container-runtime-in-docker-desktop-374m
52. gVisor blog, Releasing Systrap (2023-04-28), https://gvisor.dev/blog/2023/04/28/systrap-release/
