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

## 3. Run the API and its poller, connect a Google account, choose a folder

From `apps/api`, with Compose and the database running:

```sh
INTAKE_SESSION_COOKIE_SECURE=false uv run intake-api      # plain http locally: cookies without the Secure flag
uv run intake-worker drive                               # the poller, in a second terminal
```

The poller is the API service's second process (ADR 0024 P4): it runs as the `api` database role with the API's
object-store keys and the same `google_oauth_client.json`, and holds no other service's credentials. It exits with
code 2, logging why, when the client file is missing or unusable. `uv run intake-worker drive --once` polls one
round and exits; `python -m intake_api.drive poll` is the same command under its older name.

Or run the poller in Compose, behind its own profile (a plain `docker compose up` doesn't start it):

```sh
docker compose --profile drive up -d --build drive-poller
docker compose logs -f drive-poller
```

It mounts four files of `infra/local/credentials/api` read-only, one bind each (the API's database password, its
object-store keys and `google_oauth_client.json`; `devsetup.DRIVE_POLLER_FILES`), and connects to the database as
`api`. A missing file stops `docker compose up` with a bind error (the mounts never create a host path). Run either the host poller or the Compose one; two pollers are safe (each poll is claimed with a
lease), but one is enough.

Then, in the browser:

1. Open the web app's **Drive** screen, `http://127.0.0.1:3000/integrations/drive` (or Ctrl+K, "Go to Google Drive
   intake"). Use the host name `127.0.0.1`, as in the redirect URI: signed in under `localhost`, the browser would
   not send your sign-in to the API, and the screen says so instead of offering the link.
2. Choose **Connect with Google**. The link opens the API itself, `http://127.0.0.1:8000/integrations/google-drive/connect`,
   not the web app: the API sets a short-lived cookie that only this browser carries back, then redirects to Google
   with a one-use state and PKCE. (`POST` to the same path returns the URL as JSON instead; open it in the same
   browser.)
3. Choose the test account and allow "See and download all your Google Drive files". Google returns to the callback,
   which sends the browser back (303) to the Drive screen (`INTAKE_DRIVE_RETURN_URL`, default
   `http://127.0.0.1:3000/integrations/drive`; set it empty to get the connection's status as JSON instead) with
   `?drive=<outcome>&reason=<reason>`, fixed words only (never the state, the code or Google's text). Its origin must
   be one of the API's `INTAKE_ALLOWED_ORIGINS` (scheme, host case and default port normalised): otherwise the
   callback answers JSON and the API logs a warning, once when Drive's settings load and on each such callback
   (ADR 0024). A deployment that changes `INTAKE_ALLOWED_ORIGINS` sets `INTAKE_DRIVE_RETURN_URL` to its web app's
   Drive screen too. The screen says the account is connected, or what went wrong with the reason code (table below).
4. In Drive, have a folder kept for receipts at the top of My Drive (everything in it is imported, what is already
   there included). Intake has read-only access, so it can't create one: create it in Drive, then **List again**.
   The screen lists the account's top-level folders by name (`GET /integrations/google-drive/folders`, a Google call
   made while you wait); pick one and choose **Watch this folder**. For a folder inside another folder or on a shared
   drive, open **Enter a folder ID or URL instead**: the ID is the last part of the folder's URL,
   `https://drive.google.com/drive/folders/<folder id>`. Without the web app:

   ```sh
   curl http://127.0.0.1:8000/integrations/google-drive/folders
   curl -X PUT -H "Content-Type: application/json" \
     -d '{"folder_id": "<folder id>", "folder_name": "<its name>"}' \
     http://127.0.0.1:8000/integrations/google-drive/folder
   ```

5. Drop a receipt (PDF, PNG, JPEG, TIFF, WebP; at most the upload cap) into the folder. Within `poll_interval_s`
   (300 s, a first value) the poller logs `google drive poll: ok, 1 created ...` and the document appears in
   `/documents` with source `drive`. **Poll now** on the Drive screen skips the wait.

`GET /integrations/google-drive` (what the Drive screen shows) gives the connection, its last poll and error class,
the revoke state after a disconnect, and what to do next.

Record the outcome of this first real connect, or what failed, in follow-up 147.

## 4. When something goes wrong

| Status / message | Meaning | Do |
| --- | --- | --- |
| callback answers JSON in the browser; API log "INTAKE_DRIVE_RETURN_URL is not on INTAKE_ALLOWED_ORIGINS" or "return_url is not on an allowed origin" | the return URL names a web origin the API doesn't trust | add the web app's origin to `INTAKE_ALLOWED_ORIGINS`, or set `INTAKE_DRIVE_RETURN_URL` on an allowed one (or empty) |
| Drive screen after the callback, code `browser`, `state` or `expired` | the rows below: another browser, a used or unknown attempt, or one older than 10 minutes | connect again from this browser |
| code `access_denied` / `scope` | consent was refused, or given without the Drive permission | connect again and allow "See and download all your Google Drive files" |
| code `google`, `no_code`, `code_refused` | Google returned an error or no usable authorization code; its own text is not passed on | connect again; the API log has a `google drive callback` line |
| code `unreachable`, `exchange`, `no_refresh_token`, `unconfigured`, `database`, `conflict`, `error` | the code exchange timed out or was refused (`exchange`: check the client file), Google sent no refresh token (remove the app's access, then connect again), no OAuth client (section 2), the database was down, or two callbacks raced | as the screen says; the API log names the error class |
| callback: "this browser did not start the connection" | the binding cookie didn't come back (another browser, cookies blocked, or the API runs with Secure cookies on plain http) | start again from `/connect` in the same browser, with `INTAKE_SESSION_COOKIE_SECURE=false` locally |
| callback: "unknown or already used state" / "expired" | a state works once, for 10 minutes | start again from `/connect` |
| `reconnect_needed` (`InvalidGrant`) | Google refused the refresh token: revoked, or the 7-day Testing expiry | open `/connect` again; the same connection is re-armed |
| `failed` (`FolderNotFound`, `DriveForbidden`, ...) | the dead letter: a poll that can't succeed, or 8 transient failures in a row | fix the cause (folder ID, sharing), then **Retry now** on the Drive screen (or `curl -X POST http://127.0.0.1:8000/integrations/google-drive/retry`) |
| `failed` (`StoreRefused`) | only with `INTAKE_DRIVE_MAX_STORE_REFUSALS_IN_A_ROW` set above 0 (default 0, off; ADR 0024 proposal of 2026-12-30, follow-up 159): the object store or database refused that many files one after another in one poll, a misconfigured store rather than bad files; the file that tipped it is not recorded | fix the store's configuration (the API's object-store keys and the `uploads` bucket), then **Retry now**: retry also forgets the files refused before it |
| `active` with `consecutive_failures` > 0 | transient failures, retried with backoff | nothing; check the poller's log lines |
| `files_refused` > 0 ("file(s) could not be downloaded or stored") | Drive refused those downloads (a 403 that isn't a rate limit, such as an abuse flag or downloads blocked by the owner) or the object store refused them; polling goes on for every other file | fix the file in Drive (or the store's configuration), then `curl -X POST http://127.0.0.1:8000/integrations/google-drive/retry`: retry forgets those files and the next poll tries them again |
| configured: false | no or unusable `google_oauth_client.json` | section 2; the API log names the problem |
| folder list: "Google refused the stored access" (409) | the refresh token was revoked or expired; the poller marks the connection `reconnect_needed` on its next poll | disconnect, then connect again |
| folder list: "couldn't list the folders" (502 or 503) | Google, the network or the database failed this once | **List again**; the API log has a `google drive folders: <error class>` line |
| folder list is empty or lacks the folder | only folders at the top of My Drive are listed, not shared drives or sub-folders; or the list was cut after two pages ("Only the first folders by name are listed") | create the folder at the top of My Drive, or enter its ID or URL instead |
| callback: 429 "too many callback requests" | more than `callback_limit` (20, a first value) callbacks from one address within `callback_window_s` (60 s) in this API process; with `INTAKE_DRIVE_CALLBACK_SHARED` on (off by default; ADR 0024 amendment of 2026-12-28, proposed) also across API processes, counted in `rate_limits` under the tenant the state names | wait the `Retry-After` seconds, then connect again |
| poller exits with code 2 | no or unusable client file in the poller's credentials folder; outside a repo checkout there is no default folder, so set `INTAKE_CREDENTIALS_DIR` or `INTAKE_DRIVE_CLIENT_FILE` | section 2; for Compose, the file must be in `infra/local/credentials/api` before `up` |
| revoke `pending` for long, `consecutive_failures` > 0 | Google's revoke endpoint failed transiently; retried with backoff | nothing; the poller must be running for a revoke to happen |
| revoke `pending`, "the revoke at Google is still pending ... if it has not happened by <time> UTC" | no poller has run the revoke within `INTAKE_DRIVE_REVOKE_WARN_S` (900 s, a first value) of the disconnect | start the poller (section 3) before the deadline shown |
| revoke `expired` (`RevokeDeadline`) | no poller revoked it before the deadline the disconnect fixed (`INTAKE_DRIVE_REVOKE_DEADLINE_S` at that time, 86 400 s by default, a first value): the API or the maintenance worker deleted the token without a revoke | remove the app at [myaccount.google.com/connections](https://myaccount.google.com/connections) by hand |
| revoke `failed` (`RevokeRefused`, `GoogleUnavailable` after 8 tries, `TokenMissing`, `UnexpectedError`) | Google refused the revoke, or it kept failing; the token is deleted anyway | remove the app at [myaccount.google.com/connections](https://myaccount.google.com/connections) by hand |
| revoke `skipped_shared` | the workspace had a Google Sheets export when the poller ran the revoke: both use one OAuth client, and Google's revoke may end the Sheets grant too, so the Drive token was deleted unrevoked | nothing, to keep the export; to remove the access, disconnect Sheets, then remove the app at [myaccount.google.com/connections](https://myaccount.google.com/connections) |
| `failed` with `UnexpectedError` | a poll raised an exception of a class no check expects (a bug, or a Google answer of an unknown shape); the API log names the class | report it; `POST .../retry` re-arms the connection |

## 5. Disconnect

**Disconnect…** then **Confirm disconnect** on the Drive screen (or `curl -X DELETE
http://127.0.0.1:8000/integrations/google-drive`) stops polling at once; imported documents stay. The request makes
no Google call: it queues the revoke (`revoke_status: pending`). The poller then calls Google's revoke endpoint
(`https://oauth2.googleapis.com/revoke`, the token in the form body) with the same timeouts, backoff and dead letter
as a poll, and deletes the stored refresh token. The Drive screen shows **Access revoked at Google** when it is done
(also when Google says the token was already invalid, for example after the 7-day Testing expiry).

If Google refuses the revoke, or it still fails after 8 tries, the token is deleted anyway and the screen says
**Access not revoked: remove it by hand**: remove "Intake (local)" at
[myaccount.google.com/connections](https://myaccount.google.com/connections). Connecting again before the revoke ran
cancels it (`superseded`): the old token is deleted unrevoked, because the new consent may be the same account's and
the revoke could end it too; if you switched to another Google account, remove the old one's access by hand.
That a revoke of one refresh token ends the whole grant is assumed from Google's docs, not yet seen (follow-up 147).

The poller is opt-in (Compose profile `drive`), so a revoke has a deadline (follow-up 174), fixed at the disconnect:
the API stores it on the connection (`revoke_deadline_at`, migration 0034) as the disconnect's time plus its
`INTAKE_DRIVE_REVOKE_DEADLINE_S` (86 400 s by default, a first value, 600 s to 30 days). Changing the setting later
moves only new disconnects: a revoke already queued keeps the deadline it got. Revokes queued before migration 0034 got
the default, 86 400 s after their disconnect. The status shows the deadline (`revoke_deadline_at`; the screen's
**Revoke deadline**), and from `INTAKE_DRIVE_REVOKE_WARN_S` (900 s) after the disconnect it warns that the revoke is
still pending. Past the deadline, with no poller holding the revoke (a revoke a poller has claimed, or put back with a
retry time still ahead, is left to it until that time passes), the stored token is deleted without a revoke at Google
(`revoke_status: expired`, `last_error_class: RevokeDeadline`): by the API the next time the workspace's Drive status
is read or a connection is started (one warning log line and one Sentry dead-letter event), and for every workspace by
the maintenance worker's `drive_revokes` pass, every 5 minutes (`maintenance.DRIVE_REVOKE_EXPIRY_CRON`, a first value;
one warning line per connection and one Sentry event per pass carrying the count). The maintenance worker reads the
stored deadline, not a setting of its own. The screen then says to remove the access by hand. Without the maintenance
worker, a workspace that never opens the Drive screen again keeps the token until a poller runs.
While a Google Sheets export is connected, the revoke is skipped (`skipped_shared`) for that reason: the export uses
the same OAuth client (follow-up 172). A reconnect that lands after the poller already sent the revoke can't stop
it: if Google ends the new grant too, its first poll shows `reconnect_needed`; connect once more.
