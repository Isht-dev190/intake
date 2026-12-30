# Runbook: parse sandbox health

Two Compose services do the parsing (ADR 0010): `parser`, the untrusted Docling parser on the internal `parse`
network only, and `parse-driver`, the trusted parse-stage worker (`intake-worker parse`) on both networks. Config:
`compose.yaml`; the parser's supervisor: `apps/parser/src/intake_parser/supervisor.py`. Run the commands from the
repo root.

## Is it up?

1. `docker compose ps parser parse-driver`: `parser` should be `Up ... (healthy)`. Its healthcheck calls its own
   `GET /healthz` every 10 s (`compose.yaml`). `parse-driver` has no healthcheck; `Up` is all Compose shows.
2. The driver can reach the parser (the only peer it is allowed):
   ```sh
   docker compose exec -T parse-driver python -c "import urllib.request as u; print(u.urlopen('http://parser:8080/healthz', timeout=5).read().decode())"
   ```
   prints `{"status":"ok"}` (the same check as `test_the_parser_answers_its_driver`). `GET /ready` answers 503 while
   a document is being parsed (one at a time) and 200 when idle.
3. Restarts: `docker inspect -f '{{.RestartCount}} {{.State.StartedAt}}' intake-parser-1`. The supervisor exits
   on purpose when the cleanup after a document fails or finds anything left (fail closed), and Compose restarts it
   (`restart: unless-stopped`). A rising count means documents are leaving something behind: read
   `docker compose logs --tail 200 parser`.
4. Documents stuck at `received`: `GET /runs/stages?stage=parse` (their runs and `error_class`) and
   `docker compose logs --tail 200 parse-driver`.

## Is it still locked down?

`cd apps/api && uv run --no-sync pytest tests/test_parse_sandbox.py -q` checks the running containers from the
outside (skipped when the parser is not running): the parser runs read-only, non-root children, only SETUID, SETGID
and KILL for the supervisor, no network but the internal one, no route to the host, no outside DNS, no IPv6, the
committed environment allowlist, and the driver as its only peer, listening on no port. It also fails when the
parse-driver image is older than the `intake_api` source (`test_the_driver_runs_the_current_source`).

The parser's own tests run inside its image, as CI does (`.github/workflows/ci.yml`, job `parser`):
`docker compose -f apps/parser/compose.test.yaml build parser-test`, then
`docker compose -f apps/parser/compose.test.yaml run --rm parser-test -q -rA` (network off, the Compose restrictions).
A test that runs child code in its own (root) process must remove what it writes in `/tmp` itself, before it runs
the supervisor: the scrub helper runs as the children's user and cannot, and the supervisor's cleanup then recycles
(`test_child_images.root_scratch`). The test stage installs the dev group (pytest, ruff, mypy) on top of the
runtime's virtualenv, so a source change reruns that step, but from BuildKit's uv cache mount: a source-only rebuild
of `parser-test` downloads nothing (checked 2026-12-28). Only the first build, a lock change or a pruned builder
cache (`docker builder prune`) fetches the dev wheels again, about 27 MiB from PyPI. The runtime image downloads
nothing on a source-only change either (the apt, `uv sync` and model-fetch layers stay `CACHED`).
To skip the rebuild while iterating, run the existing `intake-parser:test` image with the changed files mounted
read-only over the installed package and the tests (from the repo root; on Git Bash prefix `MSYS_NO_PATHCONV=1`):
`docker compose -f apps/parser/compose.test.yaml run --rm -v "$PWD/apps/parser/src/intake_parser:/opt/venv/lib/python3.12/site-packages/intake_parser:ro" -v "$PWD/apps/parser/src:/src/src:ro" -v "$PWD/apps/parser/tests:/opt/tests:ro" parser-test -q -rA`
(for the type check, `--entrypoint python` before `parser-test` and `-m mypy --cache-dir=/dev/null` in place of
`-q -rA`). Rebuild before you count a result: a change to the lock file or the Dockerfile needs it anyway.

## Why did a parse fail?

