"""Web-entry tests: import hygiene (the install tripwire must pass),
the overview read surface, snapshot contract, and the core-proxy wiring
— against a duck-typed WebPluginContext."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from domovoi.plugins_runtime.manifest import (
    check_web_import_hygiene,
    parse_manifest_dir,
)
from domovoi.sdk.facade import PluginDB

from domovoi_plugin_jellyfin import web as web_mod

from tests.conftest import requires_db

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def test_web_import_hygiene_clean() -> None:
    """web.py (and everything it imports plugin-internally) touches no
    ``domovoi.*`` module and not the core entry module."""
    manifest = parse_manifest_dir(PLUGIN_ROOT)
    assert check_web_import_hygiene(PLUGIN_ROOT, manifest) == []


def test_snapshots_dict_matches_manifest() -> None:
    manifest = parse_manifest_dir(PLUGIN_ROOT)
    declared = {r.snapshot for r in manifest.realtime if r.snapshot}
    assert declared <= set(web_mod.SNAPSHOTS)


class _RecordingCore:
    """CoreClient double. ``fail`` simulates the core being down."""

    def __init__(self) -> None:
        self.fail = False
        self.gets: list[str] = []
        self.posts: list[tuple[str, bool]] = []   # (path, had_request)
        self.bodies: list = []

    async def get(self, path: str, *, params=None):
        if self.fail:
            raise RuntimeError("core service unreachable")
        self.gets.append(path)
        return {"docker_available": True, "managed": True}

    async def post(self, path: str, *, json=None):
        self.posts.append((path, False))
        return {"proxied": path}

    async def post_admin(self, path: str, *, json=None, request=None):
        self.posts.append((path, request is not None))
        self.bodies.append(json)
        return {"proxied": path}


class _Ctx:
    def __init__(self) -> None:
        self.slug = "jellyfin"
        self.db_session_scope = PluginDB("jellyfin").session_scope
        self.core = _RecordingCore()
        self.routers: list = []

    def add_router(self, router) -> None:
        self.routers.append(router)


@pytest.fixture
def web_client():
    ctx = _Ctx()
    web_mod.register_web(ctx)
    assert ctx.routers, "register_web must add a router"
    app = FastAPI()
    app.include_router(ctx.routers[0], prefix="/api/plugins/jellyfin")
    return ctx, TestClient(app)


async def _seed_row() -> None:
    async with PluginDB("jellyfin").session_scope() as s:
        await s.execute(text("TRUNCATE jellyfin_server"))
        await s.execute(
            text(
                "INSERT INTO jellyfin_server "
                "(id, status, server_name, version, http_port, setup_complete) "
                "VALUES (1, 'online', 'hearth', '10.10.3', 8096, TRUE)"
            )
        )


@requires_db
def test_overview_reads_row_and_core(web_client) -> None:
    import asyncio
    asyncio.run(_seed_row())

    ctx, client = web_client
    resp = client.get("/api/plugins/jellyfin/overview")
    assert resp.status_code == 200
    body = resp.json()
    assert body["core_online"] is True
    assert body["docker_available"] is True
    assert body["server"]["status"] == "online"
    assert body["server"]["server_name"] == "hearth"
    # Churn-shaped fields never leave the web process on this surface.
    assert "last_checked_at" not in body["server"]
    assert "last_online_at" not in body["server"]


@requires_db
def test_overview_degrades_when_core_down(web_client) -> None:
    import asyncio
    asyncio.run(_seed_row())

    ctx, client = web_client
    ctx.core.fail = True
    resp = client.get("/api/plugins/jellyfin/overview")
    assert resp.status_code == 200
    body = resp.json()
    assert body["core_online"] is False
    assert body["server"]["status"] == "online"   # row still renders


def test_actions_proxy_with_admin_forwarding(web_client) -> None:
    ctx, client = web_client
    for action in ("start", "stop", "recreate"):
        resp = client.post(f"/api/plugins/jellyfin/server/{action}")
        assert resp.status_code == 200
    # Every gated action forwarded the incoming request's credential.
    assert ctx.core.posts == [
        ("server/start", True),
        ("server/stop", True),
        ("server/recreate", True),
    ]


def test_setup_proxies_the_account_with_admin_forwarding(web_client) -> None:
    """R7-JELLYFIN-1: the Jellyfin tab's setup form reaches the core's
    admin route with the caller's credential and the account fields."""
    ctx, client = web_client
    resp = client.post(
        "/api/plugins/jellyfin/server/setup",
        json={"username": "alex", "password": "test-password"},
    )
    assert resp.status_code == 200
    assert ctx.core.posts == [("server/setup", True)]
    assert ctx.core.bodies == [{"username": "alex", "password": "test-password"}]
    # No length rules on this hop: a 422 would echo the password back. The
    # core checks it and answers with a fixed sentence.
    long_pw = "p" * 300
    resp = client.post("/api/plugins/jellyfin/server/setup",
                       json={"username": "alex", "password": long_pw})
    assert long_pw not in resp.text


def test_probe_proxies_with_the_callers_credential(web_client) -> None:
    ctx, client = web_client
    resp = client.post("/api/plugins/jellyfin/probe")
    assert resp.status_code == 200
    assert ("probe", True) in ctx.core.posts   # device tier: forwarded


@requires_db
async def test_snapshot_shape_is_diff_stable() -> None:
    """The snapshot must exclude every churn-shaped field — it's diffed
    by the web poll loop and broadcast on change."""
    await _seed_row()
    async with PluginDB("jellyfin").session_scope() as s:
        snap1 = await web_mod.snapshot_server(s)
    async with PluginDB("jellyfin").session_scope() as s:
        await s.execute(
            text("UPDATE jellyfin_server SET last_checked_at = NOW(), "
                 "last_online_at = NOW(), updated_at = NOW()")
        )
    async with PluginDB("jellyfin").session_scope() as s:
        snap2 = await web_mod.snapshot_server(s)
    assert snap1 == snap2                      # probe churn is invisible
    assert snap1["server"]["status"] == "online"


@requires_db
def test_overview_carries_the_plain_http_warning(web_client) -> None:
    """R7-JELLYFIN-6: the warning the core builds reaches the page."""
    import asyncio
    asyncio.run(_seed_row())

    ctx, client = web_client
    warning = "External server URL uses plain http to 192.168.1.20, so the Jellyfin API key is not sent"

    async def get(path, *, params=None):
        return {"docker_available": True, "managed": False, "warnings": [warning]}

    ctx.core.get = get
    body = client.get("/api/plugins/jellyfin/overview").json()
    assert body["warnings"] == [warning]


@requires_db
def test_overview_never_carries_dockers_words(web_client) -> None:
    """R7-JELLYFIN-4: the open dashboard read shows a fixed reason."""
    import asyncio

    async def seed():
        async with PluginDB("jellyfin").session_scope() as s:
            await s.execute(text("TRUNCATE jellyfin_server"))
            await s.execute(text(
                "INSERT INTO jellyfin_server (id, status, last_error, external_url) VALUES "
                "(1, 'error', 'docker run: bind source path does not exist: /volume1/alex/Home Videos', "
                "'http://alex:test-password@192.168.1.20:8096')"
            ))
    asyncio.run(seed())
    _, client = web_client
    server = client.get("/api/plugins/jellyfin/overview").json()["server"]
    assert "alex" not in server["last_error"] and "volume1" not in server["last_error"]
    assert server["external_url"] == "http://192.168.1.20:8096"
