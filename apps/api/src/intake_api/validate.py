"""The validate stage (1.6; D36): the extracted receipt and the parsed text it came from, through
the deterministic rules in `intake_api.rules`, to `accepted` or `needs_review`.

- It reads the newest valid extraction of the document's current generation, and the exact
  parse artefact that extraction cites (its hash checked), so the rules ground each value in
  the text the model was given. A text-mode extraction (a model's, or the rules baseline's)
  read the whole lines within the first `baseline.MAX_INPUT_CHARS` of it
  (`extract.MAX_TEXT_CHARS`, the same bound, cut by the same `baseline.bounded_text`): its
  values are grounded in exactly that text, so a value found only in the unread tail is not
  trusted. Image and hybrid modes read the page images, which cover the whole document, so they
  are grounded in all of the text. The rules run in a thread: grounding scans the text once
  per value, and a long parse with many values would otherwise hold the event loop.
- For a PDF, the layout stored by the same parse is read too (`layout_of`, follow-up 86): a PDF's
  text layer can hold text no person sees, and a value found only there is untrusted
  (`rules.Layout`, the `grounded_visibly` rule). A line is hidden when its box lies wholly off
  the page or is less than `MIN_VISIBLE_HEIGHT_PT` high. Since `+child.4` the parser also marks
  a line holding glyphs a person can't see (white or background-coloured, under a shape or an
  image, clipped, transparent, invisible render mode, overprinted; `parse.Line.hidden`): only its
  `visible_text` counts as visible, its whole text as hidden. A `visible_text` that is not drawn
  from the line's own text (its characters, in order, spaces aside) counts as empty: the marks
  can only take trust away. Since `+child.5` every PDF page is `visibility_checked`, and a value
  must then be found in visible text (`rules.Layout.checked`), so parsed text no layout line
  holds fails closed. On such a layout the parsed text is Docling's Markdown export, and the
  rules read it with Docling's escapes undone (`rules.markdown_plain`, follow-up 368); the
  layout's lines are plain text already. Layouts from older parsers have no marks and read as
  before. Images are not checked: their text is OCR of the rendered pixels, never a text layer.
- With `ocr_tolerance` (`INTAKE_VALIDATE_OCR_TOLERANCE`, off by default: it widens D36's
  grounding and waits for the maintainer's D36 amendment, follow-up 500), an image upload
  extracted in image or hybrid mode (`ocr_tolerant`) is grounded with OCR tolerance
  (`rules.check(..., ocr_image=True)`, follow-up 353): the model read the photo, the text is
  Tesseract's reading of it, and the two differ by OCR noise on honest values. Text mode (the
  model read the same OCR text) and PDFs (a text layer, or OCR checked against the layout) are
  grounded exactly whatever the setting.
- An extraction that was to read the page images and had none (`extraction_runs`:
  `input_mode_requested` `hybrid`, `input_mode` `text`) always goes to review (follow-up 976): its
  values are grounded in the very text they were read from, so an amount the OCR misread grounds
  too. This is a check of this stage, not a receipt rule: it is about how the extraction was made,
  which the pure `rules.check` is not given, so `rules.py` and its version stay as they are.
  `with_input_check` puts it first in the verdict's rule list as a failed `NO_PAGE_IMAGE_RULE`,
  naming no field: each field keeps the state the rules gave it. A run configured for text asked
  for no image and has no such result. Where the mode asked for was not recorded (a row from
  before migration 0041, or from an extract worker not restarted since), a model's text run whose
  parse stored no page image may have been such a fallback, so it goes to review too.
- One `validation_results` row per run records the verdict: every rule result and each field's
  state. The decision is the rules' and that one check's; the model's confidence is never
  consulted.
- A `needs_review` verdict also creates the document generation's review task.
- Logs carry the decision, counts and rule names only, never document text or values.
"""

import asyncio
import json
import logging
from dataclasses import dataclass, replace
from typing import Any, Final
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import baseline, rules
from intake_api.blobstore import ARTEFACTS, BlobStore, key_matches, sha256_hex
from intake_api.parse import Page
from intake_api.queue import PermanentError
from intake_api.schema import (
    artefacts,
    extraction_runs,
    review_tasks,
    stage_runs,
    validation_results,
)
from intake_api.stages import Document, StageJob, StageResult, current_artefact, same_parse
from intake_api.tenancy import tenant_session
from intake_schemas.receipt import Receipt

