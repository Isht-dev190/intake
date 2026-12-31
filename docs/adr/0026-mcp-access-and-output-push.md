# 0026 MCP access to Intake's data and pushing a delivered output on request

Status: proposed (2026-12-31; built in 6.6, waiting for the maintainer's decision). Nothing has been run against a
real MCP client yet: the tools were tested in-process with the SDK's own client and once over stdio against no API.

## Context
- **The maintainer's requirement (2026-12-31):** "Intake does its job as it is, gets the output, but that output can
  also be pushed out to Drive/Sheets or other services", plus MCP (Model Context Protocol) access to Intake's data,
  so an assistant such as Claude Desktop or Claude Code can read what Intake holds and send a finished result on.
- **What exists:** the REST API with per-tenant API keys (ADR 0019) and RLS (ADR 0017); the deliver stage, which
  sends an accepted document to every enabled webhook endpoint (ADR 0018) and writes its Sheets outbox row (ADR
  0025). Both run once, when the document is accepted: an endpoint or a sheet added later never gets the documents
  delivered before it. A delivery that fails for good makes the deliver stage `dead` and leaves the document at
  `accepted`; its recovery is a manual retry of that stage.
- **CLAUDE.md §8:** documents and everything extracted from them are untrusted data, never instructions; each
  credential lives only where it is used (webhook secrets and Sheets tokens in the deliver service); least privilege.
  §5: third-party calls run through the durable queue with retries, idempotency keys and dead letters.
- **The scope set by the maintainer:** reads over MCP, and one write: pushing a finished document's output to a
  destination. No upload, approve, reject, retry or reprocess over MCP.
- **MCP:** the official Python SDK (`mcp` on PyPI, MIT licence; 2.4.1 locked) serves tools over stdio or HTTP. A
  stdio server is a process the MCP client starts on the person's machine, with the environment the client gives it.
- **Confidence / what I could not verify:** how each MCP client shows tool annotations (`readOnlyHint`,
  `destructiveHint`) and the server's instructions to its model, and whether it asks the person before a call: the
  annotations are hints by the protocol's own definition, so the server relies on none of them.

## Options
Access:
- **A1 no MCP (simplest):** the REST API and its OpenAPI document are already there; an assistant with an HTTP tool
  or a generated client can call them. Nothing to build, but every client wires its own calls, nothing marks document
  text as untrusted on the way to the model, and the key ends up in whatever tool the person configures.
- **A2 a thin stdio MCP server that is a client of the REST API:** a separate process (`intake-mcp`) holding one API
  key and the API's URL. Tenancy, RLS, rate limits and the write rules stay in the API; the server adds the tool
  shapes and the untrusted-data labelling. One more process and one dependency, run by the person, not deployed.
- **A3 MCP mounted inside the API over Streamable HTTP:** no separate process, but the API gains a second protocol
  surface and its own auth path (MCP's OAuth or a bearer check), a session manager, and a dependency in the service
  image; any bug in it runs with the API's database role.
- **A4 Intake as an MCP client of other services:** Intake would call a Drive or Sheets MCP server to push. This
  turns the requirement around (the push target is chosen by a third-party server) and puts a model-facing protocol
  in the delivery path, where the deliver service's own signed, SSRF-checked sender already exists.

The push:
- **P1 none:** destinations get only what they got at delivery.
- **P2 a push route that queues a request, handed to the existing outbox by the deliver service:** the API writes a
  request row and its job; the deliver worker builds the body or cells from the accepted result itself, writes or
  reuses the one outbox row of that document generation and destination, and sends it with the deliver stage's
  sender and retry policy (Sheets rows go out through the Sheets exporter). The API holds no new credential.
- **P3 the API sends it directly:** simplest to read, but the API would need the webhook secrets and Sheets tokens,
  which §8 keeps in the deliver service, and the send would not be behind the durable queue.

## Decision
A2 and P2.

- **`intake-mcp`** (`apps/api/src/intake_api/mcp_server.py`, the optional `mcp` extra, so the service images don't
  carry it): stdio only. Settings `INTAKE_MCP_API_URL` (https, or plain http only to loopback), and the key from
  `INTAKE_MCP_API_KEY` or a file `INTAKE_MCP_API_KEY_FILE` names; never an argument. It sends the key only as the
  `Authorization` header to that URL, follows no redirect and takes no proxy from the environment; no tool output,
  error or log line contains it. It has no database, object-store or OAuth credential.
- **Tools.** Reads: `list_documents` (position, stage status and source filters; keyset cursor), `get_document`
  (status, timeline from `GET /runs/stages?document_id=`, extraction provenance, validation decision, deliveries,
  pushes; the extracted fields and verdict), `get_parsed_text` (the visible text `GET /documents/{id}/layout`
  serves, so hidden text never reaches the model), `get_page_image` (the parser's PNG of a page, at most 5 MiB),
  `list_review_tasks`, `list_eval_results`, `list_destinations`. Write: `push_document`. The uploaded original is not
  served: the API's object-store identity may only put uploads, never read them back (ADR 0013), and changing that
  is a decision of its own; the page image is what a person sees on the review screen. There is no text search over
  documents (the inbox has none either).
- **Untrusted content.** Every string read from a document (filename, extracted values, the verdict, parsed text, a
  page image), a reviewer's free text (a review task's reason, a document's reject reason) and the tenant's own
  destination labels (a sheet's title, an endpoint's host) are returned under `untrusted_document_data`, never beside
  Intake's own fields; every answer carries a notice saying so, and so do the server's instructions and each tool's description.
  The instructions also ask the model to confirm each push with the person and to quote accuracy figures only with
  their run ID.
- **`POST /documents/{id}/exports`** (`apps/api/src/intake_api/exports.py`, migration 0035): `Idempotency-Key`
  required, unique per tenant (same key, same document and destination: the first export, 200; other ones: 422); a
  write counted against the caller's and the tenant's write limits; 404 for a document or destination the tenant
  doesn't have; 409 unless the document is `delivered`, so only values the rules accepted or a reviewer approved leave,
  and 409 for a disabled endpoint. It inserts an `exports` row and its job (`intake_enqueue_export`, task
  `intake.export` on queue `export`) in one transaction; the `api` role may insert only the request's own columns.
  `GET /destinations` lists enabled endpoints by host only
  (a URL's path or query can carry a receiver's token) and the Sheets target. `GET /documents/{id}/exports` lists a
  document's pushes with their outbox row's status. The MCP tool's key is `mcp:<document>:<generation>:<destination>`,
  so a model that calls it twice queues one push; a `request_id` makes a deliberate second push.
- **The job** runs in the deliver worker as `deliver` with the deliver stage's sender and retry policy, under the
  document's queue lock (the stage jobs' lock), so two pushes of one document, or a push and a stage job of it, never
  run at once. One hand-off, with the document row share-locked: a stale generation is `superseded`, a gone or
  disabled destination `refused`, and a hand-off that fails permanently, or transiently on its last attempt, closes
  the export as `failed` with the error's class. Then the webhook row is sent if it isn't delivered yet and is still
  of the document's current generation (same `webhook-id` as the original event, so a receiver deduplicates), its
  last attempt, or an interrupted one the queue won't retry, marking it `dead`; a dead Sheets row is set pending
  again for the exporter, which sends it once its target is active. A stalled export job is retried by maintenance
  under the same policy; one ended out of attempts leaves the export and its delivery row as they were (maintenance
  writes neither table).
- **Not built in this wave: Drive as a destination.** ADR 0024 gives Drive intake `drive.readonly`, which can't write.
  Writing a file to Drive needs `drive.file`, which the Sheets client of ADR 0025 already holds, in the deliver
  service. The next step is a third destination kind, `drive`: the exporter (or a sibling of it in the deliver
  service) creates one JSON or CSV file per pushed document in an app-made folder, with Sheets' token, leases and
  backoff, and the push route takes the new kind unchanged. It needs the maintainer's decision on the file format and
  on reusing the Sheets grant, and a first real Google connect (the Sheets export has not had one).

## Consequences
- An assistant can read one tenant's documents and results and send a delivered result on, with the API's checks
  in force; a key that leaks through the MCP setup reaches only what the API lets that key reach, which today is all
  of its tenant's routes (API keys have one scope, `documents`). A read-only key scope would make a read-only MCP
  setup possible; it is not built.
- Document text still reaches the client's model. Labelling it is a request to the model, not a control: a model can
  be steered by what it reads. The controls that hold regardless are server-side: only `delivered` outputs can be
  pushed, only to the tenant's own registered destinations, at most once per key, under the write limits.
- Destinations added after a document was delivered can now get it. A delivery row can be sent again without a stage
  retry only while the document is `delivered`: when its endpoint was disabled during delivery, or an earlier push
  ended `dead`. A document whose deliver stage went dead stays `accepted` and can't be pushed; whether it should be
  is a question for the maintainer. A push to a destination that already has the generation sends nothing new (the
  outbox row exists).
- One more task on a new queue: the stage queue-age alert doesn't watch `export` yet, and the deliver worker now
  listens on two queues.
- `exports` rows are kept, like the delivery log; nothing prunes them yet.

## Revisit when
- API keys get scopes (a read-only MCP key, a push-only key).
- An MCP server over HTTP is needed (a hosted Intake): then A3's auth questions have to be answered, not avoided.
- Drive becomes a destination (above), or another destination kind is added.
- A real MCP client shows that it ignores the instructions or the annotations in a way that changes the risk.
