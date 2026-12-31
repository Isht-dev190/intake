# n8n example workflows (6.4)

Two importable [n8n](https://n8n.io) workflows that use Intake as an ordinary API client (D23). Intake does not host,
bundle or redistribute n8n: you run your own n8n under its Sustainable Use License.

**No ADR for this example (decided 2026-12-27).** n8n is an external client of Intake's public API: the workflows use
only `POST /documents` with an API key and a webhook endpoint registered like any other, and Intake gains no service,
role, credential or data path from them. So 6.4 has no ADR of its own; the decision is a line in the decision log of
`docs/PROJECT.md` (D23). Anything that would make n8n part of Intake itself (hosting it, bundling it, giving it
database or object-store access) would need one.

| File | What it does |
|---|---|
| `intake-upload.workflow.json` | Watches a folder; each new file is POSTed to Intake's `POST /documents` with an API key and an `Idempotency-Key` header. |
| `intake-receipt-webhook.workflow.json` | Receives Intake's `document.accepted` webhook, checks its Standard Webhooks signature over the raw body, and writes the receipt as a one-row CSV sheet. A bad signature or a stale timestamp gets a 401. |
| `code/*.js` | Readable copies of the Code nodes' JavaScript. The workflow JSON is what runs. `apps/api/tests/test_n8n_example.py` checks that the two are identical. |

## Setup

These steps assume Intake and n8n run on one machine, with Intake started as in the root `README.md`.

1. **n8n settings** (environment of the n8n process):
   - `NODE_FUNCTION_ALLOW_BUILTIN=crypto`: the Code nodes need Node's `crypto` module, and n8n blocks built-in
     modules in Code nodes unless you allow them.
   - `INTAKE_WEBHOOK_SECRET`: the endpoint's signing secret (step 4). Set it from your secret store or a gitignored
     env file, never in the workflow. The verify node reads it with `$env`, so n8n must allow environment access
     from nodes (`N8N_BLOCK_ENV_ACCESS_IN_NODE=false`).
   - Disk access: the workflows read from `/data/intake-inbox` and write to `/data/intake-receipts`. Create both
     folders, or change the paths in the **New file in inbox** and **Write sheet** nodes. Some n8n versions limit
     which folders the file nodes may use (`N8N_RESTRICT_FILE_ACCESS_TO`) or leave the Local File Trigger out
     (`NODES_EXCLUDE`). Check your version's documentation if a node is missing or refuses a path.
2. **API key.** Create a key for your tenant: `uv run intake-keys create --tenant <tenant-id>` (from `apps/api`).
   It is printed once. In n8n, create a **Header Auth** credential named `Intake API key`: Name `Authorization`,
   Value `Bearer intk_...` (the whole key). The key's `documents` scope is the one the upload needs.
3. **Upload workflow.** Import `intake-upload.workflow.json`. In **Upload to Intake**, select the `Intake API key`
   credential and set the URL. `http://127.0.0.1:8000/documents` is the local default. Activate the workflow and
   drop a receipt into the inbox folder. A first upload answers 201. The same file again answers 200 with
   `Idempotent-Replayed: true` and makes no second document.
4. **Webhook endpoint.** Register n8n's production webhook URL with Intake, with the same API key:

   ```sh
   curl -H "Authorization: Bearer $INTAKE_API_KEY" -H "Content-Type: application/json" \
     -d '{"url": "http://127.0.0.1:5678/webhook/intake-receipt"}' http://127.0.0.1:8000/webhooks
   ```

   The response carries `secret` (`whsec_...`) once; Intake can't show it again. Put it in `INTAKE_WEBHOOK_SECRET`
   (step 1) and restart n8n. Intake accepts only `https` URLs that resolve to public addresses. For this local
   `http` loopback URL, start the deliver worker and the API with `INTAKE_WEBHOOK_ALLOW_LOOPBACK=true` and
   `INTAKE_WEBHOOK_LOOPBACK_PORTS=5678` (n8n's default port). Use those two settings only for local testing.
5. **Receiver workflow.** Import `intake-receipt-webhook.workflow.json` and activate it. Each accepted document
   writes `/data/intake-receipts/receipt-<document_id>-g<generation>.csv`, one header row and one data row.
   The `line_items` cell lists each item with its add-ons in brackets (`1 Thai Tea 19.000 (+ 1 Ice 1.000)`);
   `line_item_count` counts items only. An add-on's price may or may not already be in its item's price, so
   take the total from the `total` column, never from a sum.
   `GET /documents/{id}/deliveries` shows each attempt's status code.

## Threat model in brief

- **Credentials stay in n8n.** The API key is an n8n credential, sent by the HTTP node as `Authorization`. The
  webhook secret is in n8n's environment, because a Code node cannot read n8n credentials. Neither is in the
  workflow JSON. The test fails on anything in it that looks like a key, a secret or a bearer token. Intake holds its
  own copy of the secret in a table that only its deliver worker can read (ADR 0018).
- **Signature verified before anything is written.** The verify node recomputes HMAC-SHA256 over
  `webhook-id.webhook-timestamp.body`, using the raw request bytes and the secret's decoded key. It compares in
  constant time and accepts any one valid `v1` signature among several. Anything missing (secret, headers, raw body)
  is a rejection, and the reason never quotes the secret or the body.
- **Replay window.** A `webhook-timestamp` more than 300 seconds from n8n's clock, in either direction, is refused.
  Intake signs each attempt with that attempt's time, so an honest retry is never too old. A request replayed inside
  the window carries the same `webhook-id` and the same document and generation, so it overwrites the same file with
  the same row. Keep n8n's clock in sync: a skewed clock rejects real deliveries.
- **Receipt values are untrusted.** They were read from documents. A cell that a spreadsheet would evaluate as a
  formula (starting with `=`, `+`, `-`, `@`, a tab or a carriage return, and not a plain number) gets a leading
  apostrophe. The file name uses only the event's UUID and integer generation, both checked, so no path can come
  from the event.
- **Data at rest in n8n.** n8n keeps execution data by default. That includes uploaded files and received receipts.
  Set the workflows' "save successful executions" setting to off if you don't want copies in n8n's database.

## Limits

- **Not run inside n8n here.** The tests check the workflow JSON's shape, its secrets and its header and field names
  against Intake's code. They run each Code node's JavaScript under Node with a stand-in for n8n's `$input`, `$env`
  and `getBinaryDataBuffer`, against signatures from Intake's own signer (`intake_api.deliver.sign`). The node
  parameter layouts (Local File Trigger, HTTP Request 4.2, Webhook 2 with Raw Body, If 2, Convert to File, Read/Write
  Files from Disk, Respond to Webhook) follow n8n's export format as we know it. They were not imported into a running
  n8n: check them on your version.
- **One item per webhook.** The **Write sheet** path takes the first row of the execution. Intake sends one event
  per request.
- **Rejections are final for Intake.** A 401 is a permanent failure in Intake's retry rules (ADR 0015), so a wrong
  `INTAKE_WEBHOOK_SECRET` or a skewed clock turns deliveries `dead`. Failures inside n8n after the check (for example
  a write error) should reach Intake as an error status, which it retries.
- **The idempotency key is the file's hash.** The same bytes dropped twice are one document, by design. To process
  a document again, use Intake's reprocess, not a second upload. The key is per tenant, shared with every other
  client of that tenant (`documents.py`). The `n8n-sha256-` prefix keeps it apart from other clients' keys.
- **n8n's retries are fixed-interval** (3 tries, 5 s apart), with no backoff or jitter. The idempotency key makes
  them safe; it doesn't make them gentle.
- **A sheet per event, not one growing sheet.** Writing one file per event makes redelivery idempotent with no
  state in n8n. To get a single sheet, merge the files, or swap the sink for a spreadsheet node (6.5 covers a
  Sheets export).
