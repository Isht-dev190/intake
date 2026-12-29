# Research: the string formats of Google API keys and OAuth tokens, for log redaction
Date: 2026-12-30 | Feeds: follow-up 158 (`intake_api/logs.py` `SECRET_PATTERNS`, `apps/web/src/lib/sentry-scrub.ts`) | Status: research note

## Question
The redaction backstop holds four Google shapes: standard API keys (`AIza` and 35 characters), OAuth access
tokens (`ya29.`), OAuth refresh tokens (`1//`) and a newer key form (`AQ.` and 20 or more characters, added after it
was seen once). Does Google's own documentation state these formats, so the patterns can be narrowed to them?

## Bottom line
- No. Google's documentation states none of the four formats as a guarantee. The patterns stay wide (failing safe:
  a pattern that over-matches only redacts more), and the one fixed-length pattern, `AIza` plus exactly 35
  characters, was widened to 35 or more, so a longer key would be redacted whole instead of leaving its tail.
- Google documents two kinds of Gemini API key, "standard" and "authorization (auth)" keys, and says Google AI
  Studio creates every new key as an auth key starting 2026-05-28 ("Starting May 28, 2026, all new API keys created
  in Google AI Studio are automatically created as auth keys") [1]. It gives no prefix, length or character set for
  either. The `AQ.` form being an auth key is what developers report [5], not what Google states.
- Google's "Manage API keys" page calls the key string "an encrypted string" and shows one example that is `AIza`
  and 35 more characters [2]. It states no length or alphabet, and no other prefix.
- OAuth access and refresh tokens are documented as opaque (a proprietary format that can't be inspected), with size
  limits of up to 2048 bytes for access tokens and 512 bytes for refresh tokens, which "Google reserves the right to
  change ... within these limits" [3][4]. The `ya29.` and `1//` prefixes appear in no Google page read for this note.

## What changed in the code
- `AIza[0-9A-Za-z_-]{35}` became `AIza[0-9A-Za-z_-]{35,}` in both copies, so a longer key is redacted whole.
- The two copies now behave alike (review of 2026-12-30). Before, Python's `\b` and `\s` were Unicode-aware and
  JavaScript's were not, so `éAIza…` was redacted on the web and not in the API.
  - Every Python pattern is compiled with `re.ASCII`. JavaScript's `\b` and its case folding without the `u` flag
    are ASCII-only already, so `?\u212Aey=` (a Kelvin sign) is not a `key=` parameter in either copy.
  - Whitespace is spelled `[ \t\n\r\f\v]` in both copies, which is Python's ASCII `\s`. JavaScript's own `\s` would
    also take Unicode spaces.
  - No anchor before `AIza` or `ya29.`. A word boundary missed a URL-encoded value such as `%3DAIza…`, where a
    letter comes just before the prefix. A letter before the prefix is now redacted with it, failing safe.
  - Before `1//` and `AQ.`, the anchor is "not after a letter or digit, unless after a percent-escape":
    `(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2}))`. So `FAQ.…` and `page11//…` stay as they are, while `%3DAQ.…`,
    `_AQ.…` and `éAQ.…` are redacted. The lookbehinds need Safari 16.4 or later, which is Next.js 16's own floor.
- One case list, `apps/api/tests/data/redaction-cases.json`, is run by both `apps/api/tests/test_logs.py`
  (`logs.redact`) and `apps/web/scripts/sentry.test.mjs` (`redactSecrets`, the pattern pass `cleanText` starts
  with). Each case's expected output is checked in both copies, and a second pass over it must change nothing. In
  the file, `<c*n>` stands for c repeated n times, so it holds no secret-shaped literal; every value is made up. The
  CI path filter runs the web job when that file changes.
- A one-off differential check on 5,000 random strings built from the patterns' prefixes, separators, escapes and
  non-ASCII letters: the two copies gave the same output for every string (2,418 of them redacted). The check
  script was not kept.

## Sources (all accessed 2026-12-30)
1. Google AI Studio, "Using Gemini API keys" (https://ai.google.dev/gemini-api/docs/api-key redirects here):
   https://aistudio.google.com/docs/api-key
2. Google Cloud, "Manage API keys": https://docs.cloud.google.com/docs/authentication/api-keys
3. Google Cloud, "Token types": https://docs.cloud.google.com/docs/authentication/token-types
4. Google Identity, "Using OAuth 2.0 to Access Google APIs" (token size limits):
   https://developers.google.com/identity/protocols/oauth2
5. Not Google documentation, only for what developers report: Google AI Developers Forum threads on `AQ.` keys, for
   example https://discuss.ai.google.dev/t/my-account-only-generates-aq-keys/170801 and
   https://discuss.ai.google.dev/t/new-api-keys-generated-with-aq-prefix-dont-work-with-rest-endpoint/176177

## Confidence / what I could not verify
- High that the four Google pages above state no prefix or format for keys or tokens beyond what is quoted here
  (read through a fetch tool that summarises pages, so a sentence in a part it skipped could be missed).
- Not verified: the actual alphabet and length of `AQ.` auth keys (Google does not publish them; the forum posts are
  anecdotes), whether `ya29.` and `1//` are still the prefixes in use, and whether any key or token can contain a
  character outside `[A-Za-z0-9._-]`. A value with such a character would be redacted only up to it; the `Bearer`
  pattern and the query-parameter pattern still cover the usual places a token travels.
- Gaps left in both copies, the same in each (some are cases in the shared list):
  - A refresh token URL-encoded as `1%2F%2F…` matches no pattern. Only a credential-named query parameter after
    `?` or `&` covers it.
  - `Bearer` followed by a no-break space or a `%20`-encoded space is not redacted by the `Bearer` pattern.
  - An `AIza` key one character short of the example length, or an `AQ.` or `1//` value under 20 characters,
    is left alone. Those floors are kept to avoid redacting ordinary text.
  - The URL and path cutting that runs after redaction (`observability._URL` and `_PATH_TAIL` in the API, `URL`
    and `PATH_TAIL` in `sentry-scrub.ts`) is not in the shared list and still uses `\b` and `\s`, so the two
    copies may differ there on non-ASCII text.
