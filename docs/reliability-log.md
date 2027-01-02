# Reliability log

One entry per real incident, fault drill or failed reliability run, newest first. An entry is a summary: the
details live in the record it names (`docs/incidents/`, `docs/runs/`), and every number comes from that record and
its row in the results registry (`docs/PROJECT.md` §12). Failures and partial runs stay in, written plainly.
Runbooks: `docs/runbooks/README.md`. Runbook drills (roadmap 7.4: key and secret rotation, a dead-letter retry,
clearing a live provider pause, a restore) are recorded by `scripts/runbook_drill.py` as
`docs/runs/runbook-drill-*.json` (`docs/runbooks/runbook-drill.md`) and get an entry here like a fault drill.

## Format

```markdown
### YYYY-MM-DD: <short title> (<incident | drill | failed run>)
- Record: <run ID or incident file>
- Impact: <who or what was affected; "none: scratch database" for a drill>
- Detection: <how it was noticed: a drill check, a test, a log line, a person>
- Fix: <what changed, or "none needed">
- Follow-ups: <rows in docs/review-followups.md, or "none">
```

Real incidents so far: none recorded. `docs/incidents/` holds drill records only.

## Entries

### 2026-12-28: runbook drill, 6 of 6 passed, clean commit (drill)
- Record: `runbook-drill-20261228-155604-543-f183` (`docs/runs/runbook-drill-20261228-155604-543-f183.json`)
- Impact: none: scratch database `intake_drill_runbook` and a restore copy, both dropped; the run tenant's own store
  objects removed (uploads 8, artefacts 24, 0 left). Code under test: `6c55695`, clean tree.
- Detection: each step's checks passed: API key rotation (both keys work during the switch, the old one refused
  after revoke), webhook secret rotation (signed with old, then both during the overlap, then new), a dead letter at
  deliver retried to delivered, a live provider pause cleared by the runbook's UPDATE (readiness back to `ok`), a
  dump restored into a new database (same revision; the database ACL needed the runbook's `REVOKE TEMPORARY`,
  found by the trial run and fixed in wave 15), no key or secret in any of 8 process logs.
- Fix: none needed.
- Follow-ups: 550 (not drilled: the rotations that restart shared services, replacing the live database, reprocess,
  a real provider or a quota pause, the web UI's buttons; listed in the record's `not_covered`).

### 2026-12-29: fault drill, 11 of 11 passed, clean commit (drill)
- Record: `fault-drill-20261229-131242` (`docs/incidents/fault-drill-20261229-131242.md`)
- Impact: none: scratch database dropped, synthetic receipts, the run's store objects removed (uploads 21,
  artefacts 63, 0 left). Code under test: `7a016e5`, clean tree, run from a separate worktree; the parse-driver
  image's revision label matches the commit.
- Detection: drill checks; all 11 passed. API reads: 0 of 23,681 not answered. In `long-outage` with free probes off
  (ADR 0015 as accepted) the probing document went `dead` 304.8 s after upload, the expected behaviour; with free
  probes at 3 (proposed, off by default) the same outage ended delivered with no operator retry.
