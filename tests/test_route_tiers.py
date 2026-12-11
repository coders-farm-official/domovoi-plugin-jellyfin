"""A7-01 — the status probe takes the household token, on both hops.

``POST /probe`` used to be ``@open_endpoint`` on the core: any LAN caller
with no credential could make the core run the docker CLI and an outbound
status request on demand, as often as it liked. Its dashboard proxy
carried no marker, so the web gate put it on the ADMIN tier and the
Jellyfin tab's refresh failed for a paired browser without the admin
password. Both hops are now ``@device_endpoint`` (the household token or
an admin Bearer); the web proxy forwards the caller's credential to the
core route, which checks it again. The server actions stay admin.

DB-free: the routers are mounted behind the real gate
(``domovoi.webkit.enforce_route_tier``) with ``domovoi.admin_auth``'s
database primitives replaced by an in-memory household (admin set up,
one valid token), and the probe body replaced by a counter.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from domovoi import admin_auth, webkit

from domovoi_plugin_jellyfin import core as core_mod
from domovoi_plugin_jellyfin import web as web_mod

TOKEN = "household-token-for-the-tier-tests"

# Every non-GET route, with the tier it must carry, on each hop.
TIERS = {
    ("POST", "/probe"): "device",
    ("POST", "/server/start"): "admin",
    ("POST", "/server/stop"): "admin",
    ("POST", "/server/recreate"): "admin",
    # R7-JELLYFIN-1: creating the managed Jellyfin's admin account.
    ("POST", "/server/setup"): "admin",
}


def _tiers(router) -> dict[tuple[str, str], str]:
    out = {}
    for route in router.routes:
        tier = webkit.endpoint_tier(getattr(route, "endpoint", None))
        for method in getattr(route, "methods", None) or ():
            if method in ("GET", "HEAD"):
                continue          # the reads are open, not what this is about
            out[(method, route.path)] = tier
    return out


@pytest.fixture
def household(monkeypatch):
    """Admin set up (so no pre-setup grace), one valid household token."""
    admin_auth.DEVICE_TOKEN_BACKOFF.reset()

    @asynccontextmanager
    async def scope():
        yield object()

    async def has_admin_auth(_s):
        return True

    async def validate_token(_s, token):
        return False

    async def validate_device_token(_s, candidate):
        return candidate == TOKEN

    monkeypatch.setattr(admin_auth, "session_scope", scope)
    monkeypatch.setattr(admin_auth, "has_admin_auth", has_admin_auth)
    monkeypatch.setattr(admin_auth, "validate_token", validate_token)
    monkeypatch.setattr(admin_auth, "validate_device_token", validate_device_token)
    yield
    admin_auth.DEVICE_TOKEN_BACKOFF.reset()


@pytest.fixture
def probes(monkeypatch):
    """The probe body, counted: no docker, no HTTP, no row."""
    count = {"n": 0}

    async def probe_and_update(sdk):
        count["n"] += 1
        return None

    monkeypatch.setattr(core_mod.server, "probe_and_update", probe_and_update)
    return count


def _gated(router, prefix: str) -> TestClient:
    app = FastAPI()
    app.include_router(
        router, prefix=prefix, dependencies=[Depends(webkit.enforce_route_tier)]
    )
    return TestClient(app, raise_server_exceptions=False)


class _ForwardingCore:
    """Records the credential each proxied call carried to the core."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    async def get(self, path, *, params=None):
        return {"docker_available": True, "managed": True}

    async def post(self, path, *, json=None):
        self.calls.append((path, None))
        return {"ok": True}

    async def post_admin(self, path, *, json=None, request=None, forward_auth=True):
        token = request.headers.get("x-device-token") if request is not None else None
        self.calls.append((path, token))
        return {"ok": True}


class _Ctx:
    def __init__(self) -> None:
        self.slug = "jellyfin"
        self.core = _ForwardingCore()
        self.routers: list = []

    @asynccontextmanager
    async def db_session_scope(self):  # pragma: no cover — not reached
        raise AssertionError("no DB in the tier tests")
        yield

    def add_router(self, router) -> None:
        self.routers.append(router)


