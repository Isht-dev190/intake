"""The proxies the API trusts for the client address are a setting (follow-up 543).

`intake-api` used to run uvicorn with its proxy headers on and `FORWARDED_ALLOW_IPS` unset,
whose default trusts 127.0.0.1 and ::1: any process on the API's loopback could name any
client address in `X-Forwarded-For`, which the callback counts and sign-in limits key on
(`ratelimit.client_address`). Now `INTAKE_FORWARDED_ALLOW_IPS` lists the trusted proxies,
empty by default (none trusted: the client is the TCP peer), and `main` passes it to uvicorn.
"""

import asyncio
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any
from uuid import UUID

import pytest
import uvicorn
from pydantic import ValidationError

import intake_api
from intake_api import logs, observability
from intake_api import settings as settings_module
from intake_api.settings import Settings
from tests.conftest import ClientFor, api_settings

Scope = MutableMapping[str, Any]


def test_by_default_no_proxy_is_trusted() -> None:
    assert Settings().trusted_proxies == []


def test_listed_proxies_are_kept_as_given() -> None:
    settings = Settings(forwarded_allow_ips=" 10.0.0.5, 2001:db8::/64 ,192.168.1.0/24")
    assert settings.trusted_proxies == ["10.0.0.5", "2001:db8::/64", "192.168.1.0/24"]


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("*", id="wildcard"),
        pytest.param("10.0.0.5,*", id="wildcard-in-list"),
        pytest.param("10.0.0.5,,10.0.0.6", id="empty-entry"),
        pytest.param("proxy.example", id="hostname"),
        pytest.param("10.0.0.1/24", id="host-bits-set"),
        pytest.param("10.0.0.300", id="bad-address"),
    ],
)
def test_anything_but_addresses_and_networks_is_refused(value: str) -> None:
    """Negative: uvicorn would read a malformed entry as a literal that matches nothing, or
    `*` as trusting every peer; both are refused at start instead."""
    with pytest.raises(ValidationError, match="forwarded_allow_ips"):
        Settings(forwarded_allow_ips=value)


def _main_config(monkeypatch: pytest.MonkeyPatch) -> uvicorn.Config:
    """The `uvicorn.Config` that `intake_api.main` builds, without serving or logging setup.
    Sync tests: `main` runs its own event loop."""
    captured: list[uvicorn.Config] = []

    class Server:
        def __init__(self, config: uvicorn.Config) -> None:
            captured.append(config)

        async def serve(self) -> None:
            return None

    monkeypatch.setattr(uvicorn, "Server", Server)
    monkeypatch.setattr(logs, "configure", lambda *args, **kwargs: None)
    monkeypatch.setattr(observability, "init", lambda *args, **kwargs: None)
    settings_module.get_settings.cache_clear()
    try:
        intake_api.main()
    finally:
        settings_module.get_settings.cache_clear()
    [config] = captured
    return config


async def _client_seen(config: uvicorn.Config, peer: str, forwarded: str) -> str:
    """The client address an app behind `config`'s middleware sees for a request from `peer`
    naming `forwarded` in `X-Forwarded-For`."""
    seen: list[str] = []

    async def app(scope: Scope, receive: Any, send: Callable[[Any], Awaitable[None]]) -> None:
        seen.append(scope["client"][0])
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    config.app, config.factory = app, False
    config.load()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Any) -> None:
        return None

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"127.0.0.1"), (b"x-forwarded-for", forwarded.encode())],
        "client": (peer, 50000),
        "server": ("127.0.0.1", 8000),
    }
    await config.loaded_app(scope, receive, send)
    [client] = seen
    return client


def test_by_default_a_loopback_peer_cannot_name_another_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative: with nothing listed (even with uvicorn's own `FORWARDED_ALLOW_IPS` set to
    loopback), proxy headers are off and the client is the TCP peer."""
    monkeypatch.delenv("INTAKE_FORWARDED_ALLOW_IPS", raising=False)
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "127.0.0.1")
    config = _main_config(monkeypatch)
    assert config.proxy_headers is False
    assert asyncio.run(_client_seen(config, "127.0.0.1", "203.0.113.9")) == "127.0.0.1"


def test_a_listed_proxy_names_the_client_and_any_other_peer_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INTAKE_FORWARDED_ALLOW_IPS", "10.0.0.5")
    config = _main_config(monkeypatch)
    assert config.proxy_headers is True
    assert config.forwarded_allow_ips == ["10.0.0.5"]
    assert asyncio.run(_client_seen(config, "10.0.0.5", "203.0.113.9")) == "203.0.113.9"
    # Negative: loopback is not listed, so its header is ignored.
    config = _main_config(monkeypatch)
    assert asyncio.run(_client_seen(config, "127.0.0.1", "203.0.113.9")) == "127.0.0.1"


# -- the dev tenant is never served through a proxy (review M2) -----------------------------


@pytest.mark.parametrize(
    "header",
    [
        pytest.param({"x-forwarded-for": "203.0.113.9"}, id="x-forwarded-for"),
        pytest.param({"forwarded": "for=203.0.113.9"}, id="forwarded"),
        pytest.param({"x-real-ip": "203.0.113.9"}, id="x-real-ip"),
        pytest.param({"x-forwarded-for": "127.0.0.1"}, id="naming-loopback-too"),
    ],
)
async def test_a_loopback_request_with_a_forwarding_header_gets_no_dev_tenant(
    client_for: ClientFor, new_tenant: Callable[[], UUID], header: dict[str, str]
) -> None:
    """Negative: a reverse proxy on the API's loopback that isn't listed makes every client it
    forwards arrive from 127.0.0.1; its forwarding header refuses the dev tenant (401), so the
    dev workspace fails closed behind it. Without the header the same request is served."""
    async with client_for(api_settings(dev_tenant_id=new_tenant())) as client:
        assert (await client.get("/documents")).status_code == 200
        refused = await client.get("/documents", headers=header)
    assert refused.status_code == 401
    assert refused.headers["www-authenticate"] == "Bearer"


async def test_a_listed_proxy_does_not_make_the_dev_tenant_reachable(
    client_for: ClientFor, new_tenant: Callable[[], UUID]
) -> None:
    """Negative: even with loopback listed as a trusted proxy (the forwarded client then reads
    as loopback too), a forwarded request is refused the dev tenant."""
    settings = api_settings(dev_tenant_id=new_tenant(), forwarded_allow_ips="127.0.0.1")
    async with client_for(settings) as client:
        refused = await client.get("/documents", headers={"x-forwarded-for": "127.0.0.1"})
    assert refused.status_code == 401
