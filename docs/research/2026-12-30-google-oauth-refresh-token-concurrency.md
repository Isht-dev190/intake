# Research: Google OAuth refresh tokens under concurrent use, and rotation
Date: 2026-12-30 | Feeds: follow-up 317 (and 308), 6.2 Drive intake (ADR 0024), 6.5 Sheets export (ADR 0025) |
Status: research note

## Question
The Drive folder list and the Drive poller can refresh the same stored refresh token at the same moment
(`drive._refresh`, `drive._store_refresh_token`). Does Google rotate refresh tokens (return a new one on a refresh
and retire the old one)? Does it document what happens when one refresh token is used by two refreshes at once, or
used again after a refresh? And does the code's race handling match what Google documents?

## Bottom line
- **Google documents no rotation.** The web-server guide's one sample refresh response (in "Refresh an access token
  (offline access)", HTTP/REST; it is the sample labelled "when DPoP is used", and the section has no plain one)
  lists `access_token`, `expires_in`, `scope` and `token_type`, with no `refresh_token` [2]; its code-exchange
  samples do carry one. It says to "save refresh tokens in long-term storage and
  continue to use them as long as they remain valid" [2], and that a refresh token is valid "until the user revokes
  access or the refresh token expires" [2]. A third-party survey checked against provider docs in August 2026 puts
  Google in its "no rotation" group [5]. RFC 6749 lets a server issue a new refresh token on refresh ("MAY") and,
  if it does, revoke the old one [4]; Google's docs don't say it does either.
- **Google documents nothing about concurrent or repeated use** of one refresh token: not on its OAuth overview [1],
  the web-server guide [2] or the best-practices page [3]. With no rotation, the reading is that two refreshes with
  the same token both get an access token and the token stays valid. That is an inference from [1]–[3], not a
  statement in them.
- **What does invalidate a refresh token** [1][2]: the user (or an admin, or "an automated process" [3]) revokes
  access; six months unused; a password change when the token carries Gmail scopes; the 100-live-tokens limit per
  Google Account per OAuth client ID, where "creating a new refresh token automatically invalidates the oldest
  refresh token without warning" [1] (new tokens come from new consents, so repeated connects, not refreshes, can
  hit it); a time-based grant's end; a Testing-status app with an external user type, whose tokens last 7 days
  unless only basic profile scopes are asked for [1]; and a Workspace session-control policy, which fails with
  `invalid_grant` "similar to what would happen if the refresh token was revoked", told apart by `error_subtype` [1].
  Revoking an access token revokes its refresh token too, and revocation "might take some time" to take full
  effect [2].
- **`invalid_grant` on a refresh** means the token "may have expired or has been invalidated", or the account was
  deleted or disabled; the documented fix is to authenticate the user again [2].

## Does the Drive race handling match?
Yes, as far as Google documents anything; parts of it guard a case Google doesn't describe.

- **No rotation (the documented case).** A refresh grant without a `refresh_token` stores nothing
  (`drive.py`, `if grant.refresh_token is not None:  # Google rotated it`, in the folder list and the poller), so
  the stored token stays the one Google says to keep using. Two refreshes at once both succeed; neither path writes.
  This matches [2].
