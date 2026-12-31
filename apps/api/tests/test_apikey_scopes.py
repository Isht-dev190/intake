"""API key scopes (ADR 0019, amended 2026-12-31 by the maintainer; migration 0037): an `mcp` key
reaches the MCP server's reads and the push, and nothing else."""

from collections.abc import Callable
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import errors

from intake_api.apikeys import MCP_ROUTES, SCOPES, create_key, main, parse_key
from intake_api.app import create_app
from tests.conftest import ClientFor, Db, api_settings
from tests.test_apikeys import REMOTE, _bearer, migrator  # noqa: F401 (fixture)
from tests.test_exports import seed_document, seed_endpoint

pytestmark = pytest.mark.anyio


def test_every_mcp_route_is_a_real_route() -> None:
    paths = create_app(api_settings()).openapi()["paths"]
    routes = {(method.upper(), path) for path, item in paths.items() for method in item}
    assert sorted(MCP_ROUTES - routes) == []
    # The push is the one write an mcp key may make.
    assert {r for r in MCP_ROUTES if r[0] != "GET"} == {
        ("POST", "/documents/{document_id}/exports")
    }


async def test_an_mcp_key_reads_and_pushes_and_is_refused_everything_else(
    client_for: ClientFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    migrator: str,  # noqa: F811
) -> None:
    tenant = new_tenant()
    doc = seed_document(admin_sql, tenant)
    hook, _ = seed_endpoint(admin_sql, tenant, "https://hooks.example.com/in")
    key, info = create_key(migrator, tenant, "mcp", ("mcp",))
    assert info.scopes == ["mcp"]
    auth = _bearer(key)
    task = uuid4()
    async with client_for(api_settings(dev_tenant_id=None), client=REMOTE) as client:
        for path in ("/documents", f"/documents/{doc}", "/destinations", "/review/tasks"):
            response = await client.get(path, headers=auth)
            assert response.status_code == 200, (path, response.text)
        pushed = await client.post(
            f"/documents/{doc}/exports",
            json={"destination_id": str(hook)},
            headers={**auth, "Idempotency-Key": "scoped-1"},
        )
        assert pushed.status_code == 202, pushed.text
        assert pushed.json()["requested_by"].startswith("key:")
        refused = [
            ("POST", "/documents", {"files": {"file": ("r.png", b"\x89PNG", "image/png")}}),
            ("POST", f"/documents/{doc}/retry", {}),
            ("POST", f"/documents/{doc}/reprocess", {}),
            ("POST", f"/review/tasks/{task}/approve", {"json": {}}),
            ("POST", f"/review/tasks/{task}/reject", {"json": {"reason": "x"}}),
            ("GET", f"/review/tasks/{task}", {}),  # fetching a task refreshes a claim
            ("POST", "/review/next", {}),
            ("POST", "/webhooks", {"json": {"url": "https://hooks.example.com/x"}}),
            ("POST", f"/webhooks/{hook}/disable", {}),
            ("GET", "/webhooks", {}),
            ("POST", "/integrations/google-sheets/connect", {}),
            ("POST", "/integrations/google-drive-output", {"json": {}}),
            ("DELETE", "/integrations/google-drive", {}),
            ("GET", "/runs/summary", {}),
        ]
        for method, path, kwargs in refused:
            response = await client.request(method, path, headers=auth, **kwargs)
            assert response.status_code == 403, (method, path, response.text)
            assert response.json()["detail"] == "key lacks scope documents"
    # Nothing the refused calls would have written exists.
    assert admin_sql.execute(
        "SELECT count(*) FROM webhook_endpoints WHERE tenant_id = %s", (tenant,)
    ).fetchone() == (1,)
    assert admin_sql.execute(
        "SELECT count(*) FROM documents WHERE tenant_id = %s", (tenant,)
    ).fetchone() == (1,)


async def test_a_documents_key_keeps_full_access(
    client_for: ClientFor,
    new_tenant: Callable[[], UUID],
    migrator: str,  # noqa: F811
) -> None:
    tenant = new_tenant()
    key, info = create_key(migrator, tenant, "full")
    assert info.scopes == ["documents"]
    async with client_for(api_settings(dev_tenant_id=None), client=REMOTE) as client:
        made = await client.post(
            "/webhooks", json={"url": "https://hooks.example.com/x"}, headers=_bearer(key)
        )
        assert made.status_code == 201, made.text
        assert (await client.get("/runs/summary", headers=_bearer(key))).status_code == 200


def test_unknown_or_empty_scopes_are_refused(
    db: Db,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    migrator: str,  # noqa: F811
) -> None:
    tenant = new_tenant()
    for scopes in ((), ("admin",), ("mcp", "admin")):
        with pytest.raises(ValueError, match="scopes must be"):
            create_key(migrator, tenant, "bad", scopes)
    assert set(SCOPES) == {"documents", "mcp"}
    # The column's CHECK refuses one the code would not write.
    with pytest.raises(errors.CheckViolation):
        admin_sql.execute(
            "INSERT INTO api_keys (tenant_id, prefix, key_hash, scopes, name)"
            " VALUES (%s, 'abcdefgh', %s, ARRAY['admin'], 'x')",
            (tenant, b"\x00" * 32),
        )


def test_the_cli_makes_an_mcp_key(
    db: Db,
    new_tenant: Callable[[], UUID],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INTAKE_MIGRATOR_DATABASE_URL", db.url("migrator"))
    tenant = new_tenant()
    assert main(["create", "--tenant", str(tenant), "--name", "mcp", "--scope", "mcp"]) == 0
    out = capsys.readouterr()
    key = out.out.strip()
    assert parse_key(key) is not None
    assert "created mcp key" in out.err and key not in out.err
    assert main(["list", "--tenant", str(tenant)]) == 0
    assert "  mcp  " in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["create", "--tenant", str(tenant), "--scope", "admin"])
    capsys.readouterr()
