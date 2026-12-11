"""SIB-8 — what the open /state read hands out, and the warning it
raises about an external server reached over plain http.

The payload shaping and the warning are DB-free; the full round trip
through the router is checked against the test DB.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from domovoi_plugin_jellyfin import core as core_mod
from domovoi_plugin_jellyfin import disclosure, provision, server

from tests.conftest import make_settings, requires_db

ROW = {
    "id": 1,
    "managed": True,
    "desired_state": "running",
    "status": "online",
    "container_state": "running",
    "container_name": "domovoi-jellyfin",
    "image_tag": "jellyfin/jellyfin:latest",
    "http_port": 8096,
    "external_url": None,
    "mounts_signature": "deadbeef",
    "server_name": "Home",
    "version": "10.9.0",
    "server_id": "abc",
    "setup_complete": True,
    "setup_requested": True,
    "movie_count": 12,
    "series_count": 3,
    "episode_count": 40,
    "last_error": None,
    "last_checked_at": datetime(2026, 9, 22, 12, 0, tzinfo=timezone.utc),
    "last_online_at": None,
    "created_at": datetime(2026, 9, 1, tzinfo=timezone.utc),
    "updated_at": datetime(2026, 9, 22, tzinfo=timezone.utc),
}


# ─── the payload ───────────────────────────────────────────────────────────
def test_the_state_payload_carries_only_the_named_columns():
    payload = core_mod._row_payload(ROW)
    assert set(payload) == set(core_mod.STATE_COLUMNS)
    assert "mounts_signature" not in payload
    assert payload["status"] == "online"
    assert payload["last_checked_at"] == "2026-09-22T12:00:00+00:00"


def test_a_column_added_later_is_not_published_by_accident():
    payload = core_mod._row_payload({**ROW, "admin_api_key": "sekrit"})
    assert "admin_api_key" not in payload


def test_no_row_is_no_payload():
    assert core_mod._row_payload(None) is None


# ─── docker's words without the host's paths ───────────────────────────────
@pytest.mark.parametrize(
    "raw,gone",
    [
        (r'docker run: invalid mount config for type "bind": bind source '
         r'path does not exist: C:\Users\alex\Videos\Movies',
         r"C:\Users\alex\Videos\Movies"),
        ("docker run: error while creating mount source path "
         "'/home/alex/media/tv': permission denied",
         "/home/alex/media/tv"),
        ("docker run: invalid spec: \\\\nas\\media\\films", "\\\\nas"),
    ],
)
def test_reconcile_errors_keep_the_reason_and_drop_the_paths(raw, gone):
    redacted = provision.redact_paths(raw)
    assert gone not in redacted
    assert "<path>" in redacted
    assert "docker run" in redacted


def test_a_message_without_paths_is_untouched():
    msg = "docker run: port is already allocated"
    assert provision.redact_paths(msg) == msg


# ─── R7-JELLYFIN-4: the open read says a fixed reason, never Docker's words ─
@pytest.mark.parametrize(
    "raw,reason",
    [
        ("RuntimeError: docker run x: Bind for 0.0.0.0:8096 failed: port is already allocated",
         disclosure.PORT_IN_USE),
        ("RuntimeError: docker run x: invalid mount config: bind source path does not "
         "exist: /Volumes/Home Videos/alex/2019", disclosure.MOUNT_FAILED),
        ("RuntimeError: docker run x: error mounting /tank/films/kids: permission denied",
         disclosure.MOUNT_FAILED),
        ("RuntimeError: docker run x: pull access denied for jellyfin/jellyfin",
         disclosure.IMAGE_UNAVAILABLE),
        ("InternetTurnedOff: the Jellyfin server image", disclosure.INTERNET_OFF),
        ("RuntimeError: Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
         disclosure.DOCKER_DOWN),
        ("RuntimeError: docker run x: something new under /storage/alex/films", disclosure.OTHER),
    ],
)
def test_reconcile_errors_become_a_fixed_reason(raw, reason):
    assert disclosure.classify(raw) == reason


def test_the_open_payload_never_carries_dockers_words():
    """A row an older build wrote (Docker's text, a path the deny-list
    missed) is shown as a fixed reason; an address loses its password."""
    payload = core_mod._row_payload({
        **ROW,
        "status": "error",
        "last_error": "docker run: bind source path does not exist: /volume1/alex/Home Videos",
        "external_url": "http://alex:test-password@192.168.1.20:8096/",
    })
    assert payload["last_error"] == disclosure.MOUNT_FAILED
    assert "alex" not in payload["external_url"] and "test-password" not in payload["external_url"]
    assert payload["external_url"] == "http://192.168.1.20:8096/"


def test_the_plugins_own_messages_pass_through():
    for msg in (disclosure.NO_DOCKER, disclosure.BAD_NAME, disclosure.INTERNET_OFF):
        assert disclosure.public_error(msg) == msg
    assert disclosure.public_error(None) is None


# ─── the external-server warning ───────────────────────────────────────────
def test_a_managed_server_warns_about_nothing(stub_sdk):
    stub_sdk.config = make_settings(
        manage_server=True, external_url="http://192.168.0.50:8096"
    )
    assert core_mod.external_url_warning(stub_sdk) is None


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8096", "http://localhost:8096",
            "https://jellyfin.example.com", ""]
)
def test_loopback_and_https_external_servers_are_fine(stub_sdk, url):
    stub_sdk.config = make_settings(manage_server=False, external_url=url)
    assert core_mod.external_url_warning(stub_sdk) is None


@pytest.mark.parametrize(
    "url", ["http://192.168.0.50:8096", "http://jellyfin.lan:8096"]
)
def test_plain_http_to_another_host_is_warned_about(stub_sdk, url):
    stub_sdk.config = make_settings(manage_server=False, external_url=url)
    warning = core_mod.external_url_warning(stub_sdk)
    assert warning and "plain http" in warning and "API key" in warning


# ─── the whole read ────────────────────────────────────────────────────────
@requires_db
async def test_state_reads_the_row_and_carries_the_warning(live_sdk):
    live_sdk.config = make_settings(
        manage_server=False, external_url="http://192.168.0.50:8096"
    )
    await server.ensure_row(live_sdk)
    await server._update_row(
        live_sdk,
        {"status": "error",
         "last_error": r"docker run: bind source path does not exist: "
                       r"C:\Users\alex\Videos"},
        notify_reason=None,
    )

    app = FastAPI()
    app.include_router(
        core_mod._build_core_router(live_sdk), prefix="/v1/plugins/jellyfin"
    )
    with TestClient(app) as c:
        body = c.get("/v1/plugins/jellyfin/state").json()

    assert set(body["server"]) == set(core_mod.STATE_COLUMNS)
    assert r"C:\Users\alex\Videos" not in body["server"]["last_error"]
    assert len(body["warnings"]) == 1