log = logging.getLogger(__name__)

# A line less than this high, in page points, is too small for a person to read: receipts print
# at about 7 to 10 pt. A first value, not measured.
MIN_VISIBLE_HEIGHT_PT: Final = 3.0
PDF: Final = "application/pdf"

# The stage's own check (module docstring). The web reads this name (`lib/receipt.ts`).
NO_PAGE_IMAGE_RULE: Final = "page_images_read"
NO_PAGE_IMAGE: Final = (
    "The model was to read the page images, but the parse stored none, so it read only the parsed"
    " text. An amount misread in that text looks right to the other rules: compare every value"
    " with the original document."
)
MAYBE_NO_PAGE_IMAGE: Final = (
    "The parse stored no page image and the record does not say whether the model was to read"
    " them (it predates that record), so the values may come from the parsed text alone. Compare"
    " every value with the original document."
)

_PAGES: Final = TypeAdapter(list[Page])


@dataclass(frozen=True)
class _Inputs:
    extraction_run_id: UUID
    output: dict[str, Any]
    artefact: dict[str, Any]
    input_mode: str
    layout: dict[str, Any] | None
    # Why the document goes to review whatever the rules say, or None (`unread_images`).
    unread_images: str | None = None


def _hidden(bbox: tuple[float, float, float, float], width: float, height: float) -> bool:
    x0, x1 = sorted((bbox[0], bbox[2]))
    y0, y1 = sorted((bbox[1], bbox[3]))
    off_page = x1 <= 0 or y1 <= 0 or x0 >= width or y0 >= height
    return off_page or (y1 - y0) < MIN_VISIBLE_HEIGHT_PT or x1 - x0 <= 0


def drawn_from(part: str, whole: str) -> bool:
    """Whether `part`'s characters appear in `whole` in the same order, spaces aside: a marked
    line's `visible_text` is the text of some of its cells, in order. Linear in both."""
    rest = iter("".join(whole.split()))
    return all(char in rest for char in "".join(part.split()))


def layout_of(data: bytes) -> rules.Layout:
    """The parse's layout artefact split by visibility: the text of the lines a person can see,
    and of those wholly off the page or under `MIN_VISIBLE_HEIGHT_PT` high. A line the parser
    marked (`Line.hidden`) adds its `visible_text` to the first (nothing, if that is not drawn
    from the line's text) and its whole text to the second. `checked` when any page says
    `visibility_checked`. Validated with the parse driver's own model of it; an artefact that
    doesn't match is a permanent error."""
    try:
        pages = _PAGES.validate_python(json.loads(data)["pages"])
    except (ValueError, KeyError, TypeError):  # ValidationError is a ValueError
        # Nothing chained: Pydantic's errors quote the input (document text).
        pages = None
    if pages is None:
        raise PermanentError("layout artefact does not match the parser's layout")
    visible: list[str] = []
    hidden: list[str] = []
    for page in pages:
        for line in page.lines:
            if _hidden(line.bbox, page.width, page.height):
                hidden.append(line.text)
            elif line.visible_text is not None:  # the parser found text no one sees in it
                shown = line.visible_text
                visible.append(shown if drawn_from(shown, line.text) else "")
                hidden.append(line.text)
            else:
                visible.append(line.text)
    checked = any(page.visibility_checked for page in pages)
    return rules.Layout("\n".join(visible), "\n".join(hidden), checked=checked)


def _is_pdf(content_type: str) -> bool:
    return content_type.split(";", 1)[0].strip().casefold() == PDF


def verdict_of(
    receipt: Receipt, text: str, layout_bytes: bytes | None, *, ocr_image: bool = False
) -> rules.Verdict:
    """The stage's verdict on `text` (already cut by `grounding_text`) and the parse's layout
    bytes (None but for a PDF). Public so the eval's grounding report runs this same function
    (`intake_evals.grounding`, follow-ups 353 and 500)."""
    layout = None if layout_bytes is None else layout_of(layout_bytes)
    return rules.check(receipt, text, layout=layout, ocr_image=ocr_image)


