# Runbook: Ollama on the GPU machine, reached over Tailscale (ADR 0004; follow-up 88)

ADR 0004: eval batches run on Ollama on a separate Windows machine with an NVIDIA GPU, reached from the
development laptop over Tailscale. Ollama has no authentication: anyone who reaches its port can use the GPU and
pull, copy or delete models. Three layers keep the port to the laptop only, and a recorded probe checks them:

1. Ollama listens on the GPU machine's Tailscale IPv4 address only (`OLLAMA_HOST`), never `0.0.0.0`, never
   port-forwarded.
2. The tailnet policy (`infra/tailscale/policy.hujson`, tags only) allows exactly `tag:dev` to `tag:gpu` on TCP
   11434, and nothing else.
3. A Windows Firewall rule allows TCP 11434 on the Tailscale interface only.

Code: `apps/api/src/intake_api/providers.py` (`OllamaProvider`, `ProviderSettings`), `scripts/probe_ollama.py`.
Steps 1 to 9 are done by the maintainer on the GPU machine and in the Tailscale admin console; 10 to 13 on the
laptop. Never put the Tailscale address in the repo, a chat with the assistant, an issue, a log or a screenshot:
the policy and the probe's record do without it.

## On the GPU machine (Windows)

1. **NVIDIA driver.** Install NVIDIA's current driver for the card. Check in PowerShell: `nvidia-smi` lists the GPU
   and a driver version.
2. **Tailscale.** Install the Windows client (tailscale.com/download) and sign in with the same Tailscale account as
   the laptop. `tailscale status` lists both machines; `tailscale ip -4` prints this machine's address (keep it to
   yourself). Before the tailnet's first use, read Tailscale's Terms of Service: ADR 0004 records that this use
   counts as "non-commercial" under Tailscale Personal only as our reading. Record the date read, and whether the
   reading holds, in ADR 0004 (or stop and use the same-LAN fallback ADR 0004 names).
3. **Ollama.** Install the Windows app (ollama.com/download); it runs in the notification area and starts at
   sign-in. Pull and load the model, then check where it runs:

   ```powershell
   ollama pull qwen3.5:9b
   ollama run qwen3.5:9b "Reply with one word."
   ollama ps
   ```

   The `PROCESSOR` column must read `100% GPU`. A CPU/GPU split means the model does not fit in GPU memory: stop and
   choose another model or quantisation with the lead (it changes the eval configuration). Never use a `latest`
   tag: the extract worker refuses an untagged or `latest` model (`providers._pinned`).
4. **Bind to the Tailscale address.** Quit Ollama (right-click its icon > Quit), then set `OLLAMA_HOST` as a *user*
   environment variable and start Ollama again from the Start menu:

   ```powershell
   $ip = (tailscale ip -4 | Select-Object -First 1).Trim()
   [Environment]::SetEnvironmentVariable("OLLAMA_HOST", "${ip}:11434", "User")
   Remove-Variable ip
   ```

   Ollama starts at sign-in, and Tailscale may not have brought its address up by then: Ollama then cannot listen
   on it. After a reboot, or whenever the laptop's probe cannot connect, do step 5; if nothing listens, quit and
   start Ollama again. The address stays the same unless the machine is removed from the tailnet; if it changes,
   repeat this step and step 11.
5. **Check the bind** (manual check `listener_tailscale_ip_only`):

   ```powershell
   Get-NetTCPConnection -LocalPort 11434 -State Listen | Select-Object LocalAddress, OwningProcess
   ```

   Exactly one line, whose `LocalAddress` is the Tailscale address. `0.0.0.0`, `::`, `127.0.0.1` or a LAN address
   is a failure: fix step 4 first.
