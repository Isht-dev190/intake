"""The validate stage (1.6; D36): the extracted receipt and the parsed text it came from, through
the deterministic rules in `intake_api.rules`, to `accepted` or `needs_review`.

- It reads the newest valid extraction of the document's current generation, and the exact
  parse artefact that extraction cites (its hash checked), so the rules ground each value in
  the text the model was given. A text-mode extraction (a model's, or the rules baseline's)
  read the whole lines within the first `baseline.MAX_INPUT_CHARS` of it
  (`extract.MAX_TEXT_CHARS`, the same bound, cut by the same `baseline.bounded_text`): its
  values are grounded in exactly that text, so a value found only in the unread tail is not
  trusted. Image and hybrid modes read the page images, which cover the whole document, so they
  are grounded in all of the text (follow-up 86 covers what that misses). The rules run in a
  thread: grounding scans the text once per value, and a long parse with many values would
  otherwise hold the event loop.
- One `validation_results` row per run records the verdict: every rule result and each field's
  state. The decision is the rules' alone; the model's confidence is never consulted.
- A `needs_review` verdict also creates the document generation's review task.
- Logs carry the decision, counts and rule names only, never document text or values.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import baseline, rules
from intake_api.blobstore import ARTEFACTS, BlobStore, key_matches, sha256_hex
from intake_api.queue import PermanentError
from intake_api.schema import (
    artefacts,
    extraction_runs,
    review_tasks,
    stage_runs,
    validation_results,
)
from intake_api.stages import Document, StageJob, StageResult, current_artefact
from intake_api.tenancy import tenant_session
from intake_schemas.receipt import Receipt

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Inputs:
    extraction_run_id: UUID
    output: dict[str, Any]
    artefact: dict[str, Any]
    input_mode: str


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
    as `validate`; `store` holds validate's read-only artefact keys."""

    store: BlobStore
    sessions: async_sessionmaker[AsyncSession]

    async def __call__(self, job: StageJob) -> StageResult:
        doc = job.document
        inputs = await self._inputs(doc)
        receipt = _stored_receipt(inputs.output)
        text = grounding_text(await self._text(inputs.artefact), inputs.input_mode)
        verdict = await asyncio.to_thread(rules.check, receipt, text)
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
        return _Inputs(run.id, run.output, artefact, run.input_mode)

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

    async def _text(self, artefact: dict[str, Any]) -> str:
        if not key_matches(artefact["object_key"], artefact["tenant_id"], artefact["sha256"]):
            raise PermanentError("parse artefact's object key is not its tenant's and hash's")
        data = await self.store.get(ARTEFACTS, artefact["object_key"])
        if sha256_hex(data) != artefact["sha256"]:
            raise PermanentError("parse artefact does not match its hash")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PermanentError("parsed text is not UTF-8") from exc