- **Rotation (RFC 6749's optional case [4], not documented by Google).** `_store_refresh_token` stores a returned
  token only if the stored one is still the token that refresh sent (compare-and-swap), and `_refresh` retries once
  with the stored token when Google refuses a token that another refresh has meanwhile replaced
  (`tests/test_drive_token_race.py`: `test_the_folder_list_retries_once_with_a_token_stored_meanwhile`,
  `test_a_poll_whose_token_was_superseded_retries_instead_of_asking_to_reconnect`, and the negatives
  `test_the_folder_list_refused_with_the_stored_token_unchanged_is_a_409`,
  `test_a_poll_refused_twice_still_asks_to_reconnect_and_retries_only_once`). Following RFC 6749 §6, a client that
  receives a new token "MUST discard the old refresh token" [4]; keeping the first stored one is a defensible choice
  when the server may revoke old ones, but which of two rotated tokens Google would keep valid is not documented,
  so "the first store wins" rests on no Google statement. Under the documented behaviour this code never runs.
- **`invalid_grant` as `reconnect_needed`.** Every documented cause of `invalid_grant` on a refresh needs a person to
  sign in again [1][2], so sending the connection to `reconnect_needed` with no retries matches. The code reads only
  `error` (`drive._token_error`), not `error_subtype`, so a session-control refusal reads as a revoked grant; the
  remedy is the same (connect again) [1], only the status text can't say which.
- **The remaining window** in follow-up 317 (a refusal that arrives before the other refresh stores its token reads
  as a revoked grant) exists only if Google rotates and revokes, which it doesn't document.

## The Sheets export
`intake_api.sheets` refreshes the same way but stores a returned token differently. Its exporter refreshes once per
run, under the target's lease, and a returned `refresh_token` is written by `Exporter._store_rotated`: an
`UPDATE` of that token row by its ID, with no compare-and-swap on the token it sent. A reconnect inserts a new
token row and the next claim keeps only the newest, so a late write can't overwrite a newer connect's token. Under
Google's documented behaviour (no rotation) `_store_rotated` never runs and nothing here matters. If Google ever
rotated (and retired the old token, as RFC 6749 allows [4]):

- two refreshes of one row at once (an exporter whose lease ran out while another claimed the target) would end
  with the last writer's token stored, which may be the one the server retired first; Drive's compare-and-swap keeps
  the first stored instead;
- a refresh refused as `invalid_grant` because another refresh had just replaced the token goes straight to
  `reconnect_needed` (`Exporter._reconnect`): unlike Drive's `_refresh`, it does not re-read the stored token
  and try once more, so a person would be asked to connect again for a race.

The lease makes the overlap rare (one exporter works a target at a time until its lease ends). The code is left as
it is; the rotation case is unverified for Drive and Sheets alike (308).

## Sources (all accessed 2026-12-30)
1. https://developers.google.com/identity/protocols/oauth2 (Google: "Using OAuth 2.0 to Access Google APIs",
   sections on refresh token expiration and limits)
2. https://developers.google.com/identity/protocols/oauth2/web-server (Google: "Using OAuth 2.0 for Web Server
   Applications": refreshing an access token, its HTTP/REST sample response, `invalid_grant`, revocation)
3. https://developers.google.com/identity/protocols/oauth2/resources/best-practices (Google: OAuth 2.0 policies and
   best practices: handling revoked or expired refresh tokens)
4. https://www.rfc-editor.org/rfc/rfc6749.html §5.1 (`refresh_token` OPTIONAL in a token response) and §6
   ("The authorization server MAY issue a new refresh token, in which case the client MUST discard the old refresh
   token and replace it with the new refresh token. The authorization server MAY revoke the old refresh token after
   issuing a new refresh token to the client.")
5. https://workos.com/blog/refresh-token-behavior-across-fourteen-providers (WorkOS, 2026-08-31: a survey "verified
   against provider documentation in August 2026"; secondary, it cites [1] and ran no tests)

Every quote above was checked word for word against the pages on 2026-12-30 (a second fetch reading each page in
full, at offsets): all confirmed. [1] also has the variant "Save refresh tokens in secure long-term storage and
continue to use them as long as they remain valid." The RFC quotes are from rfc-editor.org's HTML. No project data
was sent; no Google endpoint was called.

## Confidence / what I could not verify
Medium on "no rotation": Google's one sample refresh response has no `refresh_token` and its guidance is to keep
using the stored one [2], and a secondary survey agrees [5], but no Google page says in words that refresh tokens are
never rotated, and that sample is the DPoP one: a plain (non-DPoP) refresh response is not shown. Low on concurrent use: Google documents nothing about two refreshes with one token at once or about refreshes
per token per second, so "both succeed" is an inference. Not seen on a real account: no real connect has been made
yet (follow-up 147), so neither rotation nor a concurrent refresh has been observed; the first real connect and a
pair of overlapping refreshes against it would settle both.
