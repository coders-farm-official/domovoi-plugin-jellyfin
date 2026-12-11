"""What the plugin tells the core's container guard (SDK 1.5): guard.py
and the [[containers]] declaration it backs.

Live tier: the expectation reads the real state row. Docker is never
touched — reconcile is monkeypatched where it runs.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from domovoi.db.session import engine
from domovoi.plugins_runtime.manifest import parse_manifest_dir
from domovoi.sdk import ContainerExpectation

from domovoi_plugin_jellyfin import guard, provision, server

from tests.conftest import make_settings, requires_db

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def test_the_manifest_declares_the_server_container() -> None:
    (decl,) = parse_manifest_dir(PLUGIN_ROOT).containers
    assert (decl.id, decl.name, decl.required) == ("server", "domovoi-jellyfin", True)
    # R7-JELLYFIN-5: the image a fresh install runs, pinned by digest.
    assert decl.image == provision.PINNED_IMAGE
    assert decl.pinned


@pytest.fixture(autouse=True)
def _fresh_flags(monkeypatch):
    monkeypatch.setattr(server, "_RECONCILING", 0)
    monkeypatch.setattr(server, "_CONVERGED_ONCE", True)


async def _set_row(**fields) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    async with engine.begin() as conn:
        await conn.execute(text(f"UPDATE plugin_jellyfin.jellyfin_server SET {sets} WHERE id = 1"), fields)


@requires_db
async def test_unmanaged_is_not_watched(live_sdk) -> None:
    live_sdk.config = make_settings(manage_server=False)
    exp = await guard.expectation(live_sdk)
    assert isinstance(exp, ContainerExpectation) and exp.state == "unmanaged"


@requires_db
async def test_busy_until_the_first_reconcile_after_a_start(live_sdk, monkeypatch) -> None:
    monkeypatch.setattr(server, "_CONVERGED_ONCE", False)
    exp = await guard.expectation(live_sdk)
    assert exp.busy and exp.state == "running"


@requires_db
async def test_reports_what_it_last_created_and_waits_for_a_recreate(live_sdk) -> None:
    await server.ensure_row(live_sdk)
    await _set_row(container_name="domovoi-jellyfin", image_tag="jellyfin/jellyfin:10.9",
                   desired_state="running", setup_requested=True)
    live_sdk.config = make_settings(image_tag="jellyfin/jellyfin:10.9")
    exp = await guard.expectation(live_sdk)
    assert (exp.name, exp.image, exp.state, exp.busy) == (
        "domovoi-jellyfin", "jellyfin/jellyfin:10.9", "running", False)
    # The household changed the image: the row (what runs) still says
    # 10.9 until the watchdog recreates it, and the guard waits.
    live_sdk.config = make_settings(image_tag="jellyfin/jellyfin:10.10")
    exp = await guard.expectation(live_sdk)
    assert exp.image == "jellyfin/jellyfin:10.9" and exp.busy
    assert exp.pulling == "jellyfin/jellyfin:10.10"


@requires_db
async def test_stopped_on_purpose(live_sdk) -> None:
    await server.ensure_row(live_sdk)
    await _set_row(desired_state="stopped", setup_requested=True)
    exp = await guard.expectation(live_sdk)
    assert exp.state == "stopped" and not exp.busy


@requires_db
async def test_a_fresh_install_waiting_for_setup_is_not_missing(live_sdk) -> None:
    """R7-JELLYFIN-1: no container until an admin sets the server up, and
    the guard is not told one should be running."""
    await server.ensure_row(live_sdk)
    exp = await guard.expectation(live_sdk)
    assert exp.state == "unmanaged" and not exp.busy


@requires_db
async def test_an_invalid_or_core_container_name_is_never_reported(live_sdk) -> None:
    """R7-JELLYFIN-8: the guard is not told the core's database is Jellyfin."""
    await server.ensure_row(live_sdk)
    for name in ("domovoi-postgres", "-v", "domovoi-mpd-kitchen"):
        live_sdk.config = make_settings(container_name=name)
        exp = await guard.expectation(live_sdk)
        assert exp.state == "unmanaged", name


@requires_db
async def test_busy_while_reconcile_runs(live_sdk, monkeypatch) -> None:
    await server.ensure_row(live_sdk)
    await _set_row(setup_requested=True)
    seen: list[bool] = []

    async def fake_ensure(**kw):
        seen.append((await guard.expectation(live_sdk)).busy)
        return "recreated", "sig"

    async def no_container(name):
        return None

    async def no_engine():
        return ("29.2.1", "linux", "Docker Desktop 4.63.0")

    monkeypatch.setattr(provision, "docker_available", lambda: True)
    monkeypatch.setattr(provision, "container_state", no_container)
    monkeypatch.setattr(provision, "engine_info", no_engine)
    monkeypatch.setattr(provision, "ensure_container", fake_ensure)
    monkeypatch.setattr(server, "_CONVERGED_ONCE", False)
    assert await server.reconcile(live_sdk) == "recreated"
    assert seen == [True]
    assert server.converged_once() and not server.reconciling()
    assert not (await guard.expectation(live_sdk)).busy
