"""The grounding report's verdicts are the validate stage's own (`intake_evals.grounding`).

`ValidateStage` runs with its database and object store replaced by fakes: its inputs (the stored
extraction and the parsed text) are given, and the verdict it would insert into
`validation_results` is read off the statement. Synthetic receipts and texts only.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from intake_api import validate
from intake_api.queue import JobInfo
from intake_api.stages import Document, StageJob
from intake_evals import grounding
from intake_schemas.receipt import Receipt

# The total as OCR read it ("12.5O0"): exact grounding misses it, OCR tolerance finds it.
TEXT = "KOPI\nTOTAL 12.5O0\nCASH 20.000\nCHANGE 7.500"
RECEIPT: dict[str, Any] = {
    "line_items": [],
    "subtotal": None,
    "tax": None,
    "service_charge": None,
    "discount": None,
    "total": "12.500",
    "cash": "20.000",
    "change": "7.500",
}


class _Begin:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> None:
        return None


class _Session:
    def __init__(self, statements: list[Any]) -> None:
        self.statements = statements

    def begin(self) -> _Begin:
        return _Begin()

    async def scalar(self, statement: Any) -> UUID:
        self.statements.append(statement)
        return uuid4()

    async def execute(self, statement: Any) -> None:
        self.statements.append(statement)


def _stored_verdict(
    monkeypatch: pytest.MonkeyPatch, content_type: str, mode: str, ocr_tolerance: bool
) -> dict[str, Any]:
    """What `ValidateStage` would store as the verdict for this document."""
    statements: list[Any] = []

    @asynccontextmanager
    async def tenant_session(_sessions: object, _tenant: UUID) -> AsyncIterator[_Session]:
        yield _Session(statements)

    async def inputs(_self: object, _doc: Document) -> Any:
        return validate._Inputs(uuid4(), RECEIPT, {"id": uuid4()}, mode, None)

    async def text(_self: object, _artefact: object) -> str:
        return TEXT

    monkeypatch.setattr(validate, "tenant_session", tenant_session)
    monkeypatch.setattr(validate.ValidateStage, "_inputs", inputs)
    monkeypatch.setattr(validate.ValidateStage, "_text", text)
    doc = Document(
        uuid4(), uuid4(), 1, "extracted", "ok", None, "r", content_type, 1, "0" * 64, "k", True
    )
    stage = validate.ValidateStage(cast(Any, None), cast(Any, None), ocr_tolerance=ocr_tolerance)
    asyncio.run(stage(StageJob("validate", doc, JobInfo(1, 1), 1, run_id=uuid4())))
    verdict: dict[str, Any] = statements[0].compile().params["verdict"]
    return verdict


@pytest.mark.parametrize("record_mode", ["image-first", "hybrid"])
def test_the_report_runs_the_stages_verdict_with_tolerance_off_and_on(
    monkeypatch: pytest.MonkeyPatch, record_mode: str
) -> None:
    mode = grounding.MODES[record_mode]
    ours = grounding.verdicts(Receipt.model_validate(RECEIPT), TEXT, mode)
    off = _stored_verdict(monkeypatch, grounding.CONTENT_TYPE, mode, ocr_tolerance=False)
    on = _stored_verdict(monkeypatch, grounding.CONTENT_TYPE, mode, ocr_tolerance=True)
    assert off == ours["exact"].as_json()
    assert on == ours["tolerant"].as_json()
    assert (off["decision"], on["decision"]) == ("needs_review", "accepted")


@pytest.mark.parametrize(
    ("content_type", "mode"), [("image/png", "text"), ("application/pdf", "hybrid")]
)
def test_text_mode_and_pdfs_get_no_tolerance_from_the_stage(
    monkeypatch: pytest.MonkeyPatch, content_type: str, mode: str
) -> None:
    stored = _stored_verdict(monkeypatch, content_type, mode, ocr_tolerance=True)
    receipt = Receipt.model_validate(RECEIPT)
    exact = validate.verdict_of(receipt, validate.grounding_text(TEXT, mode), None)
    assert stored == exact.as_json()
    assert stored["decision"] == "needs_review"
