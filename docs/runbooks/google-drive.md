# Google Drive intake: create the OAuth client, store it, connect (S6.2, ADR 0024)

Done by hand in the Google Cloud console (it has no settings-as-code path for a consent screen in Testing), so this
runbook is the bootstrap record (CLAUDE.md §5). Nothing here costs money. Never paste the client secret, a token or
the JSON's content into a chat, an issue, a commit or a log.

## 1. Create the client (once)

In [console.cloud.google.com](https://console.cloud.google.com/), signed in with the Google account whose Drive you
will connect:

1. Pick or create a project (for example `intake-local`).
2. **APIs & Services → Library**: enable **Google Drive API**.
3. **Google Auth Platform** (formerly "OAuth consent screen"):
   - **Branding**: app name `Intake (local)`, your email as support and developer contact.
   - **Audience**: user type **External**, publishing status **Testing**; under **Test users** add your own Google
     address. Leave it in Testing: refresh tokens then expire after 7 days (Google's rule), and Intake shows
     "reconnect needed" when that happens (section 4).
   - **Data access**: add the scope `https://www.googleapis.com/auth/drive.readonly`. It is a restricted scope; in
     Testing Google lets its test users grant it after an "unverified app" warning (ADR 0024 records this as not
     verified from Google's docs: if the console refuses the scope, stop and tell the lead).
4. **Clients → Create client**:
   - Application type: **Web application**; name `Intake local API`.
   - **Authorized redirect URIs**: exactly `http://127.0.0.1:8000/integrations/google-drive/callback` (no trailing
     slash, `127.0.0.1` not `localhost`). No JavaScript origins are needed.
   - Create, then **Download JSON**.

## 2. Store the JSON

Save the downloaded file as:

```
infra/local/credentials/api/google_oauth_client.json
```

That folder is gitignored and belongs to the API service; no other service reads it. The file must be the standard
Google shape, `{"web": {"client_id", "client_secret", "auth_uri", "token_uri", "redirect_uris", ...}}`. The API checks
on first use that it is a Web-application client, that its endpoints are Google's, and that the redirect URI above is
registered on it; a problem is logged without any value from the file. A deployed API would get the same file from its
host's secret store and point `INTAKE_DRIVE_CLIENT_FILE` at it.

## 3. Connect a Google account and choose a folder

From `apps/api`, with Compose and the database running:

```sh
INTAKE_SESSION_COOKIE_SECURE=false uv run intake-api      # plain http locally: cookies without the Secure flag
uv run python -m intake_api.drive poll                   # the poller, in a second terminal
```

1. In the browser that will consent, open `http://127.0.0.1:8000/integrations/google-drive/connect`. It redirects
   to Google with a one-use state and PKCE, and sets a short-lived cookie that only this browser carries back.
   (`POST` to the same path returns the URL as JSON instead; open it in the same browser.)
2. Choose the test account and allow "See and download all your Google Drive files". Google returns to the callback,
   which answers with the connection's status (`"action": "choose a folder"`).
3. In Drive, create a folder kept for receipts (everything in it is imported, what is already there included). Its ID
   is the last part of its URL, `https://drive.google.com/drive/folders/<folder id>`. Then:

   ```sh
   curl -X PUT -H "Content-Type: application/json" -d '{"folder_id": "<folder id>"}' \
     http://127.0.0.1:8000/integrations/google-drive/folder
   ```

4. Drop a receipt (PDF, PNG, JPEG, TIFF, WebP; at most the upload cap) into the folder. Within `poll_interval_s`
   (300 s, a first value) the poller logs `google drive poll: ok, 1 created ...` and the document appears in
   `/documents` with source `drive`.

`GET /integrations/google-drive` shows the connection, its last poll and error class, and what to do next.

## 4. When something goes wrong

| Status / message | Meaning | Do |
| --- | --- | --- |
| callback: "this browser did not start the connection" | the binding cookie didn't come back (another browser, cookies blocked, or the API runs with Secure cookies on plain http) | start again from `/connect` in the same browser, with `INTAKE_SESSION_COOKIE_SECURE=false` locally |
| callback: "unknown or already used state" / "expired" | a state works once, for 10 minutes | start again from `/connect` |
| `reconnect_needed` (`InvalidGrant`) | Google refused the refresh token: revoked, or the 7-day Testing expiry | open `/connect` again; the same connection is re-armed |
| `failed` (`FolderNotFound`, `DriveForbidden`, ...) | the dead letter: a poll that can't succeed, or 8 transient failures in a row | fix the cause (folder ID, sharing), then `curl -X POST http://127.0.0.1:8000/integrations/google-drive/retry` |
| `active` with `consecutive_failures` > 0 | transient failures, retried with backoff | nothing; check the poller's log lines |
| `files_refused` > 0 ("file(s) could not be downloaded or stored") | Drive refused those downloads (a 403 that isn't a rate limit, such as an abuse flag or downloads blocked by the owner) or the object store refused them; polling goes on for every other file | fix the file in Drive (or the store's configuration), then `curl -X POST http://127.0.0.1:8000/integrations/google-drive/retry`: retry forgets those files and the next poll tries them again |
| configured: false | no or unusable `google_oauth_client.json` | section 2; the API log names the problem |

## 5. Disconnect

`curl -X DELETE http://127.0.0.1:8000/integrations/google-drive` stops polling and deletes the stored refresh token;
imported documents stay. It does not revoke the grant at Google: remove "Intake (local)" at
[myaccount.google.com/connections](https://myaccount.google.com/connections) as well.
