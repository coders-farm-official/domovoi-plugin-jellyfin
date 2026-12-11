"""server.py tests.

Unit tier: probe-target selection + unanswered-probe classification.
Live tier (requires_db): row lifecycle, reconcile convergence writes,
probe/status persistence, and the notify-on-visible-change discipline —
docker and HTTP monkeypatched throughout (no containers in tests).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from sqlalchemy import text

from domovoi.db.session import engine

from domovoi_plugin_jellyfin import disclosure, provision, server

from tests.conftest import make_settings, requires_db


async def _set_row(**fields) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    async with engine.begin() as conn:
        await conn.execute(
            text(f"UPDATE plugin_jellyfin.jellyfin_server SET {sets} WHERE id = 1"), fields
        )


# ─── unit: probe_base_url ────────────────────────────────────────────────

def test_probe_base_url_managed(stub_sdk):
    stub_sdk.config = make_settings(manage_server=True, http_port=9096)
    assert server.probe_base_url(stub_sdk) == "http://127.0.0.1:9096"


def test_probe_base_url_external(stub_sdk):
    stub_sdk.config = make_settings(
        manage_server=False, external_url="http://192.168.1.20:8096/"
    )
    assert server.probe_base_url(stub_sdk) == "http://192.168.1.20:8096"


def test_probe_base_url_external_unset(stub_sdk):
    stub_sdk.config = make_settings(manage_server=False, external_url="  ")
    assert server.probe_base_url(stub_sdk) is None


def test_probe_base_url_external_must_be_a_web_address(stub_sdk):
    """R7-JELLYFIN-8: only http(s) is probed."""
    for url in ("javascript:alert(1)", "file:///etc/passwd", "ftp://192.168.1.20/"):
        stub_sdk.config = make_settings(manage_server=False, external_url=url)
        assert server.probe_base_url(stub_sdk) is None, url


# ─── unit: which image, and when a container may exist ───────────────────

def test_effective_image_fresh_install_is_the_pinned_one():
    assert server.effective_image(make_settings(), None) == provision.PINNED_IMAGE
    # The migration's column default is not "what was created".
    row = {"mounts_signature": None, "image_tag": "jellyfin/jellyfin:latest"}
    assert server.effective_image(make_settings(), row) == provision.PINNED_IMAGE


def test_effective_image_keeps_what_an_existing_install_runs():
    """An upgrade never moves a running install to another Jellyfin."""
    row = {"mounts_signature": "image=jellyfin/jellyfin:latest|port=8096",
           "image_tag": "jellyfin/jellyfin:latest"}
    assert server.effective_image(make_settings(), row) == "jellyfin/jellyfin:latest"


def test_effective_image_setting_wins():
    row = {"mounts_signature": "x", "image_tag": "jellyfin/jellyfin:latest"}
    cfg = make_settings(image_tag="jellyfin/jellyfin:10.10.7")
    assert server.effective_image(cfg, row) == "jellyfin/jellyfin:10.10.7"


def test_set_up_needs_the_server_to_say_so():
    assert server.is_set_up({"setup_complete": True})
    assert not server.is_set_up({"setup_complete": None})
    assert not server.is_set_up({"setup_complete": False})
    assert not server.may_create({"setup_complete": None, "setup_requested": False})
    assert server.may_create({"setup_complete": None, "setup_requested": True})
    assert server.may_create({"setup_complete": True, "setup_requested": False})


# ─── unit: the API key and plain http (R7-JELLYFIN-6) ─────────────────────

def test_the_key_is_not_sent_over_plain_http_to_another_machine(stub_sdk):
    stub_sdk.config = make_settings(
        manage_server=False, external_url="http://192.168.1.20:8096", api_key="test-key",
    )
    assert not server.key_may_be_sent(stub_sdk)
    assert "not sent" in server.external_url_warning(stub_sdk)
    stub_sdk.config = make_settings(
        manage_server=False, external_url="http://192.168.1.20:8096", api_key="test-key",
        send_key_over_http=True,
    )
    assert server.key_may_be_sent(stub_sdk)
    for url in ("https://jellyfin.example.com", "http://127.0.0.1:8096"):
        stub_sdk.config = make_settings(manage_server=False, external_url=url, api_key="k")
        assert server.key_may_be_sent(stub_sdk)


# ─── unit: unanswered-probe classification ───────────────────────────────

def _classify(**over):
    base = dict(
        managed=True, has_target=True, desired_state="running",
        docker_state=None, grace_sec=90.0,
    )
    base.update(over)
    return server._classify_unanswered(**base)


def test_classify_unmanaged():
    assert _classify(managed=False, has_target=False) == "unknown"
    assert _classify(managed=False, has_target=True) == "offline"


def test_classify_no_container():
    assert _classify(docker_state=None, desired_state="running") == "missing"
    assert _classify(docker_state=None, desired_state="stopped") == "stopped"


def test_classify_container_not_running():
    assert _classify(docker_state=("exited", None)) == "stopped"


def test_classify_grace_window():
    just_started = datetime.now(timezone.utc) - timedelta(seconds=5)
    long_ago = datetime.now(timezone.utc) - timedelta(seconds=600)
    assert _classify(docker_state=("running", just_started)) == "starting"
    assert _classify(docker_state=("running", long_ago)) == "offline"
    # No StartedAt at all -> can't justify the grace window; be honest.
    assert _classify(docker_state=("running", None)) == "offline"


# ─── live tier ───────────────────────────────────────────────────────────

pytestmark_db = requires_db


class _FakeProbe:
    """Swappable JellyfinProbe double — class attributes set per test."""

    info: dict[str, Any] | None = None
    counts: dict[str, int] | None = None
    keys: list[str] = []

    def __init__(self, http_factory, base_url, *, api_key="", timeout=5.0):
        self.base_url = base_url
        type(self).keys.append(api_key)

    async def public_info(self):
        return type(self).info

    async def item_counts(self):
        return type(self).counts


def _patch_docker(
    monkeypatch, *, available=True, state=None, ensure=("created", "sig-1"),
    owned=True, engine=("29.2.1", "linux", "Docker Desktop 4.63.0"),
):
    """Every docker call server.py makes, faked (no docker in tests)."""
    calls = {"ensure": [], "stop": []}

    async def fake_state(name):
        return state

    async def fake_owned(name):
        return None if state is None else owned

    async def fake_engine():
        return engine

    monkeypatch.setattr(provision, "container_owned_label", fake_owned)
    monkeypatch.setattr(provision, "engine_info", fake_engine)

    async def fake_ensure(**kwargs):
        calls["ensure"].append(kwargs)
        return ensure

    async def fake_stop(name):
        calls["stop"].append(name)

    monkeypatch.setattr(provision, "docker_available", lambda: available)
    monkeypatch.setattr(provision, "container_state", fake_state)
    monkeypatch.setattr(provision, "ensure_container", fake_ensure)
    monkeypatch.setattr(provision, "stop_container", fake_stop)
    return calls


@requires_db
async def test_ensure_row_idempotent(live_sdk):
    await server.ensure_row(live_sdk)
    await server.ensure_row(live_sdk)
    row = await server.read_row(live_sdk)
    assert row is not None
    assert row["desired_state"] == "running"
    assert row["status"] == "unknown"


@requires_db
async def test_set_desired_state_persists_and_notifies(live_sdk):
    await server.ensure_row(live_sdk)
    await server.set_desired_state(live_sdk, "stopped")
    row = await server.read_row(live_sdk)
    assert row["desired_state"] == "stopped"
    assert ("server_changed", "desired_stopped") in live_sdk.realtime.notified


@requires_db
async def test_a_fresh_install_creates_nothing_until_an_admin_asks(live_sdk, monkeypatch):
    """R7-JELLYFIN-1: installing the plugin starts no server."""
    await server.ensure_row(live_sdk)
    calls = _patch_docker(monkeypatch, state=None)
    assert await server.reconcile(live_sdk) == "awaiting-setup"
    assert calls["ensure"] == []


@requires_db
async def test_reconcile_creates_and_records_shape(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    calls = _patch_docker(monkeypatch, ensure=("created", "sig-abc"))
    action = await server.reconcile(live_sdk)
    assert action == "created"
    assert len(calls["ensure"]) == 1
    row = await server.read_row(live_sdk)
    assert row["mounts_signature"] == "sig-abc"
    assert row["image_tag"] == provision.PINNED_IMAGE
    assert row["http_port"] == 8096
    assert row["last_error"] is None
    assert ("server_changed", "container_created") in live_sdk.realtime.notified


@requires_db
async def test_before_setup_loopback_and_no_media(live_sdk, monkeypatch, tmp_path):
    """R7-JELLYFIN-1: until the server has its admin, the container is on
    127.0.0.1 with no media; once it has, on the LAN with the folders."""
    music, films = tmp_path / "music", tmp_path / "Films"
    music.mkdir()
    films.mkdir()
    live_sdk.config = make_settings(media_dirs=str(films), mount_music=True)
    monkeypatch.setattr(type(live_sdk.core_config), "music_dir", property(lambda self: str(music)),
                        raising=False)
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    calls = _patch_docker(monkeypatch, ensure=("created", "sig-1"))

    await server.reconcile(live_sdk)              # no container yet
    first = calls["ensure"][-1]
    assert first["lan"] is False and first["mounts"] == []

    # The plugin's own container is up, its wizard not done.
    calls = _patch_docker(monkeypatch, state=("running", None), ensure=("ok", "sig-1"))
    await _set_row(setup_complete=False)
    await server.reconcile(live_sdk)
    assert calls["ensure"][-1]["lan"] is False and calls["ensure"][-1]["mounts"] == []

    await _set_row(setup_complete=True)           # its admin account exists
    await server.reconcile(live_sdk)
    last = calls["ensure"][-1]
    assert last["lan"] is True
    assert {c for _, c in last["mounts"]} == {"/media/music", "/media/films"}


@requires_db
async def test_an_existing_set_up_install_keeps_its_image_and_the_lan(live_sdk, monkeypatch):
    """Upgrading from 1.1.0: the row says the server was set up and what it
    was created with; it stays on the LAN on that image."""
    await server.ensure_row(live_sdk)
    await _set_row(mounts_signature="image=jellyfin/jellyfin:latest|port=8096",
                   image_tag="jellyfin/jellyfin:latest", setup_complete=True,
                   setup_requested=True)
    # 1.1.0 made it without a label: adopted by the row's record.
    calls = _patch_docker(monkeypatch, state=("running", None), owned=False,
                          ensure=("recreated", "sig-new"))
    assert await server.reconcile(live_sdk) == "recreated"
    (ensure,) = calls["ensure"]
    assert ensure["image"] == "jellyfin/jellyfin:latest"
    assert ensure["lan"] is True


# ─── delta item 1: the "set up" flag is a fact about OUR running container ─

@requires_db
async def test_after_a_reset_a_new_container_starts_on_loopback(live_sdk, monkeypatch, tmp_path):
    """docker rm -f + volume rm (the README's reset), or re-enabling after
    that wipe: the row still says "set up", no container exists. The new
    blank server is created on loopback with no media, and the flag is
    cleared until the new server says so itself."""
    films = tmp_path / "Films"
    films.mkdir()
    live_sdk.config = make_settings(media_dirs=str(films))
    await server.ensure_row(live_sdk)
    await _set_row(mounts_signature="sig-old", setup_complete=True, setup_requested=True)
    calls = _patch_docker(monkeypatch, state=None, ensure=("created", "sig-1"))
    await server.reconcile(live_sdk)
    (ensure,) = calls["ensure"]
    assert ensure["lan"] is False and ensure["mounts"] == []
    assert (await server.read_row(live_sdk))["setup_complete"] is None


@requires_db
async def test_external_then_managed_starts_on_loopback(live_sdk, monkeypatch):
    """Manage the server off: an external server's "set up" is never stored,
    and switching to managed creates nothing until an admin asks; then on
    loopback."""
    await server.ensure_row(live_sdk)
    live_sdk.config = make_settings(manage_server=False, external_url="http://192.168.1.20:8096")
    calls = _patch_docker(monkeypatch, state=None)
    monkeypatch.setattr(server, "JellyfinProbe", _FakeProbe)
    _FakeProbe.info = {"server_name": "theirs", "version": "10.10.3",
                       "server_id": "abc", "setup_complete": True}
    _FakeProbe.counts = None
    await server.reconcile(live_sdk)
    row = await server.probe_and_update(live_sdk)
    assert row["setup_complete"] is None and row["status"] == "online"

    live_sdk.config = make_settings(manage_server=True)
    assert await server.reconcile(live_sdk) == "awaiting-setup"
    assert calls["ensure"] == []
    await server.request_setup(live_sdk)
    await server.reconcile(live_sdk)
    assert calls["ensure"][-1]["lan"] is False


@requires_db
async def test_switching_external_off_clears_a_stored_flag(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    await _set_row(setup_complete=True, setup_requested=True)
    live_sdk.config = make_settings(manage_server=False, external_url="http://192.168.1.20:8096")
    _patch_docker(monkeypatch, state=None)
    await server.reconcile(live_sdk)
    assert (await server.read_row(live_sdk))["setup_complete"] is None


@requires_db
async def test_another_listener_on_the_port_is_not_believed(live_sdk, monkeypatch):
    """The plugin's container isn't running (or isn't ours), something else
    answers 127.0.0.1:PORT with "set up": the flag is not stored."""
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    monkeypatch.setattr(server, "JellyfinProbe", _FakeProbe)
    _FakeProbe.info = {"server_name": "native", "version": "10.10.3",
                       "server_id": "abc", "setup_complete": True}
    _FakeProbe.counts = None
    for state, owned in ((None, True), (("exited", None), True), (("running", None), False)):
        _patch_docker(monkeypatch, state=state, owned=owned)
        row = await server.probe_and_update(live_sdk)
        assert row["setup_complete"] is None, (state, owned)
    _patch_docker(monkeypatch, state=("running", None), owned=True)
    row = await server.probe_and_update(live_sdk)
    assert row["setup_complete"] is True


@requires_db
async def test_a_refresh_opens_up_as_soon_as_the_server_says_set_up(live_sdk, monkeypatch):
    """After a recreate the container comes back on loopback; the same
    refresh pass moves it to the LAN once its own server says it is set up."""
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    calls = _patch_docker(monkeypatch, state=("running", None), ensure=("ok", "sig"))
    monkeypatch.setattr(server, "JellyfinProbe", _FakeProbe)
    _FakeProbe.info = {"server_name": "Jellyfin", "version": "10.10.3",
                       "server_id": "abc", "setup_complete": True}
    _FakeProbe.counts = None
    await server.refresh(live_sdk)
    assert [e["lan"] for e in calls["ensure"]] == [False, True]


# ─── recheck item 1: the port must be our container's ────────────────────

@requires_db
async def test_a_port_change_never_believes_another_listener(live_sdk, monkeypatch):
    """Our container runs on 8096 (loopback phase); the port setting moves to
    8920 where something else answers "set up". Before the recreate, the
    flag is not stored and the password is not sent."""
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    await _set_row(http_port=8096, mounts_signature="label=org.domovoi.plugin|publish=loopback")
    live_sdk.config = make_settings(http_port=8920)
    _patch_docker(monkeypatch, state=("running", None), owned=True)
    monkeypatch.setattr(server, "JellyfinProbe", _FakeProbe)
    _FakeProbe.info = {"server_name": "native", "version": "10.10.3",
                       "server_id": "abc", "setup_complete": True}
    _FakeProbe.counts = None
    row = await server.probe_and_update(live_sdk)
    assert row["setup_complete"] is None

    _wizard(monkeypatch, before=_UNSET, after=_SET)
    _patch_docker(monkeypatch, state=("running", None), owned=True)
    with pytest.raises(server.SetupNotPossible) as e:
        await server.create_admin_account(live_sdk, "alex", "test-password")
    assert e.value.status == 409 and _WizardProbe.created == []


# ─── recheck item 2: adoption by the row is for 1.1.0 containers only ────

@requires_db
async def test_an_unlabelled_container_made_after_111_is_not_adopted(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    sig_111 = provision.signature(image=provision.PINNED_IMAGE, http_port=8096, mounts=[], lan=False)
    assert "label=" in sig_111
    await _set_row(mounts_signature=sig_111, container_name="domovoi-jellyfin")
    calls = _patch_docker(monkeypatch, state=("running", None), owned=False)
    assert await server.reconcile(live_sdk) == "foreign"
    assert calls["ensure"] == [] and calls["stop"] == []


@requires_db
async def test_the_name_is_recorded_only_with_a_container(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    live_sdk.config = make_settings(container_name="jf-new")
    _patch_docker(monkeypatch, state=None)
    assert await server.reconcile(live_sdk) == "awaiting-setup"     # nobody asked
    await _set_row(desired_state="stopped", setup_requested=True)
    await server.reconcile(live_sdk)                                  # stopped
    assert (await server.read_row(live_sdk))["container_name"] == "domovoi-jellyfin"


# ─── recheck item 3: closing is as quick as opening; nothing vanished ────

@requires_db
async def test_a_refresh_closes_as_soon_as_the_server_says_not_set_up(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    await _set_row(setup_complete=True, setup_requested=True)
    calls = _patch_docker(monkeypatch, state=("running", None), ensure=("ok", "sig"))
    monkeypatch.setattr(server, "JellyfinProbe", _FakeProbe)
    _FakeProbe.info = {"server_name": "Jellyfin", "version": "10.10.3",
                       "server_id": "abc", "setup_complete": False}
    _FakeProbe.counts = None
    await server.refresh(live_sdk)
    assert [e["lan"] for e in calls["ensure"]] == [True, False]


@requires_db
async def test_a_container_that_vanished_mid_pass_clears_the_flag(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    await _set_row(setup_complete=True, setup_requested=True, mounts_signature="label=x")
    _patch_docker(monkeypatch, state=("running", None), ensure=("vanished", "label=x"))
    assert await server.reconcile(live_sdk) == "vanished"
    assert (await server.read_row(live_sdk))["setup_complete"] is None


# ─── recheck item 4: the engine check fails closed ───────────────────────

@requires_db
async def test_an_unreadable_engine_refuses_the_setup_phase(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    calls = _patch_docker(monkeypatch, state=None, engine=None)
    assert await server.reconcile(live_sdk) == "error"
    assert calls["ensure"] == []
    assert (await server.read_row(live_sdk))["last_error"] == disclosure.ENGINE_UNKNOWN


# ─── recheck item 5: the setup step has an overall deadline ──────────────

@requires_db
async def test_a_dripping_setup_hits_the_deadline(live_sdk, monkeypatch):
    import asyncio

    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    _wizard(monkeypatch, before=_UNSET, after=_SET)

    async def slow(self, username, password):
        await asyncio.sleep(30)

    monkeypatch.setattr(_WizardProbe, "create_first_admin", slow)
    monkeypatch.setattr(server, "SETUP_DEADLINE_SEC", 0.2)
    with pytest.raises(server.SetupNotPossible) as e:
        await asyncio.wait_for(server.create_admin_account(live_sdk, "alex", "test-password"), 5)
    assert e.value.status == 504
    assert not server._SETUP_LOCK.locked()


# ─── delta item 2: only the plugin's own container is touched ────────────

@requires_db
async def test_a_container_that_isnt_ours_is_left_alone(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    for desired in ("running", "stopped"):
        await _set_row(desired_state=desired)
        calls = _patch_docker(monkeypatch, state=("running", None), owned=False)
        assert await server.reconcile(live_sdk) == "foreign"
        assert calls["ensure"] == [] and calls["stop"] == []
        assert (await server.read_row(live_sdk))["last_error"] == disclosure.FOREIGN_CONTAINER


@requires_db
async def test_a_leftover_container_waits_for_an_admin(live_sdk, monkeypatch):
    """A fresh row and a labelled leftover: nothing happens until Set up."""
    await server.ensure_row(live_sdk)
    calls = _patch_docker(monkeypatch, state=("running", None), owned=True)
    assert await server.reconcile(live_sdk) == "awaiting-setup"
    assert calls["ensure"] == [] and calls["stop"] == []


@requires_db
async def test_recreate_refuses_a_container_that_isnt_ours(live_sdk, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from domovoi_plugin_jellyfin import core as core_mod

    await server.ensure_row(live_sdk)
    _patch_docker(monkeypatch, state=("running", None), owned=False)
    removed: list[str] = []

    async def fake_remove(name):
        removed.append(name)

    monkeypatch.setattr(provision, "remove_container", fake_remove)
    app = FastAPI()
    app.include_router(core_mod._build_core_router(live_sdk), prefix="/v1/plugins/jellyfin")
    with TestClient(app) as c:
        resp = c.post("/v1/plugins/jellyfin/server/recreate")
    assert resp.status_code == 409 and removed == []


# ─── delta item 3: an engine where loopback may not be loopback ──────────

@requires_db
async def test_an_old_linux_engine_never_runs_an_open_wizard(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    calls = _patch_docker(monkeypatch, state=("running", None),
                          engine=("27.5.1", "linux", "Docker Engine - Community"))
    assert await server.reconcile(live_sdk) == "error"
    assert calls["ensure"] == [] and calls["stop"] == ["domovoi-jellyfin"]
    assert (await server.read_row(live_sdk))["last_error"] == disclosure.OLD_ENGINE
    # A server that is already set up is not affected.
    await _set_row(setup_complete=True)
    calls = _patch_docker(monkeypatch, state=("running", None), ensure=("ok", "s"),
                          engine=("27.5.1", "linux", "Docker Engine - Community"))
    assert await server.reconcile(live_sdk) == "ok"


@requires_db
async def test_a_bad_container_name_never_reaches_docker(live_sdk, monkeypatch):
    """R7-JELLYFIN-8."""
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    live_sdk.config = make_settings(container_name="domovoi-postgres")
    calls = _patch_docker(monkeypatch, state=("running", None))
    assert await server.reconcile(live_sdk) == "error"
    assert calls["ensure"] == [] and calls["stop"] == []
    row = await server.read_row(live_sdk)
    assert row["last_error"] == disclosure.RESERVED_NAME


@requires_db
async def test_reconcile_quiet_when_converged(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    _patch_docker(monkeypatch, ensure=("ok", "sig-abc"))
    await server.reconcile(live_sdk)
    assert live_sdk.realtime.notified == []


@requires_db
async def test_reconcile_respects_desired_stopped(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    await server.set_desired_state(live_sdk, "stopped")
    calls = _patch_docker(monkeypatch, state=("running", None))
    action = await server.reconcile(live_sdk)
    assert action == "stopped"
    assert calls["stop"] == ["domovoi-jellyfin"]
    assert calls["ensure"] == []          # never ensures while stopped


@requires_db
async def test_reconcile_without_docker_lands_error(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    monkeypatch.setattr(provision, "docker_available", lambda: False)
    action = await server.reconcile(live_sdk)
    assert action == "no-docker"
    row = await server.read_row(live_sdk)
    assert row["status"] == "error"
    assert "docker" in row["last_error"]


@requires_db
async def test_reconcile_failure_is_contained(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)

    async def boom(**kwargs):
        raise RuntimeError("docker run failed: no space left")

    _patch_docker(monkeypatch, state=None)
    monkeypatch.setattr(provision, "ensure_container", boom)
    action = await server.reconcile(live_sdk)
    assert action == "error"
    row = await server.read_row(live_sdk)
    assert row["status"] == "error"
    # A fixed reason on the row (R7-JELLYFIN-4); Docker's words go to the log.
    assert row["last_error"] == disclosure.DISK_FULL


@requires_db
async def test_probe_online_then_stable_then_offline(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    monkeypatch.setattr(server, "JellyfinProbe", _FakeProbe)
    monkeypatch.setattr(provision, "docker_available", lambda: True)

    started = datetime.now(timezone.utc) - timedelta(seconds=600)

    async def fake_state(name):
        return ("running", started)

    _patch_docker(monkeypatch, state=("running", started))
    monkeypatch.setattr(provision, "container_state", fake_state)

    # 1. Comes online: identity + counts land, notify fires.
    _FakeProbe.info = {
        "server_name": "hearth", "version": "10.10.3",
        "server_id": "abc", "setup_complete": True,
    }
    _FakeProbe.counts = {"movie_count": 12, "series_count": 3, "episode_count": 40}
    row = await server.probe_and_update(live_sdk)
    assert row["status"] == "online"
    assert row["server_name"] == "hearth"
    assert row["movie_count"] == 12
    assert row["last_online_at"] is not None
    assert ("server_changed", "status_online") in live_sdk.realtime.notified

    # 2. Same answer: no new notify (the quiet-when-stable discipline).
    live_sdk.realtime.notified.clear()
    await server.probe_and_update(live_sdk)
    assert live_sdk.realtime.notified == []

    # 3. Stops answering (container still 'running', started long ago):
    #    offline, identity retained, notify fires once.
    _FakeProbe.info = None
    _FakeProbe.counts = None
    row = await server.probe_and_update(live_sdk)
    assert row["status"] == "offline"
    assert row["server_name"] == "hearth"      # last-known identity kept
    assert ("server_changed", "status_offline") in live_sdk.realtime.notified


@requires_db
async def test_a_server_that_doesnt_say_keeps_what_was_known(live_sdk, monkeypatch):
    """A set-up server whose answer lacks the wizard field is not flipped
    back; a new one is never called set up."""
    await server.ensure_row(live_sdk)
    await _set_row(setup_complete=True)
    monkeypatch.setattr(server, "JellyfinProbe", _FakeProbe)
    monkeypatch.setattr(provision, "docker_available", lambda: False)
    _FakeProbe.info = {"server_name": "hearth", "version": "10.10.3",
                       "server_id": "abc", "setup_complete": None}
    _FakeProbe.counts = None
    row = await server.probe_and_update(live_sdk)
    assert row["setup_complete"] is True


@requires_db
async def test_the_probe_never_hands_docker_a_bad_name(live_sdk, monkeypatch):
    """Info item: the probe's docker inspect takes no unchecked name."""
    await server.ensure_row(live_sdk)
    monkeypatch.setattr(server, "JellyfinProbe", _FakeProbe)
    _FakeProbe.info = None
    seen: list[str] = []
    _patch_docker(monkeypatch)

    async def fake_state(name):
        seen.append(name)
        return None

    monkeypatch.setattr(provision, "container_state", fake_state)
    live_sdk.config = make_settings(container_name="--format={{json .}}")
    await server.probe_and_update(live_sdk)
    assert seen == []


@requires_db
async def test_the_probe_keeps_the_key_off_plain_http(live_sdk, monkeypatch):
    """R7-JELLYFIN-6."""
    await server.ensure_row(live_sdk)
    monkeypatch.setattr(server, "JellyfinProbe", _FakeProbe)
    _FakeProbe.keys = []
    _FakeProbe.info = None
    live_sdk.config = make_settings(
        manage_server=False, external_url="http://192.168.1.20:8096", api_key="test-key",
    )
    await server.probe_and_update(live_sdk)
    live_sdk.config = make_settings(
        manage_server=False, external_url="https://jellyfin.example.com", api_key="test-key",
    )
    await server.probe_and_update(live_sdk)
    assert _FakeProbe.keys == ["", "test-key"]


# ─── first-run setup over loopback (R7-JELLYFIN-1) ───────────────────────

class _WizardProbe:
    """JellyfinProbe double for the setup step."""

    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    created: list[tuple[str, str, str]] = []

    def __init__(self, http_factory, base_url, *, api_key="", timeout=5.0):
        self.base_url = base_url

    async def public_info(self):
        return type(self).before

    async def item_counts(self):
        return None

    async def create_first_admin(self, username, password):
        type(self).created.append((self.base_url, username, password))
        type(self).before = type(self).after     # the server now says so


def _wizard(monkeypatch, *, before, after):
    _WizardProbe.before, _WizardProbe.after, _WizardProbe.created = before, after, []
    monkeypatch.setattr(server, "JellyfinProbe", _WizardProbe)
    refreshes: list[str] = []
    monkeypatch.setattr(server, "refresh_soon", lambda sdk, *, reason: refreshes.append(reason))
    _patch_docker(monkeypatch, state=("running", None))   # the plugin's own container
    return refreshes


_UNSET = {"server_name": "Jellyfin", "version": "10.10.3", "server_id": "abc", "setup_complete": False}
_SET = {**_UNSET, "setup_complete": True}


@requires_db
async def test_setup_creates_the_admin_over_loopback_then_opens_up(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    refreshes = _wizard(monkeypatch, before=_UNSET, after=_SET)
    row = await server.create_admin_account(live_sdk, "alex", "test-password")
    assert _WizardProbe.created == [("http://127.0.0.1:8096", "alex", "test-password")]
    assert row["setup_complete"] is True
    assert refreshes == ["setup_complete"]       # the LAN recreate follows
    # The password is nowhere on the row.
    assert "test-password" not in repr(await server.read_row(live_sdk))


@pytest.mark.parametrize("before", [_SET, {**_UNSET, "setup_complete": None}, None])
@requires_db
async def test_setup_never_runs_on_a_finished_or_silent_server(live_sdk, monkeypatch, before):
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    _wizard(monkeypatch, before=before, after=_SET)
    with pytest.raises(server.SetupNotPossible) as e:
        await server.create_admin_account(live_sdk, "alex", "test-password")
    assert e.value.status == 409
    assert _WizardProbe.created == []


@pytest.mark.parametrize("state,owned", [(None, True), (("exited", None), True),
                                         (("running", None), False)])
@requires_db
async def test_setup_sends_the_password_only_to_our_running_container(live_sdk, monkeypatch,
                                                                      state, owned):
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    _wizard(monkeypatch, before=_UNSET, after=_SET)
    _patch_docker(monkeypatch, state=state, owned=owned)
    with pytest.raises(server.SetupNotPossible) as e:
        await server.create_admin_account(live_sdk, "alex", "test-password")
    assert e.value.status == 409 and _WizardProbe.created == []


@requires_db
async def test_setup_refuses_once_the_row_says_set_up(live_sdk, monkeypatch):
    await server.ensure_row(live_sdk)
    await _set_row(setup_complete=True)
    _wizard(monkeypatch, before=_UNSET, after=_SET)
    with pytest.raises(server.SetupNotPossible):
        await server.create_admin_account(live_sdk, "alex", "test-password")
    assert _WizardProbe.created == []


async def test_setup_is_for_the_managed_server_only(stub_sdk, monkeypatch):
    stub_sdk.config = make_settings(manage_server=False, external_url="http://192.168.1.20:8096")
    _wizard(monkeypatch, before=_UNSET, after=_SET)
    with pytest.raises(server.SetupNotPossible) as e:
        await server.create_admin_account(stub_sdk, "alex", "test-password")
    assert e.value.status == 409 and _WizardProbe.created == []


@pytest.mark.parametrize("username,password", [
    ("", "test-password"), (" alex", "test-password"), ("a/b", "test-password"),
    ("alex", ""), ("alex", "   "), ("alex", "x" * 300), ("alex", "short7!"),
])
async def test_setup_checks_the_account_first(stub_sdk, monkeypatch, username, password):
    _wizard(monkeypatch, before=_UNSET, after=_SET)
    with pytest.raises(server.SetupNotPossible) as e:
        await server.create_admin_account(stub_sdk, username, password)
    assert e.value.status == 400 and _WizardProbe.created == []


@requires_db
async def test_probe_error_status_outranks_unanswered(live_sdk, monkeypatch):
    """A reconcile error explains WHY the probe fails — don't overwrite
    it with a generic 'missing'."""
    await server.ensure_row(live_sdk)
    monkeypatch.setattr(provision, "docker_available", lambda: False)
    await server.reconcile(live_sdk)           # lands status=error
    monkeypatch.setattr(server, "JellyfinProbe", _FakeProbe)
    _FakeProbe.info = None
    row = await server.probe_and_update(live_sdk)
    assert row["status"] == "error"
    assert "docker" in row["last_error"]