def _web():
    ctx = _Ctx()
    web_mod.register_web(ctx)
    return ctx, ctx.routers[0]


def test_core_routes_carry_the_household_tier(stub_sdk) -> None:
    assert _tiers(core_mod._build_core_router(stub_sdk)) == TIERS


def test_web_routes_carry_the_household_tier() -> None:
    _, router = _web()
    assert _tiers(router) == TIERS


def test_the_core_refuses_an_anonymous_probe(household, probes, stub_sdk) -> None:
    client = _gated(core_mod._build_core_router(stub_sdk), "/v1/plugins/jellyfin")
    resp = client.post("/v1/plugins/jellyfin/probe")
    assert resp.status_code == 401, resp.text
    assert probes["n"] == 0, "no probe ran for an anonymous caller"


def test_the_core_probes_for_the_household_token(household, probes, stub_sdk) -> None:
    client = _gated(core_mod._build_core_router(stub_sdk), "/v1/plugins/jellyfin")
    resp = client.post(
        "/v1/plugins/jellyfin/probe",
        headers={admin_auth.DEVICE_TOKEN_HEADER: TOKEN},
    )
    assert resp.status_code == 200, resp.text
    assert probes["n"] == 1


def test_the_dashboard_probe_takes_the_household_token_and_forwards_it(
    household,
) -> None:
    ctx, router = _web()
    client = _gated(router, "/api/plugins/jellyfin")
    anonymous = client.post("/api/plugins/jellyfin/probe")
    assert anonymous.status_code == 401
    assert ctx.core.calls == []

    resp = client.post(
        "/api/plugins/jellyfin/probe",
        headers={admin_auth.DEVICE_TOKEN_HEADER: TOKEN},
    )
    assert resp.status_code == 200, resp.text
    assert ctx.core.calls == [("probe", TOKEN)]


def test_the_server_actions_still_need_an_admin(household) -> None:
    ctx, router = _web()
    client = _gated(router, "/api/plugins/jellyfin")
    for action in ("start", "stop", "recreate", "setup"):
        resp = client.post(
            f"/api/plugins/jellyfin/server/{action}",
            headers={admin_auth.DEVICE_TOKEN_HEADER: TOKEN},
            json={"username": "alex", "password": "test-password"},
        )
        assert resp.status_code == 401, (action, resp.text)
    assert ctx.core.calls == []


async def test_a_burst_of_probes_runs_one_at_a_time(monkeypatch, stub_sdk) -> None:
    """R7-JELLYFIN-8: concurrent probes wait for the one under way instead
    of each starting a docker process and two requests."""
    import asyncio

    import httpx

    started = {"n": 0}
    gate = asyncio.Event()

    async def slow_probe(sdk):
        started["n"] += 1
        await gate.wait()
        return None

    async def read_row(sdk):
        return None

    monkeypatch.setattr(core_mod.server, "probe_and_update", slow_probe)
    monkeypatch.setattr(core_mod.server, "read_row", read_row)
    app = FastAPI()
    app.include_router(core_mod._build_core_router(stub_sdk), prefix="/v1/plugins/jellyfin")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        calls = [asyncio.create_task(client.post("/v1/plugins/jellyfin/probe")) for _ in range(5)]
        for _ in range(20):
            await asyncio.sleep(0.01)
        gate.set()
        answers = await asyncio.gather(*calls)
    assert [r.status_code for r in answers] == [200] * 5
    assert started["n"] == 1


def test_an_overlong_password_is_never_echoed(stub_sdk) -> None:
    """Info item: no 422 carrying the rejected password; a fixed 400."""
    app = FastAPI()
    app.include_router(core_mod._build_core_router(stub_sdk), prefix="/v1/plugins/jellyfin")
    long_pw = "p" * 300
    with TestClient(app) as c:
        resp = c.post("/v1/plugins/jellyfin/server/setup",
                      json={"username": "alex", "password": long_pw})
    assert resp.status_code == 400
    assert long_pw[:20] not in resp.text
