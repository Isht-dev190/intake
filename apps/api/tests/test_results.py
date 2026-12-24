"""The result read (1.7): newest valid extraction of the current generation and its verdict,
through the API, tenant-scoped."""

from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest

from intake_api.stages import StageRunner
from tests.conftest import ClientFor, api_settings
from tests.test_extract import (  # noqa: F401 (fixtures)
    RECEIPT,
    ExtractRunner,
    Parsed,
    extract_for,
    parsed,
)
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_validate import (  # noqa: F401 (fixtures)
    GROUNDED,
    Extracted,
    _run,
    extracted,
    validator,
)

pytestmark = pytest.mark.anyio


async def _get(client_for: ClientFor, doc_id: UUID) -> tuple[int, Any]:
    async with client_for(api_settings()) as client:
        response = await client.get(f"/documents/{doc_id}/result")
    return response.status_code, response.json()


async def test_an_accepted_document_returns_its_fields_and_verdict(
    extracted: Extracted,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    client_for: ClientFor,
) -> None:
    doc_id = await extracted(GROUNDED)
    await _run(validator, doc_id)
    status, body = await _get(client_for, doc_id)
    assert status == 200, body
    assert (body["position"], body["stage_status"], body["generation"]) == ("accepted", "ok", 1)
    assert body["extraction"]["output"] == RECEIPT
    assert body["extraction"]["provider"] == "fake"
    assert body["validation"]["decision"] == "accepted"
    assert body["validation"]["verdict"]["fields"]["total"] == "trusted"


async def test_a_document_not_yet_extracted_has_no_result_yet(
    parsed: Parsed,  # noqa: F811
    client_for: ClientFor,
) -> None:
    doc_id = await parsed()
    status, body = await _get(client_for, doc_id)
    assert status == 200, body
    assert (body["position"], body["extraction"], body["validation"]) == ("parsed", None, None)


async def test_an_unknown_document_is_404(client_for: ClientFor) -> None:
    status, _ = await _get(client_for, uuid4())
    assert status == 404


async def test_a_verdict_from_a_run_that_did_not_finish_is_not_shown(
    extracted: Extracted,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Validate writes its row before the runner finishes; if the run then fails (here: marked
    failed after the fact), the document never acted on that verdict and it isn't shown."""
    doc_id = await extracted(GROUNDED)
    await _run(validator, doc_id)
    admin_sql.execute(
        "UPDATE stage_runs SET outcome = 'retrying' WHERE id ="
        " (SELECT stage_run_id FROM validation_results WHERE document_id = %s)",
        (doc_id,),
    )
    status, body = await _get(client_for, doc_id)
    assert status == 200, body
    assert body["extraction"] is not None
    assert body["validation"] is None


STALE_ROW = """
    WITH stale_run AS (
      INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt, outcome)
      SELECT tenant_id, document_id, generation, stage, attempt + 100, 'retrying'
      FROM stage_runs WHERE id = (SELECT stage_run_id FROM extraction_runs
                                  WHERE document_id = %(doc)s AND outcome = 'valid')
      RETURNING id
    )
    INSERT INTO extraction_runs (tenant_id, document_id, generation, stage_run_id, provider,
      model_requested, model_served, model_digest, input_mode, thinking, prompt_hash,
      schema_version, pipeline_version, parse_artefact_id, max_output_tokens, finish_reason,
      input_truncated, output, outcome, repair_attempts, error_class, input_tokens,
      output_tokens, latency_ms, cost_usd, created_at)
    SELECT tenant_id, document_id, generation, (SELECT id FROM stale_run), provider,
      model_requested, model_served, model_digest, input_mode, thinking, prompt_hash,
      schema_version, pipeline_version, parse_artefact_id, max_output_tokens, finish_reason,
      input_truncated, jsonb_set(output, '{total}', '"999.99"'), outcome, repair_attempts,
      error_class, input_tokens, output_tokens, latency_ms, cost_usd, now() + interval '1 hour'
    FROM extraction_runs WHERE document_id = %(doc)s AND outcome = 'valid'
"""


async def test_a_later_row_from_an_extract_run_that_did_not_finish_is_ignored(
    extracted: Extracted,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """A stalled extract run that was retried can record a valid row after its retry succeeded.
    Neither validate nor the result read may pick it: they take the extraction of a finished run."""
    doc_id = await extracted(GROUNDED)
    admin_sql.execute(STALE_ROW, {"doc": doc_id})
    await _run(validator, doc_id)
    status, body = await _get(client_for, doc_id)
    assert status == 200, body
    assert body["extraction"]["output"] == RECEIPT
    assert body["validation"]["decision"] == "accepted"