Each failure the driver can tell apart has its own class (`intake_api.parse`, follow-up 144). The class is the stage
run's `error_class` (`GET /runs/stages?stage=parse`), and the driver logs one line per failed attempt:

```sh
docker compose logs --no-color parse-driver | grep '"parse failed:'
```

with `error_class`, `parse_detail` (bounded, content-free: fixed text, numbers and schema field names), `parser_status`
(the parser's HTTP status, or null) and `parse_elapsed_ms`, plus the usual `document_id`, `stage` and `run_id`. The
parser's own reply text is never logged or stored: it is untrusted and could quote the document. Runs before this change
recorded only `PermanentError` or `RuntimeError`; the job's `job_error` line from Procrastinate carries the message.

| `error_class` | Meaning | Retried | Do |
|---|---|---|---|
| `UploadUnreadable`, `UploadHashMismatch` | the stored upload is missing, corrupt or not this document's | no | `docs/runbooks/dead-letters.md` |
| `ParseInputTooLarge` | 413: empty, or over `INTAKE_PARSER_MAX_BYTES` | no | leave dead |
| `ParseUnsupportedType` | 415, or 422 from a child with no reader for the type | no | leave dead |
| `ParseUnreadableDocument` | 422: Docling could not convert it, or it has no pages (`parse_detail` says which) | no | leave dead; keep the file for a bug report, unopened on the host |
| `ParseTooManyPages` | 422: over `MAX_PAGES` (25) pages, a PDF's or an image's frames, refused before any page is read (`+child.8`, follow-up 362) | no | leave dead; split the document, or raise `MAX_PAGES` in `child.py` and `parse.py` together after a probe (below), keeping `STORED_MAX_PAGES` at least as large |
| `ParseRefused` | 422 with a reason the driver doesn't know | no | compare the parser's and driver's versions (the child's reasons are listed in `parse.py`) |
| `ParseOutputInvalid` | the reply failed the schema; `parse_detail` names the error types and fields (`?` is an unknown key) | no | a parser bug or a bound too tight: compare with `parse.py`'s bounds |
| `ParsePageImageTooLarge` | the reply was refused only because page images exceed `MAX_IMAGE_B64_CHARS` | no | see below |
| `ParsePageImageInvalid`, `ParseOutputTooLarge`, `ParseOutputMalformed`, `ParserRedirected` | the reply broke the driver's bounds or framing; a redirect is also logged as an error | no | a redirect means the parser is not the code we built: treat as an incident |
| `ParseTimedOut` | 504: the supervisor killed the child at `INTAKE_PARSER_TIMEOUT_S` | yes | the table below |
| `ParseChildKilled` | 500, the child died of SIGKILL during the parse: the supervisor never sends it then, so usually the kernel's OOM killer at the parser's `mem_limit` | yes | `docker events --since 2h --filter container=intake-parser-1 --filter event=oom` confirms an OOM kill |
| `ParseChildFailed` | 500, another exit code or signal (`parse_detail`) | yes | `docker compose logs parser` (stderr is withheld; only its size is logged) |
| `ParseChildOutputTooLarge`, `ParserRecycling`, `ParserHttpError`, `ParserConnectionLost` | 502 output over the supervisor's cap; 502 cleanup failed; any other status; the connection broke (container restart) | yes | check the restart count (above) |
| `ParseDriverTimedOut` | the driver's own bound on one parse (`INTAKE_PARSER_TIMEOUT_S` of the driver, `ParserClient.timeout_s`) | yes | the parser is slower than the driver allows |
| `ParserNotReadyError` | the parser stayed busy or down: a deferral, not an attempt | deferred | the parser's health, above |

Seen so far (`eval-20261226-081234-447-91ec`, read back from the container logs on 2026-12-26): its three dead
documents were not a time or memory limit. The only three dead parse jobs of that run (jobs 402, 405 and 408, 08:05 to
08:08 UTC; matched to the run by time and count, not by document ID) ended in `PermanentError: parser response failed
validation: 1 errors (string_too_long)`, and the parser's log shows it had answered each (`parsed in 82621 ms`, 69536
and 52474 ms, with 23146402, 20065362 and 18641612 bytes out; the 27 other replies of that window, 575909 to 16521643
bytes, passed). The old message did not name the field; replies that size point at a page image over
`MAX_IMAGE_B64_CHARS` (16777216 characters), which now shows as `ParsePageImageTooLarge`. A re-run would confirm it.
Follow-up 144 has the options.

