# Google Sheets export: register the callback, store the client for deliver, connect (S6.5, ADR 0025)

Uses the same Google OAuth client as Drive intake ([google-drive.md](google-drive.md)). Done by hand in the Google
Cloud console, so this runbook is the bootstrap record (CLAUDE.md §5). Nothing here costs money. Never paste the
client secret, a token or the JSON's content into a chat, an issue, a commit or a log.

## 1. Console changes (once)

In the project of [google-drive.md](google-drive.md) section 1:

1. **APIs & Services → Library**: enable **Google Sheets API** (the Drive API is already on; the export uses both:
   Drive to create and find its sheet, Sheets to write rows).
2. **Google Auth Platform → Data access**: add `https://www.googleapis.com/auth/drive.file` (non-sensitive).
3. **Clients → `Intake local API`**: add the redirect URI exactly
   `http://127.0.0.1:8000/integrations/google-sheets/callback` beside the Drive one, save, and **Download JSON**
   again (the file now lists both URIs).

## 2. Store the JSON for both services

```
infra/local/credentials/api/google_oauth_client.json       # the callback exchanges the code
infra/local/credentials/deliver/google_oauth_client.json   # the exporter refreshes the token
```

Both folders are gitignored. Each service checks on first use that the file is a Google Web-application client with
Google's endpoints and that the Sheets redirect URI is registered on it; a problem is logged without any value from
the file. `INTAKE_SHEETS_CLIENT_FILE` points elsewhere (a deployed host's secret store).

## 3. Run the deliver worker and the exporter, connect

From `apps/api`, with Compose and the database running:

```sh
INTAKE_SESSION_COOKIE_SECURE=false uv run intake-api    # the API
uv run intake-worker deliver                           # writes the export row of each accepted document
uv run intake-worker sheets                            # the exporter (role `deliver`), in another terminal
```

The exporter exits with code 2, logging why, when the deliver folder has no usable client file.
`uv run intake-worker sheets --once` runs one round and exits.

Or run the deliver worker and the exporter in Compose instead of the two `uv run intake-worker` lines (follow-ups 78,
170). Both are opt-in: behind the profiles `deliver` and `sheets`, so a plain `docker compose up` starts neither.
They run on the deliver service's own networks, Postgres on one and the internet on the other, with no route to the
object store, the parser or the pollers (`workers.md` "Deliver worker network egress", which also lists what they
still reach on the host). The exporter mounts only the deliver credentials folder, the deliver worker only its
database password:

```sh
docker compose --profile deliver --profile sheets up -d --build deliver sheets-exporter
docker compose logs -f deliver sheets-exporter
```

Run each one native or in Compose, not both at once: two deliver workers share the `deliver` queue, so a document's
delivery goes to whichever claims it, the network limit holds only for the container's share, and the two read
their settings and code separately (`workers.md`). Two exporters take turns through the target's lease; still, keep
one.

Connect, in the browser you use for Intake (the binding cookie must come back with Google's redirect):

```sh
curl -s -X POST http://127.0.0.1:8000/integrations/google-sheets/connect \
  -H 'content-type: application/json' -d '{"title": "Intake receipts"}'
```

Open the `authorization_url` in that browser, or go straight to
`http://127.0.0.1:8000/integrations/google-sheets/connect` (a 303 to Google). Consent to "See, edit, create, and
delete only the specific Google Drive files you use with this app". The callback answers with the target as
`creating`; the exporter's next run creates the sheet in your Drive, names its first tab `Receipts` and writes the
header. `GET /integrations/google-sheets` then shows `spreadsheet_url`.

From then on every document accepted (by the rules or by a reviewer) gets one row. Documents accepted before the
connect are not exported.

## 4. When the status shows an action

| `target.status` / action | Cause | Do |
|---|---|---|
| `reconnect_needed` | Google refused the refresh token (`invalid_grant`): revoked, or the 7-day expiry of a Testing app | Connect again (section 3). The same target and sheet are kept; waiting rows go out on the next run. |
| `failed`, "the sheet is gone or the app lost access" | `SheetNotFound` or `SheetsForbidden`: the sheet was deleted, or access was removed | `POST /integrations/google-sheets/sheet` (optionally `{"title"}`): a new sheet; rows not yet exported go there. |
| `failed`, "export stopped (X)" | 8 transient failures in a row, or a refused request (`SheetsRequestRefused`: for example the `Receipts` tab was renamed) | Fix the cause (rename the tab back), then `POST /integrations/google-sheets/retry`. |
| "N row(s) were not exported" | Rows of a batch that dead-lettered | `POST /integrations/google-sheets/retry`. |
| connect answers "Google granted more than this export needs" | the grant carried a broader scope (ADR 0025: possibly the Drive intake's `drive.readonly` merged in) | Remove the app's access (section 5), connect again; if it repeats, tell the lead: ADR 0025 records this as unverified. |
| retry or new sheet answers 409 "an export run is in progress" | an exporter holds the target's lease: changing the target mid-run could make a second exporter send the same rows again | wait for the run to end (at most `lease_s`, 600 s, a first value), then ask again |
| `failed`, "export stopped (UnexpectedError)" | a run raised an exception of a class no check expects (a bug, or a Google answer of an unknown shape); the exporter log names the class | report it; `POST /integrations/google-sheets/retry` re-arms the target |
| callback: 429 "too many callback requests" | more than `callback_limit` (20, a first value) callbacks from one address within `callback_window_s` (60 s) in this API process; with `INTAKE_SHEETS_CALLBACK_SHARED` on (off by default; ADR 0025 amendment of 2026-12-29, proposed) also across API processes, counted in `rate_limits` under the tenant the state names | wait the `Retry-After` seconds, then connect again |

Pushing a document whose row is `dead` (`POST /documents/{id}/exports`) sets that row waiting again and runs a target
that is backing off at once, without resetting its failure count: pushing several dead rows during an outage at Google
makes the target reach `failed` sooner. Dead rows under a working target are those a reconnect left behind (it doesn't
re-arm them; retry does). A push doesn't restart a `failed` or `reconnect_needed` target: use the table above.

Upgrading a database to migration 0039: apply it, then restart the API on the matching code at once. While the two
differ, in either order, `retry` and `sheet` here and the Drive output's `retry` answer 503; nothing else is affected.

To migration 0040: apply it first, then restart the deliver and maintenance workers. The older workers run on the new
schema (they may report a dead push twice). On the older schema the new deliver worker still sends pushes, but can't
record one that fails for good, and the new maintenance worker's age check fails every minute.

Logs (`logs.md`) carry the target ID and an error class (`SheetsRateLimited`, `GoogleTimeout`, ...), never a token,
a cell or a response body.

The maintenance worker's queue-age check (`maintenance.queue_age`, every minute) logs
"queue age alert: oldest pending Sheets export has waited ..." when a row has been pending for over 15 minutes (a
first value), across tenants, with a count and an age only. Most likely the exporter is not running (profile
`sheets`), or a target is `failed` or `reconnect_needed`: check `GET /integrations/google-sheets` per tenant.
"oldest pending Drive file has waited ..." is the same alert for the Drive output (section 6), which the same exporter
sends (migration 0040): check `GET /integrations/google-drive-output` as well. Both count from when the row was
written, so an old `dead` row set waiting again can be logged once or twice before the exporter's next run.

## 5. Disconnect

`DELETE /integrations/google-sheets` deletes the target, its refresh tokens and its export log. The sheet stays in
your Drive. The grant at Google is not revoked by Intake: remove it at
[myaccount.google.com/connections](https://myaccount.google.com/connections) (Third-party apps & services → the app →
Delete all connections).

With `INTAKE_SHEETS_REVOKE_ON_DISCONNECT=true` on the API (follow-up 168; the ADR 0025 amendment of 2026-12-30,
proposed, off by default), the disconnect also queues a revoke at Google, which the exporter (profile `sheets`) sends
on its next tick. While the tenant has a live Drive connection the revoke is skipped (`skipped_shared`: the same
OAuth client), and connecting Sheets again first supersedes it (a reconnect while the exporter is sending
the revoke is refused with a 409: connect again a few minutes later). `GET /integrations/google-sheets` shows the latest
revoke under `revoke`; a `failed` or `skipped_shared` one means the access must still be removed by hand as above.
Finished revokes are deleted by the maintenance worker 30 days after they finished, except each tenant's newest
(migration 0034; `docs/runbooks/workers.md`).

## 6. Drive output (a JSON file per receipt)

The Drive output connector (6.6, ADR 0026, migration 0036) writes each delivered receipt as one JSON file, the
output contract's event ([outputs.md](../outputs.md)), into a Drive folder. It uses this Sheets connection's
`drive.file` grant and token: there is nothing more to set up at Google, and no Drive output without a Sheets
connection. Never run against Google yet (scripted transport only).

- **Enable:** `POST /integrations/google-drive-output` with `{"folder_name": "Intake receipts"}` (optional, 1 to 100
  characters). The exporter creates that folder in the connected account's Drive on its next run. `drive.file` only
  reaches files the app created, so the folder can't be one you made, and the app can't see anything else in Drive.
- **Status:** `GET /integrations/google-drive-output`: the output's status (`creating`, `active`, `failed`), its last
  error class, and how many files are `pending`, `exported` or `dead`. Delivered documents get a file from the moment
  the output exists; earlier ones only by a push (`POST /documents/{id}/exports` with the output's ID from
  `GET /destinations`).
- **Runs in the Sheets exporter** (profile `sheets`, `intake-worker sheets`), with the same limits per run; nothing
  else to start.
- **`failed`:** after too many failures in a row, or a refusal that won't pass (403, 404, 400). A folder someone
  deleted shows `DriveFolderNotFound`; `POST /integrations/google-drive-output/retry` re-arms the output and its dead
  files, and a missing folder is made again. `InvalidGrant` means the Sheets connection needs a reconnect (section 4);
  the output waits for it.
- An output that stops (`failed`) is reported to Sentry once, as a stopped Sheets target is. Its dead files
  wait for the retry: a push sets one waiting again but doesn't restart the output.
- **Remove:** `DELETE /integrations/google-drive-output`. Disconnecting Sheets removes it too. The folder and its
  files stay in Drive.
- Intake never reads the files back: an edit changes nothing in Intake, and a file you delete is not written again
  (a push of an exported document finds its row and sends nothing new; reprocess it for a new generation).

## Notes
- Rows are written with `valueInputOption=RAW`, and values that look like formulas get a leading apostrophe (rule
  `sheet-cell-guard-v1`): a receipt can't put a working formula into the sheet or its CSV export.
- Do not edit column A (the row keys): a retry looks there so it never writes a row twice.
- Limits (first values, not measured): 20 Google calls per run, a run every 30 s per tenant, batches of 50 rows; Google
  allows 60 writes a minute per user.
