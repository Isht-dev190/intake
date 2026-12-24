"""A document's result (1.7): the newest valid extraction of its current generation and the
validation verdict on it, read from the database only (CLAUDE.md §5: a provider outage
degrades processing, never the UI).

Extracted values are untrusted data. The API returns them as JSON strings; the web page renders
them as text, never as HTML.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, computed_field
from sqlalchemy import select, true
from sqlalchemy.exc import DBAPIError

from intake_api.documents import _LATEST_DEFERRAL, Tenant, _db_error, resumes_after
from intake_api.schema import documents, extraction_runs, stage_runs, validation_results
from intake_api.tenancy import tenant_session

router = APIRouter(prefix="/documents", tags=["results"])


class ExtractionOut(BaseModel):
    id: UUID
    provider: str
    model_served: str | None
    input_mode: str
    repair_attempts: int
    created_at: datetime
    output: dict[str, Any]


class ValidationOut(BaseModel):
    decision: str
    rules_version: str
    created_at: datetime
    verdict: dict[str, Any]


class ResultOut(BaseModel):
    document_id: UUID
    filename: str
    generation: int
    position: str
    stage_status: str
    failed_stage: str | None
    # Why a waiting document waits (the deferred stage run's error class) and since when.
    waiting_reason: str | None
    waiting_since: datetime | None
    extraction: ExtractionOut | None
    validation: ValidationOut | None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def resumes_after(self) -> datetime | None:
        return resumes_after(self.waiting_reason, self.waiting_since)


@router.get(
    "/{document_id}/result", responses={404: {}, 503: {"description": "Database unavailable"}}
)
async def get_result(request: Request, tenant_id: Tenant, document_id: UUID) -> ResultOut:
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            doc = (
                await session.execute(
                    select(
                        documents.c.id,
                        documents.c.filename,
                        documents.c.generation,
                        documents.c.position,
                        documents.c.stage_status,
                        documents.c.failed_stage,
                        _LATEST_DEFERRAL.c.error_class.label("waiting_reason"),
                        _LATEST_DEFERRAL.c.finished_at.label("waiting_since"),
                    )
                    .select_from(documents.outerjoin(_LATEST_DEFERRAL, true()))
                    .where(documents.c.id == document_id)
                )
            ).one_or_none()
            if doc is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "document not found")
            extraction = (
                await session.execute(
                    select(
                        extraction_runs.c.id,
                        extraction_runs.c.provider,
                        extraction_runs.c.model_served,
                        extraction_runs.c.input_mode,
                        extraction_runs.c.repair_attempts,
                        extraction_runs.c.created_at,
                        extraction_runs.c.output,
                    )
                    # As validate reads it: only an extraction whose extract run finished.
                    .join(stage_runs, stage_runs.c.id == extraction_runs.c.stage_run_id)
                    .where(
                        extraction_runs.c.document_id == document_id,
                        extraction_runs.c.generation == doc.generation,
                        extraction_runs.c.outcome == "valid",
                        stage_runs.c.stage == "extract",
                        stage_runs.c.outcome == "succeeded",
                    )
                    .order_by(extraction_runs.c.created_at.desc())
                    .limit(1)
                )
            ).one_or_none()
            validation = None
            if extraction is not None:
                validation = (
                    await session.execute(
                        select(
                            validation_results.c.decision,
                            validation_results.c.rules_version,
                            validation_results.c.created_at,
                            validation_results.c.verdict,
                        )
                        # Only a verdict whose validate run finished counts: validate writes its
                        # row before the runner's finish, so a run that was fenced, superseded
                        # or failed afterwards leaves a row the document never acted on.
                        .join(stage_runs, stage_runs.c.id == validation_results.c.stage_run_id)
                        .where(
                            validation_results.c.document_id == document_id,
                            validation_results.c.extraction_run_id == extraction.id,
                            stage_runs.c.outcome == "succeeded",
                        )
                        .order_by(validation_results.c.created_at.desc())
                        .limit(1)
                    )
                ).one_or_none()
    except DBAPIError as exc:
        raise _db_error(exc, "result") from exc
    return ResultOut(
        document_id=doc.id,
        filename=doc.filename,
        generation=doc.generation,
        position=doc.position,
        stage_status=doc.stage_status,
        failed_stage=doc.failed_stage,
        waiting_reason=doc.waiting_reason,
        waiting_since=doc.waiting_since,
        extraction=ExtractionOut.model_validate(extraction._asdict()) if extraction else None,
        validation=ValidationOut.model_validate(validation._asdict()) if validation else None,
    )
