# Webhook payloads: what a receiver may assume (follow-up 89)

Events are signed with Standard Webhooks (ADR 0018). The signature proves an event came from Intake; it says nothing
about whether its values are safe. Every receipt value in `data.receipt` was read from a document whose author is
untrusted, and a reviewer's approval doesn't change that.

## Guarantees (enforced in code)
The deliver stage validates the receipt with the receipt schema (`intake_schemas.receipt`) before sending it
(`intake_api.deliver._receipt_json`), so these hold for every event, reviewed or not, and for receipts stored before
the rules existed:
- **Strings or null.** Every receipt value is a JSON string as printed, or `null`. Amounts are not numbers: parse them
  yourself.
- **Bounded.** An item name is at most 256 characters; every other value at most 64 (`MAX_NAME_CHARS`,
  `MAX_VALUE_CHARS`; first values, not measured). A receipt with a longer value is not sent: its delivery fails.
- **Plain text.** No control characters (C0, C1: no terminal escapes; a line break becomes a space), no Unicode format
  characters (bidi embeddings, overrides, isolates and marks, zero-width spaces, the BOM, tag characters) and no line or
  paragraph separators. Zero-width non-joiner and joiner (U+200C, U+200D) are kept: some scripts and emoji need them.
  `apps/api/tests/test_adversarial_values.py::test_a_webhook_receipt_is_plain_text_whatever_was_stored`.
- **No NUL and no lone surrogates** (Postgres can't store them; refused at the schema).

## Not guaranteed: neutralise these yourself
- **Spreadsheet formulas.** A value may start with `=`, `+`, `-` or `@` (an item name like
  `=HYPERLINK("…","REFUND")` is kept as printed, and a negative amount starts with `-`). Prefix such cells with `'` or
  write them as text before a spreadsheet opens them. Intake's Google Sheets export is built to do this for
  its own rows; a receiver of the webhook gets the value unchanged.
- **Markup.** `<`, `>`, `&` and quotes are kept: escape values before rendering them as HTML.
- **Instructions.** A value can be text written to steer an LLM ("ignore previous instructions"). Never pass values to
  a model as instructions; quote them as data.
- **Lookalikes.** Letters from other scripts that look like Latin ones (Cyrillic О in a name) are kept as printed.
  Lookalike *amounts* (a letter or another script's digit among the digits) never pass the rules on their own, but a
  reviewer can approve one.
