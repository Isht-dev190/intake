# Getting data out of Intake

Intake sends one event for every document it accepts. Each way out carries that same event, so a receiver is built
against one schema whichever connector it uses (ADR 0026):

| Way out | What arrives | Set up with |
|---|---|---|
| Signed webhook (the generic one) | the event as the POST body | `POST /webhooks` ([webhooks](#webhooks)) |
| Google Sheets | one row per event, cut from it | [runbooks/google-sheets.md](runbooks/google-sheets.md) |
| Google Drive | one JSON file per event, the event as is | [runbooks/google-sheets.md](runbooks/google-sheets.md), section 6 |
| MCP (pull) | reads, plus a push to any of the above | [runbooks/mcp.md](runbooks/mcp.md) |

Only a document Intake accepted is sent: one its deterministic rules accepted, or one a reviewer approved. Documents
waiting for review, rejected or failed are never sent.

## The event: `document.accepted`, version 1

JSON Schema (draft 2020-12): [`packages/schemas/src/intake_schemas/document-accepted.v1.schema.json`](../packages/schemas/src/intake_schemas/document-accepted.v1.schema.json).
The receipt inside it has its own schema,
[`receipt.schema.json`](../packages/schemas/src/intake_schemas/receipt.schema.json) (version in
`data.receipt_schema_version`; every version sent so far is kept beside it as `receipt.vN.schema.json`). Shape, with placeholders for values:

```json
{
  "id": "evt_<32 hex digits>",
  "type": "document.accepted",
  "version": 1,
  "timestamp": "<ISO 8601, UTC>",
  "data": {
    "document_id": "<uuid>",
    "generation": "<integer from 1>",
    "source": "upload | api | email | drive | dataset",
    "sha256": "<of the document's bytes>",
    "content_type": "<the file's media type>",
    "receipt_schema_version": "<the receipt schema version>",
    "receipt": { "<the receipt's fields>": "..." },
    "validation": {
      "rules_version": "<rules version>",
      "decision": "accepted | needs_review",
      "fields": { "<receipt field>": "trusted | untrusted | absent" },
      "rules": [ { "rule": "<name>", "status": "pass | fail | not_applicable", "fields": ["<field>"] } ]
    },
    "provenance": {
      "source": "extraction | review",
      "review": null,
      "extraction_run_id": "<uuid>",
      "provider": "<model provider>",
      "model_served": "<model id as the provider reported it, or null>",
      "input_mode": "<how the model saw the document>",
      "schema_version": "...", "pipeline_version": "...",
      "validation_result_id": "<uuid>", "rules_version": "...", "rules_decision": "accepted | needs_review"
    }
  }
}
```

- `provenance.source` is `review` when a person approved the values (`review.corrected` says whether they changed
  any); `validation.decision` is then the rules' own decision before the review, usually `needs_review`.
- `validation.rules` may hold a failed `page_images_read`, which is not one of the receipt rules `rules_version` names:
  the model was to read the page images, the document had none stored, and it read only the parsed text. Such a
  document is sent only after a review approval (by a person or an API key).
- The event never holds the document's bytes, its filename or its parsed text.
- `receipt.line_items[].add_ons` (since `receipt-v3`) lists the add-on or option lines printed under an item (a
  topping, "Less Ice", a set's parts) in printed order, each `{name, quantity, price}` as printed or null; it is empty
  when there are none. Which lines are add-ons is the model's reading, or the reviewer's: a receipt can print one so
  that it looks like an item of its own.
- **An add-on's price may or may not already be included in its item's price.** Receipts do both, and the event
  doesn't say which one this receipt does. Never derive the total by summing items and add-ons: use `receipt.total`,
  as printed (null when the receipt doesn't print one). A receipt validated under
  `receipt-rules-v10` with an add-on priced other than zero is sent only after a review approval (by a person or an API
  key), never on the rules' decision alone.
- **Every value in `receipt` was read from a document.** Treat it as untrusted text: escape it before showing it in
  HTML, never run it, and never pass it to a model as instructions.

## Versioning

- Within a version, fields may be **added**, never removed, renamed or retyped. The published schema allows keys it
  doesn't list, so a receiver that validates against it keeps working when one is added. Ignore keys you don't use.
  A test compares the event's schema with a fixed copy of each state published so far.
- Any other change is a new `version` with its own schema file, sent beside the old one until receivers have moved.
- The receipt has its own version (`data.receipt_schema_version`), and the event's schema refers to the receipt
  schema (`$ref: receipt.schema.json`, resolved beside the event schema; the `$id` host `intake.invalid` is not
  served, so load both files locally). Under event version 1 a new receipt version only adds fields (a test compares
  the published versions); a receipt change that removes, renames or retypes one, or stops always sending it, comes
  with a new event version. The test sees names, types and what is always sent, not meaning: a field whose
  description changes is a person's call in review.
- `data.receipt_schema_version` names the version of the receipt as sent. A receipt extracted under an earlier version
  is sent in the current shape (a `receipt-v2` one with empty `add_ons`), and `provenance.schema_version` keeps the
  version it was extracted under, so the two can differ. Empty `add_ons` on such a receipt can mean they were never looked for.
- Unlike the event schema, the receipt schema is exact for its version: it refuses keys it doesn't list.
  `receipt.schema.json` is the current version; `receipt.v2.schema.json` and `receipt.v3.schema.json` are fixed
  copies, one per version. A receiver that validates receipts must pick the file `receipt_schema_version` names
  (`receipt-v3` is `receipt.v3.schema.json`) and add the new one when the version changes, or resolve
  `receipt.schema.json` to a schema of its own that accepts unknown keys.
- In a Google Sheet, the "Schema version" column is `data.receipt_schema_version`: the schema the row's own cells
  follow. Rows written before 2026-12-31 hold `provenance.schema_version` there, the version the receipt was
  extracted under.

## Delivery, retries and duplicates

- **At least once.** A receiver may get the same event more than once (a retry after a timeout, a manual retry, a
  push). `id` is the same every time for one document generation: deduplicate on it.
- **A reprocess is a new generation**, with a new `id`: treat the higher `generation` of a `document_id` as replacing
  the lower one.
- `timestamp` is when that copy was built, so it changes between copies; don't deduplicate on it.

## Webhooks

`POST /webhooks` with `{"url": "https://..."}` registers an endpoint and returns its signing secret **once** (`whsec_`
and a base64 key). Store it in the receiver's secret store. Each event is a `POST` with `Content-Type:
application/json` and the [Standard Webhooks](https://www.standardwebhooks.com/) headers:

- `webhook-id`: the event's `id`.
- `webhook-timestamp`: Unix seconds when this attempt was signed.
- `webhook-signature`: `v1,` and the base64 HMAC-SHA256 of `<webhook-id>.<webhook-timestamp>.<raw body>`, keyed
  with the secret's decoded bytes (the part after `whsec_`).

A receiver should check the signature over the raw body bytes before parsing it, compare in constant time, and
refuse a timestamp far from its own clock (the Standard Webhooks libraries do all three).

What Intake does with the answer:

- **2xx:** delivered. That endpoint never gets this generation again on its own.
- **Timeout, connection error, 408, 429 or 5xx:** retried with exponential backoff and full jitter, up to 10
  attempts in all (ADR 0015). After the last one the delivery is `dead`; an operator's retry or a push sends it again
  with the same `webhook-id`.
- **A redirect or any other 4xx:** not retried; the delivery is `dead`. Redirects are never followed.
- Intake connects only to addresses it has checked: no private, loopback or link-local address, except loopback on
  ports an operator listed for local development.
- `GET /documents/{id}/deliveries` shows each attempt's status code and error class.

## Pushing again

`POST /documents/{id}/exports` with `{"destination_id": "<from GET /destinations>"}` and an `Idempotency-Key` header
queues one more send of a delivered document to one destination: an endpoint added after the document was delivered,
or a delivery that ended `dead`. It sends the same event (same `id`); a destination that already has the generation
gets nothing new. `GET /documents/{id}/exports` shows each push and the state of what it handed off.

For Google Sheets and Drive a push hands over a row that an exporter sends, so it can wait: `connection_status` is
the sheet target's or Drive output's own status, and `waits_until` its next run while it backs off after a failure.
Pushing a `dead` row starts an exporter that is backing off at once; one that is `failed` or `reconnect_needed` waits
for a person whatever is pushed.