def ocr_tolerant(content_type: str, input_mode: str) -> bool:
    """Whether an extraction is grounded with OCR tolerance (`rules.check`'s `ocr_image`): the
    upload is an image (its text is OCR of the photo) and the model read the photo (image or
    hybrid mode). Never for a PDF, never for text mode."""
    image = content_type.split(";", 1)[0].strip().casefold().startswith("image/")
    return image and input_mode in ("image", "hybrid")


def unread_images(
    provider: str, input_mode: str, requested: str | None, *, page_images: bool
) -> str | None:
    """Why an extraction may not have read the page images it was to read, or None (module
    docstring). `page_images`: whether its parse stored any, read only when `requested` is None:
    a fallback happens only when there is none, and the rules baseline never reads one."""
    if requested is not None:
        return NO_PAGE_IMAGE if requested != "text" and input_mode == "text" else None
    fell_back = input_mode == "text" and provider != baseline.PROVIDER_NAME and not page_images
    return MAYBE_NO_PAGE_IMAGE if fell_back else None


def with_input_check(verdict: rules.Verdict, unread: str | None) -> rules.Verdict:
    """The verdict with this stage's own check first, sent to review when `unread` says why; the
    rules' verdict unchanged when it is None."""
    if unread is None:
        return verdict
    failed = rules.RuleResult(NO_PAGE_IMAGE_RULE, "fail", (), unread)
    return replace(verdict, decision="needs_review", rules=[failed, *verdict.rules])


def grounding_text(text: str, input_mode: str) -> str:
    """The part of the parsed text an extraction in `input_mode` read: for `text`, the whole
    lines within the extraction's bound (`baseline.bounded_text`, the cut the prompt used too; a
    line cut in two could ground a partial amount); otherwise all of it."""
    return baseline.bounded_text(text) if input_mode == "text" else text


def _stored_receipt(output: dict[str, Any]) -> Receipt:
    try:
        return Receipt.model_validate(output)
    except ValidationError as exc:
        # Extract stored it only after this same check: a schema change or a bad row.
        errors = exc.error_count()
    # Raised after the `except`, so nothing is chained, not even as context: Pydantic's errors
    # quote the input (receipt values), which the logged traceback would print.
    raise PermanentError(f"stored extraction does not match the receipt schema: {errors} errors")