Since parser version `...+child.2` (follow-up 144, 2026-12-27) the child fits every page image under half of
`MAX_IMAGE_B64_CHARS` (`PAGE_IMAGE_B64_BUDGET`), and all of a document's images under half of `MAX_RESPONSE_BYTES`
(`DOC_IMAGE_B64_BUDGET`), downscaling with the aspect ratio kept; an image's page image is the photo at its own size,
no longer twice it. A `ParsePageImageTooLarge` from that version on is a parser bug: compare the two constants in
`apps/parser/src/intake_parser/child.py` with `parse.py`'s bounds.

Since `+child.6` (follow-up 322) a reply page says when its image is not the one rendered, in `image_note`
(`parse.ImageNote`): `{"action": "scaled", "reason": "over_budget", "scale": 0.42}` (shrunk to fit, both sides by
`scale`) or `{"action": "dropped", "reason": ...}` (no image: `over_budget`, no size tried fit; `unreadable`, an image
input's frame failed to open; `not_rendered`, Docling gave the PDF page none). The driver keeps it out of the stored
layout (byte for byte as before) and records it in the artefacts' metadata: every page's note in the `parsed_text` and
`layout` artefacts' `page_image_notes` (keyed by page number, so a dropped image, which has no `page_image` artefact,
shows there), and a scaled page's in its `page_image` artefact's `image_note`. Replies from older parsers have no
notes: a missing `page_image` artefact is then the only trace.

**Rollout order for `+child.6`.** The driver's reply model is strict (`extra="forbid"`): a driver older than this
tree refuses a `+child.6` reply (`ParseOutputInvalid` at `pages.*.?`), and every PDF and image upload goes dead at
parse. Deploy the driver and API image first (`parse-driver`, `api` and the workers, one `intake-api` image), then the
parser. To roll back, roll the parser back first, then the driver: a new driver reads an old parser's replies, never
the other way round, with one exception since follow-up 362: a driver from that change on refuses an older parser's
reply of 26 to 50 pages (below).

**Page bound (`+child.8`, follow-up 362).** A new parse stops at 25 pages: `MAX_PAGES` is 25 in `child.py` and, for a
live reply, in `parse.py` (`ParseResponse`). What is already stored stays readable up to the old bound of 50
(`parse.STORED_MAX_PAGES`): stored layouts (`validate.layout_of`, `GET /documents/{id}/layout`), the page-image route
(`/pages/{n}/image` takes 1 to 50), the eval's cached replies (`StoredParseResponse`) and the web's copies
(`STORED_MAX_PAGES` in `apps/web/src/lib/pageImage.ts` and `field-boxes.ts`). 25 is a first value from three probes,
parser image built at 77a5d67 and parse-driver image at f44a03a, on one dev machine, text-only synthetic pages, one
run per size: a 50-page PDF ran into the 120 s limit (`ParseTimedOut`, `parse-pages-20261229-235251-540-32bd`), 25
pages parsed (`parse-pages-20261229-235457-377-0de4`), and 10 (`parse-pages-20261229-235607-634-a07b`); quote the
times and memory from those records. Scanned (OCR) pages are not measured and may be slower. Docling counts a
document's pages when it opens it and refuses one over its `max_num_pages` whole, before it builds a pipeline or
loads a page (it never parses the first pages of a longer one). The child names that refusal `too many pages` from
Docling's own input check (`child.refused_page_count`: the document marked invalid with more than `MAX_PAGES`
pages, not the error's text), and counts an image's frames itself before Docling (`child._original_input`). Before
`+child.8` the same refusal reached the driver as `ParseUnreadableDocument` (`conversion error`). To check a
change: `python scripts/probe_parse_pages.py --pages 25` must pass, and
`python scripts/probe_parse_pages.py --pages 26 --expect too_many_pages` must pass too (the driver's class is
`ParseTooManyPages`, inside a quarter of the time limit; the probe refuses that mode at 25 pages or fewer).

