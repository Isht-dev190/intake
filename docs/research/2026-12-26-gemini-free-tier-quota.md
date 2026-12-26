# Gemini API free-tier daily quota for `gemini-3.6-flash` (2026-12-26)

Why: the first Gemini image-mode Eval 0 attempt (registry row "(no record) eval attempt 2026-12-26") stopped on
HTTP 429. The size of the quota decides whether a 30 x 3 run fits in a day.

## What was observed
One request, sent by the lead on 2026-12-26 after the attempt stopped, to
`POST https://generativelanguage.googleapis.com/v1beta/models/gemini-3.6-flash:generateContent` with this project's
free-tier key (no billing account) and a five-token text prompt (`ping`, no document content). The reply was
HTTP 429, `error.status` `RESOURCE_EXHAUSTED`. The structured fields of its `error.details`, as printed by the
lead's script (the free-text message is not reproduced):

| Field | Value |
|---|---|
| `google.rpc.QuotaFailure` violation `quotaMetric` | `generativelanguage.googleapis.com/generate_content_free_tier_requests` |
| `quotaId` | `GenerateRequestsPerDayPerProjectPerModel-FreeTier` |
| `quotaDimensions` | `location: global`, `model: gemini-3.6-flash` |
| `quotaValue` | `20` |
| `google.rpc.RetryInfo` `retryDelay` | `74808s` (about 20.8 h) |

The error message pointed to https://aistudio.google.com/docs/rate-limits and
https://aistudio.google.com/rate-limit (neither opened for this note).

## What this is and isn't
- It is the vendor's statement about this project's limit for one model on one day, read from its own error body.
  It is not our measurement, and no number in it is a result of ours.
- The body was printed to the console, not saved: this note is the record of it. A later quota stop writes the quota
  id and retry delay into a failure record (`docs/runs/stopped-eval-*.json`, follow-up 175), but not `quotaValue`.

## Confidence / what I could not verify
- High that the reply said this on 2026-12-26 for this project and model.
- Not verified: whether the limit is the same for other models (the quota is per model) or other projects, whether
  Google changes it, and whether 429 replies or failed calls count against it. The AI Studio rate-limit page, which
  should list each model's limits for the signed-in project, was not opened (it needs the maintainer's sign-in).