- Fix: none needed.
- Follow-ups: 84 (a real Ollama stopped over Tailscale and a real 429 still not drilled), 93 (the provider half
  waits on 118's decision), 118 (the decision).

### 2026-12-29: fault drill, 11 of 11 passed, tree dirty by untracked files only (drill)
- Record: `fault-drill-20261229-111835` (`docs/incidents/fault-drill-20261229-111835.md`)
- Impact: none: scratch database, synthetic receipts. Code under test: `28b96cd` with no tracked change; the record
  is marked dirty because an unrelated folder (66 untracked files) appeared in the checkout during the run, so it
  does not count as a clean-commit drill.
- Detection: drill checks; all passed, including the five new faults (peer unreachable, long outage, quota 429,
  bulkhead at its default, queue-age alert) and `subtotal-receipt` reaching `delivered` under `receipt-rules-v8`.
  API reads: 0 not answered in every phase.
- Fix: none needed.
- Follow-ups: 84 (real Ollama and a real 429 still not drilled); a clean re-run from a separate worktree.

### 2026-12-27: fault drill, 5 of 5 passed, clean commit (drill)
- Record: `fault-drill-20261227-084148` (`docs/incidents/fault-drill-20261227-084148.md`)
- Impact: none: scratch database `intake_drill`, synthetic receipts. Code under test: `7b91c41`, clean tree (the
  first clean-commit drill; it includes wave 8's slot leases, spend holds and probe leases).
- Detection: drill checks; all passed. Worker killed: delivered 155.1 s after the kill. Provider down: paused
  25.2 s after upload, delivered 76.2 s after the restore, no operator retry. API reads: 0 not answered.
- Fix: none needed.
- Follow-ups: 84 (still open: real Ollama, a 429 or quota pause, the queue-age alert, the bulkhead at its default).

### 2026-12-25: fault drill, 5 of 5 passed (drill)
- Record: `fault-drill-20261225-062043` (`docs/incidents/fault-drill-20261225-062043.md`)
- Impact: none: scratch database `intake_drill_x2`, 9 synthetic receipts. Code under test: `50856ee` plus
  uncommitted edits from parallel tracks (listed in the record).
- Detection: drill checks; all passed. Provider down: the provider pause started after 3 failures, and the
  document was delivered 91.3 s after the provider came back, with no operator retry. Worker killed: delivered
  173.1 s after the kill. API reads: 0 not answered in every phase.
- Fix: none needed.
- Follow-ups: 84 (still open: real Ollama, a 429 or quota pause, the queue-age alert, the bulkhead at its
  default), 93, 118.

### 2026-12-25: fault drill failed, 3 of 5 (drill)
- Record: `fault-drill-20261225-060606` (`docs/incidents/fault-drill-20261225-060606.md`)
- Impact: none: scratch database `intake_drill_x2`, 9 synthetic receipts.
- Detection: two drill checks failed. provider-down expected `dead` after 5 attempts and an operator retry, but the
  provider pause deferred the document (the retry got 409) and it recovered on its own, on its fifth and last
  attempt. held-replies expected 5 calls held at once, but the per-provider bulkhead's default let 1 through.
- Fix: the drill script, not the pipeline: its checks predated the ADR 0015 §2.3 mechanisms built in `0ee91d1`.
  provider-down now checks the pause; held-replies raises the bulkhead to the worker's concurrency. Re-run above.
- Follow-ups: 118 (a failed probe uses one of the probing document's attempts).

### 2026-12-24: fault drill, 5 of 5 passed (drill)
- Record: `fault-drill-20261224-203321` (`docs/incidents/fault-drill-20261224-203321.md`)
- Impact: none: scratch database `intake_drill`, 9 synthetic receipts. Code under test: `c66bf61`, tree dirty.
- Detection: drill checks; all passed. A provider down for about a minute sent its document `dead` 58.2 s after
  upload (before the provider pause was built); worker killed: delivered 182.5 s after the kill.
- Fix: none needed.
- Follow-ups: 84, 93 (retry windows: about a minute of outage needs an operator retry per document).

### 2026-12-24: parse soak could not parse (failed run)
- Record: `parse-soak-20261224-090005` (`docs/runs/parse-soak-20261224-090005.json`)
- Impact: the soak measured nothing: 0 of 1 documents parsed. Local only.
- Detection: the run itself; the parse-driver worker never connected (`fe_sendauth: no password supplied`).
- Fix: the parse-driver image predated the Postgres password change; rebuilt it, and the password runbook
  (`docs/runbooks/local-db-auth.md`) now says `--build`. `tests/test_parse_sandbox.py` now also fails on a stale
  parse-driver image (`test_the_driver_runs_the_current_source`).
- Follow-ups: none.