Rollout of this change: rebuild the parser and the `intake-api` image together. Between the two, 1 to 25 pages
parse as before, and a 26- to 50-page document goes dead either way, only under another class:
- **driver first** (new driver, `+child.7` parser): the old parser still parses it (a long one can run into the 120 s
  limit first, `ParseTimedOut`, retried), then the new driver refuses its reply (`ParseOutputInvalid`, permanent);
  over 50 pages, the old parser's refusal is still `ParseUnreadableDocument`;
- **parser first** (old driver, `+child.8` parser): the new parser refuses it fast as `too many pages`, which the old
  driver does not know: `ParseRefused` (permanent).
After both are rolled out, retry such a document (`docs/runbooks/dead-letters.md`) to see `ParseTooManyPages`; it
stays dead. Rolling back has the same window in reverse.

## Which parser read it?

The artefacts' `producer` is
`docling-<docling>+models.<manifest digest>+child.<revision>+src.<child.py digest>+tess.<tessdata digest>` (about 75
characters; the driver keeps a producer to 100); their metadata `parser.ocr` names Tesseract, its languages and, for
images, the OCR mode and which copy OCR read. `child.CHILD_REVISION` goes up by hand whenever the child can answer
differently for the same document; the `src.` part is the first 12 hex digits of the SHA-256 of the running
`child.py` itself (`child.source_digest`, line endings normalised to LF), so any edit to the child is a new version
even if nobody bumps the revision; the `tess.` part is a SHA-256 over the Tesseract data in the image
(`child.tessdata_digest`, computed per document: the apt line pins no package version). Stored text and the eval's
parse cache therefore never mix two readings, and the eval refuses a parse whose `src.` is not the checked-out
`child.py` (a stale image; `docs/evals/running.md`). To see which source a running image has:
`docker compose exec parser python -I -B -c "from intake_parser import child; print(child.source_digest())"` (`-I`: never import from the children's writable `/tmp`). `+child.2`
was the first cut of follow-up 144 and was never committed; `+child.3` is its reviewed form (`+src.` since the
review's fixes); `+child.4` marks PDF text a person can't see (below).

Image inputs (PNG, JPEG, TIFF, WebP; since `+child.2`) are read differently from PDFs:

- The file is opened only with the Pillow decoder of its declared type (`child.PILLOW_FORMATS`: a PCX or TGA sent as
  `image/png` is never decoded here) and converted as Docling converts images (`to_rgb`: transparency flattened onto
  white, 16-bit samples scaled to 8 bits). Then OCR runs on a grayscale, autocontrasted, EXIF-upright copy
  (`/tmp/ocr-input.tiff`, same pixel size and dpi as the original, so word boxes are in the same page coordinates),
  over the whole page (`OcrMode.FULL_PAGE`) as one block of text (Tesseract `--psm 6`), at the image's own resolution
  or above (`ImageInput.ocr_scale`: small photos are upscaled up to 3x, Docling's default, large ones are not), and
  never at a raster over Docling's `max_image_pixels` (89478485), whatever the dpi (a 10 x 1000 dpi file would
  otherwise make one side 100 times longer).
- When that copy can't be made (several frames, another format than declared, unreadable, over the pixel bound, an
  unusable dpi) Docling reads the original with its own image allowlist and refuses what it refuses, as before;
  `parser.ocr` then says `original image` instead of `grayscale copy`. A multi-frame TIFF is read this way, page by
  page. The original is first sized from its frames' headers, opened as Docling opens it (`child._original_input`),
  so the OCR raster cap holds on this path too: frames whose header or dpi can't be read are left out (Docling's
  page loader fails on them the same way), and a file none of whose frames can be sized (a format outside Docling's
  allowlist, or a TIFF whose frames can't be counted, such as one with a broken second frame) is refused in the
  child, a 422, as Docling would refuse it.
- Tesseract reads `ind+eng` and runs with `TESSDATA_PREFIX=/opt/tessdata-images`, the same language data without the
  orientation model, so Docling's orientation step fails and is skipped. Docling rotates by that step's answer with no
  confidence check (its code, `TesseractOcrCliModel.__call__`). That the step turns some upright CORD photos by 180
  degrees is a hypothesis from an unrecorded scratch comparison, not an observation; the recorded eval has to test it
  (follow-up 144). Docling logs an
  `OSD failed` error per page to the child's stderr, which is expected and never logged.
  (`test_tesseracts_orientation_step_fails_for_images_and_nothing_is_turned` checks that the step runs and fails.)
- The parsed text is Tesseract's own lines (since `+child.3`): Docling keeps the OCR words in Tesseract's reading
  order (`generate_parsed_pages`), and `child.group_lines` puts back the lines Docling drops (a word joins the line when
  it starts right of the line's last word and overlaps its height by half), one line per printed row, words joined by
  one space, pages apart by a blank line. Docling's own export splits a receipt's label from its amount into separate
  paragraphs (`Total:` and `20,000`), which the rules baseline and the line-cut prompt need on one line. The layout
  artefact keeps Docling's text items and their boxes.
- The page image in the reply is the original, in colour.

A photo that is truly upside down or sideways without EXIF orientation is now read as it is (its text comes out as
noise; `test_an_upside_down_image_is_read_as_it_is`); if such inputs matter, that is the trade to revisit. PDFs keep
the old reading: English only (`child.PDF_TESSERACT_LANG`; `ind+eng` is for image inputs only until a recorded run
measures it on PDFs), layout-region OCR, orientation step on, Docling's export as the text, 2x page images.

The settings above are first values, chosen on hypotheses from that unrecorded scratch comparison; they are not
results, and none of them is measured until the recorded rules eval of follow-up 144 runs on the same 30 dev ids (already imported: the eval's
`ParseCache` re-parses them as new `public-samples` documents, `docs/evals/running.md`, follow-up 327).

## Text a person can't see in a PDF (since `+child.4`, follow-up 86; `+child.5` after its review; turned text since `+child.7`)

The child checks every text-layer glyph of a PDF against two renders of its page by docling-parse's own renderer
(the one Docling's page images come from), one with text and one without (`child.pdf_glyphs`). A pixel is ink when it
changes by at least `MIN_INK_CONTRAST` (48 of 255), and only the glyph's own pixels count (its box less those inside
another glyph's box, its same-character copies aside): a letter or digit needs ink over `MIN_INK_SHARE` (0.06) of them
spanning `MIN_INK_EXTENT` (0.25) of the glyph's height, any other mark `MIN_MARK_SHARE` (0.025). Height is measured in
the glyph's own frame, across its baseline (since `+child.7`, follow-up 860): docling-parse gives each glyph's four
corners, and a glyph turned by a multiple of 90 degrees (a `/Rotate 90`, `180` or `270` page, a quarter-turned text
matrix, or both) is measured with its height along the page's x or y as its corners say (`child.quarter_turns`), so an
honest turned receipt reads as visible. A glyph squeezed along its baseline (`Tz`, or a matrix scaled on one axis) is
`tiny` when its advance (its box along the baseline, in the same frame) is under `MIN_GLYPH_ADVANCE_PT` (0.6 pt) or
under `MIN_ADVANCE_RATIO` (0.11) of its height, `MIN_DIGIT_ADVANCE_RATIO` (0.25) for a digit, upright or turned; a glyph
rect with no advance counts as a quarter turn only when it is upright as it stands (otherwise `unverified`). A layout
line holding a cell with a hidden glyph gets `hidden` (the reasons) and `visible_text` (the text of its cells without one; empty when
none); an unmarked line has neither field. Every PDF page carries `visibility_checked: true`, and validate then trusts a
value only if it is found in visible text (rules `receipt-rules-v5`; `validate.layout_of`, `rules.Layout.checked`), so
text the parsed text holds but no layout line does fails closed. A `visible_text` that isn't drawn from its line's own
text counts as empty. Image uploads are never marked: their text is OCR of the rendered pixels.

| `hidden` reason | Meaning |
|---|---|
| `no_ink` | too little ink of its own: white or near-background colour, under a shape or an image painted after it, clipped away, zero opacity, only a thin sliver or a thin rule's worth showing, or ink that is a neighbour's |
| `render_mode` | text render mode 3 or 7 (paints nothing) |
| `tiny` | a glyph under `MIN_GLYPH_HEIGHT_PT` (3 pt) high across its baseline (in its own frame: text stretched wide with `Tz` stays tiny when turned), or squeezed along it (advance under 0.6 pt, or under 0.11 of its height, 0.25 for a digit: a `15 Tz` or `40 Tz` amount), also inside a normal line |
| `overlap` | overprints a glyph of another character (white text laid on other text); same-character overprints (fake bold) are not marked |
| `actual_text` | the glyphs drawn spell other text than the one Docling read for the cell (an `/ActualText` replacement; the ink pass decodes with `apply_actual_text=False`) |
| `off_page` | a glyph box wholly off the page (docling-parse drops most of these itself; the driver's line-box rule stays) |
| `unverified` | the page could not be checked: the check failed on these bytes, the page has over `MAX_INK_GLYPHS` (10000) glyphs, a cell matched no glyph, a glyph is skewed, mirrored or turned by an angle that is not a multiple of 90 degrees (`child.quarter_turns` finds no quarter turn that brings its corners upright; the size and ink rules have no frame to measure it in. From `+child.6` to `+child.7` every glyph not upright on the page was `unverified`, quarter turns and `/Rotate` pages included), or the document may use optional content (`child.may_use_optional_content`: a byte scan of the file and its content, form and object streams; a layer a viewer switches off is still drawn by docling-parse). Fails closed: the line's values go to review |

To see the marks of a document, read its `layout` artefact and look for lines with `hidden`. The thresholds are first
values: the ink and advance ones are about half of what black text in five standard PDF fonts at 6 to 14 pt gives (scratch
measurements, the advance ones over every printable ASCII glyph: narrowest advance 1.2 pt, ratio 0.229, digits 0.573; kept
by `test_visible_standard_font_text_clears_the_ink_thresholds`), not measured on real PDFs, so an extra-condensed face
may read `tiny`; a wrong mark sends a receipt to review, never trusts a value. Known misses and false marks are in follow-ups 352 and 360-366:
stroke-only text (render mode 1) is not painted by docling-parse's renderer, so it is marked `no_ink` although a viewer
shows it; a sliver of a glyph a pixel or more wide along its baseline still counts as visible; every PDF with skewed,
mirrored or obliquely turned text goes to review (`unverified`, above), honest ones included, and how often real receipts
are turned at all is not measured (860); Docling may join a visible and a
hidden value into one text cell, and then both are hidden. The check adds two docling-parse passes per PDF; their time
is not measured (362).

## Fix

| Seen | Do |
|---|---|
| `parse-driver` image stale (the test above fails) | `MSYS_NO_PATHCONV=1 docker compose up -d --build parse-driver` (Git Bash on Windows needs the variable) |
| driver logs `password authentication failed` or `no password supplied` | `docs/runbooks/local-db-auth.md`; the image must be rebuilt after the password change (run `parse-soak-20261224-090005` failed this way) |
| `parser` unhealthy or restarting in a loop | `docker compose logs parser`; `docker compose up -d --force-recreate parser`. Never relax its `compose.yaml` restrictions to make it start |
| a document makes the parser time out every time | it goes `dead` at `received` after its attempts; leave it dead (`docs/runbooks/dead-letters.md`) and keep the file for a bug report, without opening it on the host |

Never mount the Docker socket into either service, and never give the parser a second network (CLAUDE.md §8).

## Measured so far

Parse latency on this machine: runs `parse-soak-20261224-054907` and `parse-soak-20261224-103349` in the results
registry (`docs/PROJECT.md` §12); quote the numbers from there.
