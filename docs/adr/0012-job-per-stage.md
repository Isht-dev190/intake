# 0012 One job per pipeline stage, with a document state machine

Status: accepted (2026-12-21). Amended the same day after review: position and stage status are separate states, with
reprocessing, screen labels, and per-provider extract queues if needed. Later round: a document generation guards
against superseded jobs, and duplicates end as logged successes.

## Context
- **Stages:** parse, extract, validate and route, deliver.
- **Failure profiles differ:**
  - parsing is CPU-bound and runs in the sandbox (ADR 0010);
  - extraction calls a model that can be slow or down (ADR 0004);
  - delivery calls outside endpoints.
- **Prior art** (`docs/research/2026-12-19-intake-architecture-options.md` §2):
  - Paperless-ngx runs fixed consumption steps;
  - docling-serve is an async submit-and-poll service;
  - bulkheads and per-stage retries come from AWS and Microsoft guidance.

## Options
1. **Do nothing / simplest:** one job per document runs every stage. A model timeout redoes the parse, and one slow
   stage blocks the rest.
2. **One job per stage:** each stage stores an immutable artefact and enqueues the next stage.
3. One job per document with checkpoints, skipping stages whose artefact exists. Resumable, but no per-stage pools.
4. A separate service per stage (docling-serve, Hatchet).
5. A declarative workflow graph (DAG).

## Decision
Option 2:
- **State machine, in two parts:**
  - **Position:** `received → parsed → extracted → validated → needs_review | accepted → delivered`, plus `rejected`.
    A reviewer's approval moves `needs_review` to `accepted`; a rejection, with a reason, moves it to `rejected`, which
    is never delivered.
  - **Stage status:** `ok`, `retrying` (the last attempt failed and a retry is scheduled) or `dead` (all attempts used,
    or a permanent error; ADR 0015), plus `failed_stage`, naming the stage that is retrying or dead. The position never
    changes on failure, so a retry or the sweeper knows exactly which stage to run.
  - **Reprocess:** an operator sends a document back to `received` (re-parse) or `parsed` (re-extract), which creates
    new artefacts and increments the document's generation.
  - **Transitions** are explicit SQL updates guarded by the expected current state (ADR 0009), listed in one
    transition table.
  - **Generation:** every reprocess increments the document's `generation`. Jobs carry it in their arguments and in
    their idempotency key, and every guarded update, for success or for failure, matches on
    `position = :expected AND generation = :generation`. When an update changes 0 rows, the job re-reads the document:
    - a newer generation: the job was superseded by a reprocess. It ends as a logged success and changes nothing, even
      if it was about to record `retrying` or `dead`;
    - the same generation, with the position already past the expected one: a duplicate (a sweeper re-enqueue or a
      slow first job). It ends as a logged success;
    - anything else, including a document the job can't see at all, raises an error instead of passing silently. That
      also catches a missing tenant setting.
    - "The artefact already exists" means the artefact insert hit its unique constraint, not a read that could see the
      job's own insert.
    - Tests: a re-parse that finishes before the old extract returns (the old result must not be stored); a superseded
      job that uses up its attempts (the document must not show Failed); a duplicate; a missing tenant.
  - A job whose tenant and document don't match (ADR 0017) is a job-level failure: the document is invisible to it,
    so no document state changes. It is logged and raised in Sentry.
- **Labels on screen** (one word per concept; the S4.2 status set follows this table). Procrastinate's own `failed`
  job status is final and corresponds to our `dead`. A stage status other than `ok` takes precedence: a `parsed`
  document that is retrying shows "Retrying".

  | State | Label |
  |---|---|
  | `received` | Received |
  | `parsed`, `extracted`, `validated` (work in progress) | Processing |
  | `needs_review` | Needs review |
  | `accepted` | Accepted |
  | `rejected` | Rejected |
  | `delivered` | Delivered |
  | stage status `retrying` | Retrying |
  | stage status `dead` | Failed |

- **Artefacts are immutable.** A stage writes a new artefact, versioned by parser, model, prompt hash and schema
  version, and never overwrites. Reprocessing creates new extraction runs that can be compared in the eval harness.
- **Bulkheads:** each stage has its own Procrastinate queue and worker pool (ADR 0011). Extract concurrency is sized
  to the GPU machine. If Procrastinate can't postpone a job without using an attempt (checked in 1.3), extract gets one
  queue per provider, so pausing one provider doesn't stall the other (ADR 0015).
- **Handoff:** the next stage is enqueued in the same transaction as the artefact write where Procrastinate allows it.
  Otherwise the sweeper fallback in ADR 0011 applies.

## Consequences
- **Easier:**
  - Only the failed stage is retried.
  - Per-stage metrics show where time goes.
  - A bad prompt is rolled back by re-enqueueing extract jobs only, reusing the parse artefacts.
- **Harder:** more rows and states, and illegal transitions must be prevented and tested.
- **Regret risk in 12 months:** the state machine grows special cases. Mitigation: one transition table, with tests
  for every allowed and forbidden transition.

## Cost
$0 at 1x and 10x. There are more queue rows per document (one per stage), and finished-job cleanup keeps the table
bounded (ADR 0011). 100x needs a deployed backend, which is not costed here.

## Revisit when
- A stage needs fan-out, such as one email producing many documents, that the linear machine can't express.
- The p95 time to fetch the next job exceeds 100 ms (measured; a planning threshold).