6. **Firewall rule** (manual check `firewall_tailscale_interface_only`). Find the Tailscale adapter's name, then, in
   an administrator PowerShell, add the rule (use the adapter's name if it is not `Tailscale`):

   ```powershell
   Get-NetAdapter | Where-Object InterfaceDescription -like "*Tailscale*" | Select-Object Name
   New-NetFirewallRule -DisplayName "Intake Ollama (Tailscale only)" -Direction Inbound -Action Allow `
     -Protocol TCP -LocalPort 11434 -InterfaceAlias "Tailscale" -RemoteAddress 100.64.0.0/10 -Profile Any
   ```

   **Warning: the Windows firewall prompt.** The first time Ollama listens on a non-loopback address, Windows may
   ask whether to allow it on networks. *Cancelling* that prompt creates an inbound **block** rule for
   `ollama.exe`, and in Windows Firewall a block rule wins over every allow rule: the rule above then has no effect
   and the laptop's probe times out. *Allowing* it creates a broad allow rule for `ollama.exe` on every port of that
   network profile, wider than the rule above. Either way, list what Windows made and remove it once you have read
   the list, so that the rule above is the only one:

   ```powershell
   Get-NetFirewallApplicationFilter | Where-Object Program -like "*ollama*" | Get-NetFirewallRule |
     Select-Object Name, DisplayName, Direction, Action, Enabled
   Get-NetFirewallPortFilter | Where-Object { $_.Protocol -eq "TCP" -and $_.LocalPort -eq "11434" } |
     Get-NetFirewallRule |
     Select-Object Name, DisplayName, Direction, Action, Enabled
   # After reading the first list: remove those rules (they are Windows' own, not this runbook's).
   Get-NetFirewallApplicationFilter | Where-Object Program -like "*ollama*" | Get-NetFirewallRule |
     Remove-NetFirewallRule
   ```

   The second list must show only `Intake Ollama (Tailscale only)`, enabled, action Allow.
7. **Paste the tailnet policy (bootstrap: set by hand in a console, CLAUDE.md §5).** In the Tailscale admin console,
   Access controls, replace the whole policy with `infra/tailscale/policy.hujson` at the current commit and save.
   The console runs the file's `tests` block on save and refuses a policy that fails one. This replaces Tailscale's
   default allow-all: from then on the only traffic allowed in the tailnet is `tag:dev` to `tag:gpu` on TCP 11434
   (no SSH, no Taildrop between your own devices); that is intended. Paste before step 8: a tag can only be given
   once the policy names its owner. The console is the live state and the repo file is its source: re-paste in the
   same PR whenever the file changes, and say so in the PR (manual check `console_policy_matches_repo`). Tailscale's
   GitOps action would make this code, but it needs a Tailscale API key in GitHub secrets: not adopted while the
   policy changes this rarely.
8. **Tag the two machines** (manual check `devices_tagged`). Admin console, Machines: on the GPU machine, Edit ACL
   tags, `tag:gpu` only; on the laptop, `tag:dev` only. No other device gets either tag. A tagged machine belongs to
   its tag, not to your user; check the key-expiry setting the machine page shows, so the tailnet does not drop it
   in the middle of a batch. Keep at least one other device (a phone) in the tailnet untagged, for step 9.
9. **Probe the closed paths** (manual checks `outside_tailnet_refused`, `untagged_tailnet_device_refused`). Each
   must fail to connect:
   - from a device on the GPU machine's LAN with Tailscale off: `Test-NetConnection <LAN address> -Port 11434`
     shows `TcpTestSucceeded : False` (or `nc -vz -w 5 <LAN address> 11434` fails);
   - from the untagged tailnet device with Tailscale on: `http://<Tailscale address>:11434/api/version` in its
     browser does not load (or `Test-NetConnection` as above fails).

   Keep the answers for step 12; the addresses stay on those devices.

Keep the GPU machine awake during batches (Settings > System > Power: sleep "Never" while plugged in; ADR 0004
Consequences).

## On the development laptop

10. **Tailscale.** Installed, signed in to the same account, tagged `tag:dev` (step 8).
11. **Where the URL goes.** The extract worker reads its model-provider settings from `INTAKE_*` environment
    variables or, one file per setting, from its credentials folder `infra/local/credentials/extract/`
    (`providers.load_provider_settings` through `settings.secrets_dir_for("extract")`: `INTAKE_CREDENTIALS_DIR` when
    set, else this folder in a repo checkout; a variable wins over a file). The folder is gitignored. Create two files there by hand, each holding
    one line:
    - `intake_ollama_url`: `http://<the GPU machine's Tailscale IPv4>:11434` (no path, no trailing slash);
    - `intake_ollama_model`: `qwen3.5:9b`.

    The worker refuses to start on any other kind of URL (follow-up 218, `providers.ollama_url_problem`, the rule the
    eval applies): a Tailscale IPv4 address (100.64.0.0/10) or loopback, as `http(s)://address[:port]`. A LAN or public
    address, a MagicDNS name or Tailscale's IPv6 address is refused, and the error names the setting, never the value.

    The assistant never reads `infra/local/`; don't paste the address into a chat with it.
12. **Probe and record** (from `apps/api`, on a clean commit, with the GPU machine awake):

    ```powershell
    uv run --no-sync python ../../scripts/probe_ollama.py --manual --generate
    ```

    It reads the same two files, makes only time-bounded calls (`/api/version`, `/api/tags`, `/api/ps`, and with
    `--generate` one generation of at most 1 token), asks the six manual questions of steps 5 to 9 (yes, no or skip),
    and writes `docs/runs/ollama-probe-<ts>-<hex>.json`. Neither the record nor the output holds the address. Exit
    0 is pass, 1 a failed check, 2 refused (nothing sent: the URL is not a literal 100.64.0.0/10 address, or the
    model is unpinned), 3 incomplete (a question skipped, no `--manual`, or the generation or GPU offload not checked:
    without `--generate` the record is never a pass; the summary line names what was not checked). Commit the record; the lead adds its run
    ID to the results registry. Follow-up 88 closes with a record whose `overall` is `pass` on a clean commit.
13. **Pin the model digest.** The model ID is pinned by its tag (`INTAKE_OLLAMA_MODEL`), but a tag moves when it is
    re-pulled, so the digest is pinned by record: the first passing probe records it (`checks[]`, `model_present`,
    `model_digest`, 64 hex without a `sha256:` prefix: the form `/api/tags` gives, the eval records as
    `model_digest_requested` and `extraction_runs.model_digest` stores). Every later probe passes it back and fails if
    it has changed:

    ```powershell
    uv run --no-sync python ../../scripts/probe_ollama.py --expect-digest <digest from that record>
    ```

    Every Ollama extraction also records the digest it was served (`extraction_runs.model_digest`,
    `OllamaProvider._digest`), so a run on other weights is visible. Don't `ollama pull` the tag between eval batches;
    if you must, probe again and treat runs before and after as different configurations.

## When the probe fails

| Check | Result | Most likely |
|---|---|---|
| refused | exit 2 | the URL file is not `http://100.x.y.z:11434`, or the model has no tag |
| `api_version` | `timed out` | a firewall block rule (step 6), the GPU machine asleep, a machine not tagged (step 8), or Ollama not listening (step 5) |
| `api_version` | `connection refused` | Ollama listening on another address (step 5) |
| `model_present` | fail | the model is not pulled on the GPU machine (step 3) |
| `digest_pinned` | fail | the tag was re-pulled (step 13) |
| `gpu_offload` | fail | the model is not wholly in GPU memory (step 3) |

## Monthly check

Ollama is updated in the monthly tripwire check (ADR 0004, PROJECT.md §7). After an update, Windows may show the
firewall prompt again: redo step 6's lists, then run step 12 (the record carries the new Ollama version).
