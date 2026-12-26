# Incidents and drills

One file per real incident or fault drill (CLAUDE.md §7, ADR 0015 2.4). Real incidents get a short postmortem;
drills get a drill record. Both use the template below. Keep each one short and factual: what happened, what was
seen, what changes. Negative results stay in, written plainly.

- Real incidents: `YYYY-MM-DD-short-name.md`.
- Drills: `scripts/fault_drill.py` writes `<run id>.json` (the machine record; never edited by hand) and
  `<run id>.md` (its summary), the run ID being `fault-drill-YYYYMMDD-HHMMSS` in UTC. The postmortem sections are added by hand under the summary, below
  the `---` line. How to run a drill: `docs/runbooks/fault-drill.md`.
- Each record also gets a short entry in `docs/reliability-log.md`.
- Every number in a record comes from the run it names. A drill's latencies are measurements of one run on the
  dev machine, not service levels.
- No secrets, document contents or personal data in any record: IDs, states, error classes and timings only.

## Template

```markdown
# <Title> (<incident | drill>, YYYY-MM-DD)

- Run or incident ID: <run id, or none>
- Status: <open | resolved | drill recorded>
- Impact: <what users or documents saw; "none: scratch database" for a drill>

## What happened
<Timeline in UTC, one line per event: what was injected or broke, what the system did.>

## What we saw
<Observed states (positions, stage statuses, stage runs, dead letters), API behaviour, timings. Quote the record.>

## Against the expectation
<Each expectation (ADR section) and whether it held. Pass or fail, no softening.>

## Root cause
<Incidents: the cause, found by reproducing it, not guessed. Drills: why any check failed.>

## Follow-ups
<Changes to make, each with an owner section or a row number in docs/review-followups.md.>
```