@dataclass(frozen=True)
class ValidateStage:
    """The validate stage's work function for `StageRunner("validate", ...)`. `sessions` connect
    as `validate`; `store` holds validate's read-only artefact keys. `ocr_tolerance`: whether
    `ocr_tolerant` extractions are grounded with OCR tolerance (`Settings.validate_ocr_tolerance`,
    off by default, follow-up 500)."""

    store: BlobStore
    sessions: async_sessionmaker[AsyncSession]
    ocr_tolerance: bool = False

    async def __call__(self, job: StageJob) -> StageResult:
        doc = job.document
        inputs = await self._inputs(doc)
        receipt = _stored_receipt(inputs.output)
        text = grounding_text(await self._text(inputs.artefact), inputs.input_mode)
        layout = None if inputs.layout is None else await self._read(inputs.layout, "layout")
        ocr_image = self.ocr_tolerance and ocr_tolerant(doc.content_type, inputs.input_mode)
        verdict = await asyncio.to_thread(verdict_of, receipt, text, layout, ocr_image=ocr_image)
        verdict = with_input_check(verdict, inputs.unread_images)
        async with tenant_session(self.sessions, doc.tenant_id) as session, session.begin():
            result_id = await session.scalar(
                insert(validation_results)
                .values(
                    tenant_id=doc.tenant_id,
                    document_id=doc.id,
                    generation=doc.generation,
                    stage_run_id=job.run_id,
                    extraction_run_id=inputs.extraction_run_id,
                    parse_artefact_id=inputs.artefact["id"],
                    rules_version=verdict.version,
                    decision=verdict.decision,
                    verdict=verdict.as_json(),
                )
                .returning(validation_results.c.id)
            )
            if verdict.decision == "needs_review":
                # The review task, with its verdict (migration 0006). Like the verdict, it counts
                # only once this stage run has succeeded: readers join on it.
                if job.run_id is None:
                    raise PermanentError("validate run has no stage run to cite")
                await session.execute(
                    insert(review_tasks).values(
                        tenant_id=doc.tenant_id,
                        document_id=doc.id,
                        generation=doc.generation,
                        stage_run_id=job.run_id,
                        validation_result_id=result_id,
                    )
                )
        failed = sorted({r.rule for r in verdict.rules if r.status == "fail"})
        states = list(verdict.fields.values())
        log.info(
            "validated: %s (failed rules: %s; fields passing %d, to check %d)",
            verdict.decision,
            ", ".join(failed) or "none",
            states.count("trusted"),
            states.count("untrusted"),
            extra={"document_id": str(doc.id), "rules_version": verdict.version},
        )
        return StageResult(verdict.decision)

    async def _inputs(self, doc: Document) -> _Inputs:
        async with tenant_session(self.sessions, doc.tenant_id) as session, session.begin():
            # Extract at generation g records its runs at g; a reprocess from `parsed` raises
            # the generation, so an older generation's extraction is never validated here.
            # Only an extraction whose extract run finished counts: a stalled run that was
            # retried can still record a later valid row after its retry succeeded.
            run = (
                await session.execute(
                    select(
                        extraction_runs.c.id,
                        extraction_runs.c.output,
                        extraction_runs.c.parse_artefact_id,
                        extraction_runs.c.input_mode,
                        extraction_runs.c.input_mode_requested,
                        extraction_runs.c.provider,
                    )
                    .join(stage_runs, stage_runs.c.id == extraction_runs.c.stage_run_id)
                    .where(
                        extraction_runs.c.document_id == doc.id,
                        extraction_runs.c.generation == doc.generation,
                        extraction_runs.c.outcome == "valid",
                        stage_runs.c.stage == "extract",
                        stage_runs.c.outcome == "succeeded",
                    )
                    .order_by(extraction_runs.c.created_at.desc())
                    .limit(1)
                )
            ).one_or_none()
            if run is None:
                raise PermanentError("no valid extraction for the current generation")
            artefact = await self._cited_artefact(session, doc.id, run.parse_artefact_id)
            if artefact is None:
                raise PermanentError("no parsed text to validate against")
            layout = await self._layout(session, artefact) if _is_pdf(doc.content_type) else None
            unread = unread_images(
                run.provider,
                run.input_mode,
                run.input_mode_requested,
                page_images=run.input_mode_requested is not None
                or await self._has_page_images(session, artefact),
            )
        if _is_pdf(doc.content_type) and layout is None:
            # Every parse stores one; without it hidden text can't be told apart.
            raise PermanentError("no layout from the parse that produced the parsed text")
        return _Inputs(run.id, run.output, artefact, run.input_mode, layout, unread)

    @staticmethod
    async def _has_page_images(session: AsyncSession, parsed: dict[str, Any]) -> bool:
        """Whether the same parse stored any page image with `parsed`."""
        row = (await session.execute(same_parse(parsed, "page_image").limit(1))).first()
        return row is not None

    @staticmethod
    async def _layout(session: AsyncSession, parsed: dict[str, Any]) -> dict[str, Any] | None:
        """The layout the same parse stored with `parsed` (same generation and producer)."""
        row = (
            await session.execute(
                same_parse(parsed, "layout").order_by(artefacts.c.created_at.desc()).limit(1)
            )
        ).one_or_none()
        return None if row is None else dict(row._mapping)

    @staticmethod
    async def _cited_artefact(
        session: AsyncSession, document_id: UUID, artefact_id: UUID | None
    ) -> dict[str, Any] | None:
        """The parsed text the extraction cites; the newest one only if it cites none."""
        if artefact_id is None:
            return await current_artefact(session, document_id, "parsed_text")
        row = (
            await session.execute(
                select(artefacts).where(
                    artefacts.c.id == artefact_id,
                    artefacts.c.document_id == document_id,
                    artefacts.c.kind == "parsed_text",
                )
            )
        ).one_or_none()
        return None if row is None else dict(row._mapping)

    async def _read(self, artefact: dict[str, Any], what: str = "parse") -> bytes:
        if not key_matches(artefact["object_key"], artefact["tenant_id"], artefact["sha256"]):
            raise PermanentError(f"{what} artefact's object key is not its tenant's and hash's")
        data = await self.store.get(ARTEFACTS, artefact["object_key"])
        if sha256_hex(data) != artefact["sha256"]:
            raise PermanentError(f"{what} artefact does not match its hash")
        return data

    async def _text(self, artefact: dict[str, Any]) -> str:
        data = await self._read(artefact)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PermanentError("parsed text is not UTF-8") from exc
