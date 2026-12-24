# Research: JSON Schema subset for structured outputs (Ollama and Gemini)
Date: 2026-12-24 | Feeds: 1.5 receipt schema (ADR 0014, "Schema source") | Status: research note

## Question
Which JSON Schema form does both Ollama's `format` and the Gemini API's structured output accept, so that
`intake_schemas.receipt_json_schema()` can be sent to either one unchanged? In particular: `anyOf` with null,
`$ref`/`$defs`, `title`, `additionalProperties`.

## Bottom line
- **Use Gemini's `responseJsonSchema`, not the older `responseSchema`.** `responseSchema` takes an OpenAPI 3.0
  subset object with `nullable` and no `additionalProperties` field [2]. `responseJsonSchema` takes JSON Schema,
  including `anyOf`, `type: "null"` and `additionalProperties` [1][3].
- **Nullability as `anyOf: [{"type": "string"}, {"type": "null"}]`.** Gemini documents `anyOf` and `"null"`
  [1][3]. Gemini warns that `anyOf` is ignored when a sibling `type` is set, so no `type` goes next to it [1].
  Ollama's own docs use Pydantic `str | None` fields [4], and Pydantic emits them as this `anyOf` form.
- **Inline `$defs`.** Gemini documents `$ref` only for recursive schemas [1][3]. llama.cpp's converter lists
  "nested `$ref`s are broken" [5]. A forum thread reports HTTP 400s for `anyOf`/`$ref` at the root of a
  `responseJsonSchema` [6]. Our schema is not recursive, so inlining costs nothing.
- **Drop `title` and `default`.** Gemini accepts `title` [1], but it adds tokens and no information. `default`
  is not among the documented keywords [1]. Both providers ignore unknown keywords silently [1][5], so a
  keyword we rely on could be dropped without an error. Hence the allowlist test.
- **Keep `additionalProperties: false` and list every property in `required`.** Gemini documents
  `additionalProperties` [1][3]. llama.cpp defaults it to false anyway [5]. Required-but-nullable makes the
  model emit every key, with an explicit null when a value is absent.
- **Allowlist used:** `type`, `properties`, `required`, `items`, `anyOf`, `description`, `additionalProperties`.

## Findings
- Gemini structured outputs page [1] lists types string, number, integer, boolean, object, array and null. Null
  is allowed by putting `"null"` in a type array. Keywords documented: `title`, `description`, `properties`,
  `required`, `additionalProperties`, `enum`, `format`, `minimum`, `maximum`, `items`, `prefixItems`,
  `minItems`, `maxItems`, `anyOf`, `oneOf` (treated like `anyOf`), `allOf` (ignored), and `$ref` (in a
  recursive example). The page says unsupported properties are ignored and very large or deeply nested schemas
  may be rejected. Gemini 2.0 needs an explicit `propertyOrdering`; later models keep schema key order.
- Gemini API reference [2]: the `Schema` object behind `responseSchema` is "a select subset of an OpenAPI 3.0
  schema object". It has `nullable`, `anyOf`, `title` and `propertyOrdering`, but no `additionalProperties`.
- Google's announcement (2025-11-05) [3] lists the JSON Schema keywords added with `response_json_schema`:
  `anyOf`, `$ref`, `minimum`/`maximum`, `additionalProperties` with `type: 'null'`, and `prefixItems`.
- Ollama docs [4] say to pass a JSON schema in `format`. They give no list of supported keywords.
- llama.cpp grammar README [5] lists these limits of its converter: properties can't be mixed with
  `anyOf`/`oneOf` in one type; nested `$ref`s are broken; `minimum`/`maximum` work only for integers;
  unsupported features are skipped silently.

## Sources (all accessed 2026-12-24)
1. https://aistudio.google.com/docs/structured-output (redirected from
   https://ai.google.dev/gemini-api/docs/structured-output)
2. https://aistudio.google.com/api-reference/generate-content (redirected from
   https://ai.google.dev/api/generate-content)
3. https://blog.google/technology/developers/gemini-api-structured-outputs/
4. https://docs.ollama.com/capabilities/structured-outputs
5. https://github.com/ggml-org/llama.cpp/blob/master/grammars/README.md
6. https://discuss.ai.google.dev/t/v1beta-responsejsonschema-root-anyof-ref-support-and-http-400-diagnostics/198381
   (seen as a search result only; not read; no official answer)

## Confidence / what I could not verify
Medium. Neither provider was called. Acceptance is inferred from the docs, not tested; the first
real Ollama and Gemini calls in 1.5 are the test. I could not find out which grammar converter Ollama
uses today. Its repository tree has an xgrammar path under `mlxrunner/`, and I did not confirm
which converter its GGUF runner uses. Ollama documents no keyword list. So the claim that Ollama accepts `anyOf` with null rests on its Pydantic examples, not on
a spec. Gemini docs give no per-model keyword table. They don't say whether `description` next to
`anyOf` is honoured.
