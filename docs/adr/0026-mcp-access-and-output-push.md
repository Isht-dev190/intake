# 0026 One output contract, a connector interface, and MCP access

Status: Accepted 2026-12-31 (the maintainer's direction; wording to be reviewed in the PR). Built in 6.6. No
connector has run against a real receiver or a real Google account: they were tested against a local receiver and a
scripted Google transport. The MCP server was tried over stdio with the MCP Python SDK's client on a development machine on 2026-12-31
(reads only; observed, no record); not yet used from Claude Desktop or Claude Code.

## Context
- **Requirement (2026-12-31):** Intake keeps doing its job (parse, extract, validate, review) and its output can
  also go out to other systems: Drive, Sheets, a CRM, a receiver's own software. Further destinations are added one
  at a time, when one is needed. MCP (Model Context Protocol) gives an assistant read access and a push.
- **What existed:** the deliver stage sends an accepted document to every enabled webhook endpoint (ADR 0018) and
  writes its Sheets outbox row (ADR 0025), once, when the document is accepted. The webhook body was a dict built in
  `deliver._event_body` with no schema; the Sheets row was cut from that dict. A new destination meant copying one of
  them, with nothing to say which fields a receiver may rely on or how they change.
- **CLAUDE.md §8:** documents and everything extracted from them are untrusted data; each credential lives only where
  it is used (webhook secrets and Google tokens in the deliver service); least privilege. §5: third-party calls go
  through the durable queue with retries, idempotency keys and dead letters.
- **Drive:** Drive intake holds `drive.readonly` (ADR 0024), which can't write. The Sheets connection holds
  `drive.file` (ADR 0025) in the deliver service; `drive.file` reaches only files the app itself created.
- **MCP:** the official Python SDK (`mcp`, MIT; 2.4.1 locked) serves tools over stdio or HTTP. A stdio server is a
  process the MCP client starts on the person's machine.
- **Confidence / what I could not verify:** how each MCP client shows tool annotations and the server's instructions
  to its model, and whether it asks the person before a call; Google's behaviour beyond its documentation (the Drive
  calls were scripted, never sent).

## Options
- **O1 webhooks only (simplest):** keep one generic plug. Any other system takes the signed webhook and maps it
  itself (an n8n flow, a small receiver). Nothing new to build, but there is still no written contract for the body,
  and every Drive or Sheets user runs their own glue.
- **O2 one connector per destination, each with its own payload:** fastest for each new destination, but every
  connector shapes the data its own way; a field added or renamed for one silently diverges from the others, and a
  receiver can't move from one plug to another.
- **O3 one versioned output contract carried by every connector, behind one small interface (chosen):** the event is
  written once, as a JSON Schema third parties can validate against; webhook, Sheets and Drive carry the same event
  (Sheets as cells cut from it); a new plug implements one protocol for pushes and destinations, plus its own
  outbox, delivery-time writer and sender.
- **O4 an integration platform inside Intake** (hosted n8n or similar, mapping per receiver): flexible, but a second
  product to run, secure and keep up to date, with credentials for every receiver in one more place.

Access, for MCP: **A1** no MCP (an assistant calls the REST API itself; the key lands in whatever tool the person
configures, and nothing marks document text as untrusted); **A2** a thin stdio server that is a client of the REST
API (chosen); **A3** MCP over Streamable HTTP inside the API (a second protocol surface and auth path running with
the API's database role); **A4** Intake as an MCP client of other services (a model-facing protocol in the delivery
path, beside the signed, SSRF-checked sender that exists).

## Decision
O3 and A2.

