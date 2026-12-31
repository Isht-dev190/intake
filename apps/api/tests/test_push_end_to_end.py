"""One push, end to end (6.6, ADR 0026): the real `intake-mcp` command over stdio, with an
`mcp`-scoped key, calls a real API server on a loopback port; the queued job is run by the
deliver worker's own wiring; the signed webhook reaches a receiver on loopback, which checks it
with a verifier written independently of the signer. Real Postgres; nothing leaves the machine
and no model is called. What it doesn't cover: the worker process itself (`intake-worker
deliver`) and Google."""

import asyncio
import json
import shutil
import socket
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
import uvicorn
from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

from intake_api import queue, worker
from intake_api.apikeys import create_key
from intake_api.app import create_app
from intake_api.connectors import DeliverStageWithConnectors
from intake_api.dbadmin import libpq_dsn
from intake_api.deliver import WebhookSender, WebhookSettings, event_id, new_client, new_secret
from intake_api.queue import JobInfo
from intake_api.settings import Settings
from intake_api.stages import Outcome, StageRunner
from intake_schemas.events import DocumentAcceptedEvent
from tests.conftest import Db, SecretUrl, SessionsFor, api_settings
from tests.test_deliver import Receiver, receiver, verify  # noqa: F401 (fixture)
from tests.test_exports import ADD_ON_ITEM, ADD_ON_RECEIPT, _jobs, seed_document, seed_endpoint
from tests.test_mcp_server import payload
from tests.test_queue import NO_WAIT

pytestmark = pytest.mark.anyio


@asynccontextmanager
async def _serving(settings: Settings) -> AsyncIterator[str]:
    """The API app behind uvicorn on a free loopback port; its URL."""
    server = uvicorn.Server(uvicorn.Config(create_app(settings), log_config=None))
    with socket.create_server(("127.0.0.1", 0)) as listening:
        task = asyncio.create_task(server.serve(sockets=[listening]))
        try:
            async with asyncio.timeout(30):
                while not server.started:
                    assert not task.done(), "the API server stopped while starting"
                    await asyncio.sleep(0.05)
            yield f"http://127.0.0.1:{listening.getsockname()[1]}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=30)


@asynccontextmanager
async def _intake_mcp(api_url: str, key_file: Path, stderr: Path) -> AsyncIterator[Client]:
    """The installed `intake-mcp` command as an MCP client starts it: a child process that gets
    the API's address and the path of its key file, and no other Intake setting."""
    command = shutil.which("intake-mcp", path=str(Path(sys.executable).parent))
    assert command is not None, "intake-mcp is not installed in this environment"
    env = {"INTAKE_MCP_API_URL": api_url, "INTAKE_MCP_API_KEY_FILE": str(key_file)}
    with stderr.open("w", encoding="utf-8") as errlog:
        process = stdio_client(StdioServerParameters(command=command, env=env), errlog=errlog)
        async with Client(process, read_timeout_seconds=30) as client:
            yield client


async def test_a_push_through_intake_mcp_reaches_a_receiver_signed_and_only_once(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    receiver: Receiver,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    tmp_path: Path,
) -> None:
    tenant, sessions = new_tenant(), sessions_for("deliver")
    doc = seed_document(admin_sql, tenant, position="accepted", receipt=ADD_ON_RECEIPT)
    _, first_secret = seed_endpoint(admin_sql, tenant, receiver.url("/at-delivery"))
    key, _ = create_key(SecretUrl(libpq_dsn(db.url("migrator"))), tenant, "e2e", ("mcp",))
    key_file, stderr = tmp_path / "mcp.key", tmp_path / "mcp.stderr"
    key_file.write_text(key + "\n", encoding="utf-8")
    # Other tests' export jobs are not this test's to run.
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'cancelled' WHERE queue_name = 'export'"
        " AND status = 'todo'"
    )
    ports = frozenset({receiver.port})
    async with new_client(WebhookSettings(allow_loopback=True, loopback_ports=ports)) as http:
        sender = WebhookSender(http, allow_loopback=True, loopback_ports=ports)
        stage = StageRunner(
            "deliver", DeliverStageWithConnectors(sessions, sender, NO_WAIT), sessions, NO_WAIT
        )
        assert await stage.run(JobInfo(None, 1), tenant, doc, 1) is Outcome.SUCCEEDED
        # An endpoint added after delivery: only a push reaches it.
        hook, secret = seed_endpoint(admin_sql, tenant, receiver.url("/pushed"))

        async def drain() -> None:
            app = queue.create_app(libpq_dsn(db.url("deliver")))
            worker.register_exports(app, sessions, sender, NO_WAIT)
            await asyncio.wait_for(queue.run_worker(app, [queue.EXPORT_QUEUE], wait=False), 60)

        async with (
            _serving(api_settings(dev_tenant_id=None)) as url,
            _intake_mcp(url, key_file, stderr) as mcp,
        ):

            async def call(tool: str, **arguments: Any) -> dict[str, Any]:
                found: dict[str, Any] = payload(await mcp.call_tool(tool, arguments))["intake"]
                return found

            destinations = (await call("list_destinations"))["destinations"]
            assert str(hook) in {d["id"] for d in destinations}
            target = {"document_id": str(doc), "destination_id": str(hook)}
            pushed = (await call("push_document", **target))["export"]
            assert (pushed["status"], receiver.hits("/pushed")) == ("queued", [])
            await drain()
            again = (await call("push_document", **target))["export"]  # a repeated tool call
            await drain()
            anew = (await call("push_document", **target, request_id="again"))["export"]
            await drain()
            exports = (await call("get_document", document_id=str(doc)))["exports"]

    # One signed delivery, whatever the number of pushes, with the delivery's own event ID.
    [hit], [at_delivery] = receiver.hits("/pushed"), receiver.hits("/at-delivery")
    assert verify(secret, hit.headers, hit.body)
    assert verify(first_secret, at_delivery.headers, at_delivery.body)
    # Negative: not under another endpoint's secret or a new one, nor with a byte changed.
    for wrong in (first_secret, new_secret()):
        assert not verify(wrong, hit.headers, hit.body)
    assert not verify(secret, hit.headers, hit.body.replace(b"11.00", b"99.00", 1))
    event = DocumentAcceptedEvent.model_validate_json(hit.body)
    assert hit.headers["webhook-id"] == event.id == event_id(doc, 1)
    assert at_delivery.headers["webhook-id"] == event.id
    assert event.data.document_id == doc
    assert json.loads(hit.body)["data"]["receipt"]["line_items"] == [ADD_ON_ITEM]
    assert again["id"] == pushed["id"] != anew["id"]
    assert {(e["id"], e["status"], e["destination_status"], e["attempts"]) for e in exports} == {
        (pushed["id"], "handed_off", "delivered", 1),
        (anew["id"], "handed_off", "delivered", 1),
    }
    assert [_jobs(admin_sql, e)[0][3] for e in (pushed["id"], anew["id"])] == ["succeeded"] * 2
    assert key not in stderr.read_text(encoding="utf-8")
