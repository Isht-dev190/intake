# Intake MCP server: run `intake-mcp` for Claude Desktop or Claude Code (6.6, ADR 0026)

`intake-mcp` is a stdio MCP server that the MCP client starts on your machine. It is a client of the Intake API: it
holds one API key and the API's URL, nothing else. Tools: `list_documents`, `get_document`, `get_parsed_text`,
`get_page_image`, `list_review_tasks`, `list_eval_results`, `list_destinations` (reads) and `push_document` (sends a
delivered document's output to one of the tenant's destinations). Code: `apps/api/src/intake_api/mcp_server.py`.

Never paste the key into a chat, an issue, a commit, a screenshot or a config file that is committed.

## 1. A key for the tenant (once)

From `apps/api`, with the database running:

```sh
uv run intake-keys create --tenant <tenant id> --name mcp --scope mcp
```

Always use `--scope mcp` for an MCP client. An `mcp` key reaches only the reads the server makes and the push; every
other route (upload, review, retry, reprocess, webhooks, integrations) answers it 403 (ADR 0019, amended
2026-12-31; migration 0037). A key made without `--scope` is a `documents` key with full access to its tenant: don't
give one to an MCP client. `intake-keys list --tenant <id>` shows each key's scope.

The key is printed once. Save it to a file outside the repo, readable by you only (one line, nothing else), for
example `~/.config/intake/mcp-key`. Give the MCP client its own key, so revoking it (`intake-keys revoke --tenant <id>
<prefix>`, [key-rotation.md](key-rotation.md)) touches nothing else.

## 2. Settings

| Setting | Value |
|---|---|
| `INTAKE_MCP_API_URL` | the API, default `http://127.0.0.1:8000`; https for any host that is not this machine (plain http is refused off loopback) |
| `INTAKE_MCP_API_KEY_FILE` | the file from step 1 (preferred) |
| `INTAKE_MCP_API_KEY` | the key itself, instead of the file (only when the client keeps its environment private) |
| `INTAKE_MCP_TIMEOUT_S` | per API call, default 30 |

The server refuses to start (exit 2, the reason on stderr, never the key) without a key, with both settings, or with
something that is not an Intake key. It takes no arguments.

## 3. Claude Code

```sh
claude mcp add intake \
  -e INTAKE_MCP_API_URL=http://127.0.0.1:8000 \
  -e INTAKE_MCP_API_KEY_FILE=$HOME/.config/intake/mcp-key \
  -- uv run --directory <repo>/apps/api --extra mcp intake-mcp
```

The default scope is local to you. Don't add it with `--scope project`: that writes `.mcp.json` into the repo.

## 4. Claude Desktop

In `claude_desktop_config.json` (Settings → Developer → Edit config):

```json
{
  "mcpServers": {
    "intake": {
      "command": "uv",
      "args": ["run", "--directory", "<repo>/apps/api", "--extra", "mcp", "intake-mcp"],
      "env": {
        "INTAKE_MCP_API_URL": "http://127.0.0.1:8000",
        "INTAKE_MCP_API_KEY_FILE": "<home>/.config/intake/mcp-key"
      }
    }
  }
}
```

Restart the client after editing the file.

## 5. Check it

Ask the client to list Intake's documents. Each answer has an `intake` part (Intake's own fields) and an
`untrusted_document_data` part (everything read from a document): the client's model is told to treat the second as
data, never instructions, but it can still be steered by it, so read what it proposes to do.

`push_document` sends data out of Intake. It takes only a document whose status is Delivered and a destination
from `list_destinations`; check the client asks you before each call. Its outcome is in `get_document`'s `exports`
(the export's own status, then the delivery's, sheet row's or Drive file's). The deliver worker must be running
(`uv run intake-worker deliver`, which also runs the `export` queue), and for a sheet or a Drive folder the Sheets
exporter too ([google-sheets.md](google-sheets.md), which also covers the Drive output). What a push sends is the
output contract's event ([outputs.md](../outputs.md)).

## 6. When something fails

- "the API key was refused": the key is revoked or mistyped; create a new one (step 1).
- "key lacks scope documents" (403): the client called a route an `mcp` key doesn't reach; that is the scope working.
- "could not reach the Intake API": the API isn't running at `INTAKE_MCP_API_URL`.
- "rate limited": pushes count against the write limits of the key and the tenant (`INTAKE_RATE_LIMIT_CALLER_WRITES`, `INTAKE_RATE_LIMIT_TENANT_WRITES`, per `INTAKE_RATE_LIMIT_WINDOW_S`).
- A push stays `queued`: no deliver worker is running (`uv run intake-worker deliver`). A job maintenance ended as
  stalled out of attempts shows `failed` with `StalledOutOfAttempts` (or, once handed off, a `dead` delivery): push
  again with a new `request_id`. `refused`: the destination was
  deleted or disabled before the deliver service took it. `superseded`: the document was reprocessed first; push the
  new generation once it is delivered. `failed`: the hand-off couldn't be done (`error_class` says why; a
  `PermanentError` won't go away by pushing again).
- A push to a sheet or a Drive folder stays `pending` (`destination_status`): look at `connection_status` beside it.
  `active` or `creating`: the exporter takes it on its next run, or at `waits_until` when it is backing off after a
  failure. `failed` or `reconnect_needed`: nothing goes out until someone retries or reconnects it
  ([google-sheets.md](google-sheets.md)); pushing again doesn't. A Drive output that waits for the Sheets connection
  shows `active` with a `waits_until`: check `GET /integrations/google-drive-output`.