### The output contract
- **One event, `document.accepted`, version 1** (`intake_schemas.events.DocumentAcceptedEvent`; JSON Schema committed
  as `packages/schemas/src/intake_schemas/document-accepted.v1.schema.json`, regenerated with
  `uv run python -m intake_schemas`). Top level: `id` (the delivery id, `evt_` and 32 hex digits, one per document
  generation), `type`, `version`, `timestamp`, `data`. `data`: document id, generation, source (upload, api, email,
  drive, dataset), the file's sha256 and content type, the receipt schema version and the receipt, the validation
  flags (rules version, decision, each field's state, each rule's outcome and fields, without the rule's free-text
  detail), and provenance (extraction run, provider, model served, input mode, schema and pipeline versions; or the
  review that approved it). The filename is not in it. The receipt is embedded by reference: the event's schema
  points `data.receipt` at the receipt schema `intake_schemas.receipt` publishes (`receipt.schema.json`) and the event
  carries that module's `SCHEMA_VERSION`. A receipt version that only adds fields (sub-items, say) changes the receipt
  schema and `receipt_schema_version`, not the event's schema file or its version; one that removes, renames or
  retypes a receipt field needs a new event version. The receipt schema is exact for its version (it refuses keys it
  doesn't list), and only the current one is published as a file; nothing yet enforces the additive rule for
  receipts in a test (follow-up 965).
- **Built once, in the deliver service** (`deliver.build_event`), from the accepted result in the database, and
  validated against the model before any connector gets it. A stored result that doesn't fit is a permanent error
  that names the failing locations only, never a value.
- **Versioning:** within a version, fields may be added and never removed, renamed or retyped; the published schema
  allows unknown keys for that reason. Anything else is a new version with its own schema file, sent beside the old
  one until receivers move. Receivers deduplicate on `id`.
- **Documented for receivers** in `docs/outputs.md`: the event, the signed webhook (Standard Webhooks headers, ADR
  0018), versioning, retries and idempotency.

### The connector interface
- `intake_api.connectors.Connector`: a `kind`, a `config` model (the shape its destination takes), `credential`
  (where its secret lives; always the deliver service), `destinations(session)` (what `GET /destinations` and the MCP
  `list_destinations` tool show), and `send(session, destination_id, doc, event)`. `send` writes or finds the plug's
  own outbox row for that document generation and destination, so it is idempotent on the delivery id; a destination
  that is gone or disabled raises `Refused`, a permanent error; other errors are the queue's permanent or transient
  errors as before.
- Registered plugs: **webhook** and **Sheets**, as thin adapters over the code of ADRs 0018 and 0025 (not rewritten),
  and **Drive** (below). The protocol covers pushes and `GET /destinations`: the push job hands an export to the
  connector of its kind. At delivery, the deliver stage (`DeliverStageWithConnectors`) still calls each plug's own
  outbox writer directly (`drive_output.write_outbox`, `sheets.write_outbox`, then its own webhook rows), not
  `Connector.send`, so each outbox has two writers (delivery and push). Both insert on the outbox's own unique key
  (document, generation and destination), so they find the same row; a test exercises both writers for Drive only
  (follow-up 966: one interface for both, or the same test for webhook and Sheets).
- A further plug (a CRM, a receiver's own system) is a new connector: its config model, its outbox table with RLS,
  its delivery-time writer added to `DeliverStageWithConnectors`, its sender behind the queue, its credential in the
  deliver service only, and a threat-model section. It carries
  the same event. None is built now.

### The Drive plug
- One JSON file per delivered document generation, holding the event exactly as the webhook body carries it, named
  `intake-receipt-<document>-<generation>.json` (IDs only), in a folder the app creates (default name "Intake
  receipts", 1 to 100 characters). CSV is not built.
- It uses the Sheets connection's `drive.file` grant and refresh token in the deliver service: no new OAuth flow,
  scope or token, and it can't be enabled without a Sheets connection. `drive.file` sees only files the app created,
  so the plug can't write into a folder a person made, nor read anything else in their Drive. Removing the Sheets
  connection removes the Drive output (cascade).
- Outbox `drive_files` and settings row `drive_outputs` (migration 0036, RLS forced). The exporter runs in the Sheets
  exporter process with its own lease and backoff. The folder and each file carry a private app property, so a
  create or upload that timed out after Google stored it is looked for before it is repeated (whether Drive's search lists a file created seconds before is not verified against Google,
  follow-up 967). A deleted folder fails the
  output and is recreated on retry. A refused grant waits for the Sheets reconnect without using an attempt.

### Pull and push over MCP
- **`intake-mcp`** (A2; `apps/api/src/intake_api/mcp_server.py`, the optional `mcp` extra, so service images don't
  carry it): stdio only, one API key and the API's URL (https, or http only to loopback); the key is sent only as the
  `Authorization` header to that URL, never in tool output, errors or logs. No database, object-store or OAuth
  credential. Reads: documents, a document with its timeline and result, parsed visible text, a page image, review
  tasks, eval results, destinations. One write: `push_document`.
- **Untrusted content:** every string read from a document, a reviewer's free text and the tenant's destination
  labels come back under `untrusted_document_data`, with a notice in every answer, in the instructions and in each
  tool's description; the instructions ask the model to confirm each push with the person.
- **The push** (`POST /documents/{id}/exports`, migration 0035): `Idempotency-Key` required; only a `delivered`
  document; only the tenant's own destinations; counted against the write limits. The API writes the request and its
  job only and holds no new credential; the deliver worker builds the event and hands it to the connector, under the
  document's queue lock.
- **Scoped keys** (ADR 0019, amended 2026-12-31; migration 0037): an `mcp` key reaches only the reads above and the
  push; every other route answers 403. The runbook (`docs/runbooks/mcp.md`) uses one.

## Consequences
- A receiver can be built against one schema, and moving from one plug to another changes the transport, not the
  data. The contract is now a public surface: changing it means a new version, run beside the old one.
- The webhook body changed once, before any real receiver existed, by additions only: the top level gained `id` and
  `version`, `data` gained `source`, `receipt_schema_version` and `validation`.
- Every plug's credential stays in the deliver service; the API and the MCP server hold none of them.
- Document text still reaches an MCP client's model; labelling it is a request to the model, not a control. The
  controls that hold regardless are server-side: only `delivered` outputs leave, only to the tenant's registered
  destinations, once per key, under the write limits, with an `mcp` key unable to change anything else.
- Drive shares Sheets' grant: one disconnect stops both, and a person who wants Drive output only still connects
  Sheets first. The Drive files and folder stay in the person's Drive after a disconnect (the app can't reach them
  any more to delete them).
- One more task (`intake.export`) on a new queue and one more exporter loop in the Sheets process; the stage
  queue-age alert doesn't watch `export` yet. `exports` and `drive_files` rows are kept; nothing prunes them yet.

## Revisit when
- A receiver needs a field removed or changed (version 2), or an event other than `document.accepted` (a rejection,
  a review outcome).
- A plug needs a different grant (a Drive folder the person chose needs a broader scope than `drive.file`), or a CRM
  or receiver-specific plug is needed.
- An MCP server over HTTP is needed (a hosted Intake): then A3's auth questions have to be answered.
- A real MCP client shows that it ignores the instructions or the annotations in a way that changes the risk.

## Update 2026-12-31: gaps closed after the first build
The decision above is unchanged; these sentences in it and in the Consequences are out of date:
- **The additive rule for receipts is tested** (follow-up 965): each receipt version the event has carried is kept as
  a fixed file (`receipt.v2.schema.json`, `receipt.v3.schema.json`), and `tests/test_schemas.py` fails when a version
  under one event version does more than add fields (`intake_schemas.compat`).
- **One writer per outbox** (follow-up 966): the delivery-time step and `Connector.send` write a new row through the
  same function (`deliver.add_deliveries`, `sheets.add_row`, `drive_output.hand_off`), with a test that both find one
  row for every plug. The delivery-time step stays apart from `send`: it decides what a delivery writes (each
  destination once, the webhook endpoints fixed by the first run, no dead row re-armed).
- **The queue-age alert watches `export`**, and a push that ends without a retry is reported (follow-up 961).
- **A push of a dead sheet row or Drive file** also cuts the target's back-off short (follow-up 960); `GET
  /documents/{id}/exports` shows the target's status and the wait.
- **The API role can't write `sheet_exports` or `drive_files`** (follow-up 968, migration 0039): a retry re-arms dead
  rows through two definers.
- **The additive rule is tested for the event itself too** (follow-up 1020): `tests/test_events.py` compares
  `document-accepted.v1.schema.json` with a fixed copy of what was published. Its `$ref` to `receipt.schema.json`
  stands as decided above.
- **The queue-age alert watches waiting Drive files**, and a dead push has one report, claimed on the export row by
  the process that ends it; an outage while the end is written can still cost two (follow-up 961, migration 0040,
  2027-01-01).
