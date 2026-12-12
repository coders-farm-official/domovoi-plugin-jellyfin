"""Core-process entry point: ``register(ctx)``.

Wires, in order:

* config (``JELLYFIN_*`` FieldSpecs) — the handler, worker, and hook
  all read ``sdk.config``, so it must exist first;
* the JellyfinHandler at band 285 (status by voice; start / stop are
  admin-only on the Jellyfin tab, and voice says so);
* the watchdog poll worker (converge + observe every tick);
* the ``jellyfin_provision`` startup hook (ensure the row, then run the
  first convergence pass once the DB is ready);
* the core HTTP router (``/v1/plugins/jellyfin/...``) — start/stop/
  recreate are admin-gated mutations (dashboard buttons proxy through
  ``post_admin``); ``/probe`` is a household action (device tier:
  the household token the Jellyfin tab sends, or an admin Bearer) —
  it runs the docker CLI and an outbound status request, so it is not
  open to a caller with no credential. ``/server/setup`` (admin) creates
  the managed Jellyfin's administrator over loopback (R7-JELLYFIN-1).

Deliberate non-goal: ``on_disable`` does NOT stop the Jellyfin
container. Someone may be mid-movie; disabling a management plugin
should not kill the service it manages (same philosophy as the core's
MPD provisioner: no teardown on disconnect). Uninstalling does (SDK
1.22, ``ctx.on_uninstall``, uninstall.py): keep stops and removes the
plugin's labelled container, purge also deletes its volumes and network;
media folders are never touched. For a DISABLED plugin the core runs
register() in cleanup-only mode (``ctx.cleanup_only``): then only the
settings and the uninstall hook are registered, nothing else.

Import discipline: this module imports only stdlib + the SDK + the
plugin's own light modules — no heavy libraries, nothing that touches
docker at import time.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from domovoi.sdk import PluginSDK, device_endpoint

from domovoi_plugin_jellyfin import disclosure, names, provision, server, uninstall
from domovoi_plugin_jellyfin.handlers.jellyfin import JellyfinHandler
from domovoi_plugin_jellyfin.settings import JELLYFIN_FIELDSPECS, JellyfinSettings
from domovoi_plugin_jellyfin.workers.watchdog import JellyfinWatchdog

log = logging.getLogger(__name__)


def register(ctx: Any) -> None:
    sdk: PluginSDK = ctx.sdk

    # ── Config first — everything below reads sdk.config. ──────────────
    ctx.add_config(JellyfinSettings, JELLYFIN_FIELDSPECS)
    # This house's Docker names (SDK 1.27; bare names on an older core).
    names.bind(ctx)

    # Uninstall (SDK 1.22): remove the container. Additive: a core before 1.22 has
    # no on_uninstall and never loads a disabled plugin for its cleanup, so
    # there uninstalling leaves the server running, as before. Nothing of
    # 1.22 is referenced at import time.
    async def _on_uninstall(data: str) -> None:
        await uninstall.run(sdk, data)

    on_uninstall = getattr(ctx, "on_uninstall", None)
    if on_uninstall is not None:
        on_uninstall(_on_uninstall)
    cleanup_only = bool(getattr(ctx, "cleanup_only", False))
    if cleanup_only:
        # A disabled plugin being uninstalled: the hook is all the core
        # runs. No handler, worker, startup pass, guard or route.
        return
    # A live load: converging is allowed (again).
    server.end_uninstall()

    # ── Voice plane. ────────────────────────────────────────────────────
    ctx.add_handler(JellyfinHandler(sdk))

    # ── Background convergence. ─────────────────────────────────────────
    ctx.add_worker(JellyfinWatchdog(sdk))

    async def _provision() -> None:
        """First convergence pass. Under stubs (test cores) only the row
        is ensured — no docker, no network."""
        await server.ensure_row(sdk)
        if sdk.core_config.use_stubs:
            return
        await server.refresh(sdk)

    ctx.add_startup_hook(
        _provision, name="jellyfin_provision", after="core.db_ready",
    )

    # ── The core's container guard (SDK 1.5): what the Jellyfin container
    # should look like right now (guard.py). An older core has no
    # add_container, ignores the manifest's [[containers]], and doesn't
    # watch it — the plugin works the same.
    if hasattr(ctx, "add_container"):
        from domovoi_plugin_jellyfin import guard

        ctx.add_container(guard.CONTAINER_ID, lambda: guard.expectation(sdk))

    # ── HTTP (core-side endpoints). ─────────────────────────────────────
    ctx.add_router(_build_core_router(sdk))

    log.info("jellyfin plugin registered (band 285, watchdog + provision hook)")


# ─── The plugin's core router (/v1/plugins/jellyfin/...) ─────────────────
#
# Mutations are admin-gated BY DEFAULT; only /probe opts out — it's a
# status refresh, not a state change. NOTE: named /state, not /status —
# core already serves GET /v1/plugins/{slug}/status and would shadow it.


class SetupAccount(BaseModel):
    """The admin account to create on the managed Jellyfin. No length rules
    here: FastAPI's 422 would echo the rejected value, the password
    included; server.create_admin_account answers 400 with a fixed
    sentence instead."""

    username: str
    password: str


def _build_core_router(sdk: PluginSDK) -> APIRouter:
    router = APIRouter()
    # One probe at a time (R7-JELLYFIN-8): a burst waits for the one under
    # way and answers what it saw, instead of starting a docker process each.
    probe_lock = asyncio.Lock()

    @router.get("/state")
    async def jellyfin_state():
        """Last-observed server row + docker availability — the live
        read the dashboard's overview builds on. This read is open, so
        it carries the named columns only: no mount signature, no host
        paths, and the last error already redacted by the writer."""
        row = await server.read_row(sdk)
        return {
            "server": _row_payload(row),
            "docker_available": provision.docker_available(),
            "managed": bool(sdk.config.manage_server),
            "warnings": _config_warnings(sdk),
        }

    @router.post("/probe")
    @device_endpoint        # status refresh: the household token
    async def probe_now():
        """Re-observe the server right now (bounded by the probe
        timeout — never triggers container work; that's the watchdog's
        job)."""
        if probe_lock.locked():
            async with probe_lock:
                pass
            return {"server": _row_payload(await server.read_row(sdk))}
        async with probe_lock:
            row = await server.probe_and_update(sdk)
        return {"server": _row_payload(row)}

    @router.post("/server/start")
    async def start_server():
        """Admin: start the server — on a fresh install this is "Set up":
        the container is created on this machine only until its admin
        account exists."""
        _require_managed(sdk)
        await server.request_setup(sdk)
        server.refresh_soon(sdk, reason="api_start")
        return {"ok": True, "desired_state": "running"}

    @router.post("/server/setup")
    async def setup_server(body: SetupAccount):
        """Admin: create the managed Jellyfin's administrator (its first-run
        wizard, over loopback). The password goes to Jellyfin only."""
        _require_managed(sdk)
        try:
            row = await server.create_admin_account(sdk, body.username, body.password)
        except server.SetupNotPossible as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from None
        return {"ok": True, "server": _row_payload(row)}

    @router.post("/server/stop")
    async def stop_server():
        _require_managed(sdk)
        await server.set_desired_state(sdk, "stopped")
        server.refresh_soon(sdk, reason="api_stop")
        return {"ok": True, "desired_state": "stopped"}

    @router.post("/server/recreate")
    async def recreate_server():
        """Force a fresh container from current settings (config/cache
        volumes survive, so Jellyfin state is kept). The pull/create
        runs in the background — poll /state for progress."""
        _require_managed(sdk)
        if not provision.docker_available():
            raise HTTPException(status_code=409, detail="docker CLI not found on PATH")
        problem = provision.container_name_problem(str(sdk.config.container_name))
        if problem:
            raise HTTPException(status_code=409, detail=problem)
        try:
            name = names.container_name(str(sdk.config.container_name))
        except names.NotSettled:
            raise HTTPException(status_code=409, detail=disclosure.NAMES_WAITING) from None
        try:
            if await provision.container_state(name) is not None and not await server.owns_container(
                name, await server.read_row(sdk)
            ):
                raise HTTPException(status_code=409, detail=disclosure.FOREIGN_CONTAINER)
            # An adopted (bare) name must be this house's in Docker too.
            await names.require_claim(name)
        except names.NotSettled:
            raise HTTPException(status_code=409, detail=disclosure.NAMES_WAITING) from None
        except names.ClaimRefused as e:
            raise HTTPException(status_code=409, detail=str(e)) from None
        await provision.remove_container(name)
        await server.request_setup(sdk)
        server.refresh_soon(sdk, reason="api_recreate")
        return {"ok": True, "recreating": True}

    return router


def _require_managed(sdk: PluginSDK) -> None:
    if not sdk.config.manage_server:
        raise HTTPException(
            status_code=409,
            detail="manage_server is off — this Jellyfin is not managed by Domovoi",
        )


# What an open read of /state may carry. Same shape the dashboard's own
# /overview selects, minus anything describing this machine's disk
# (mounts_signature) — the page needs status, identity and counts.
STATE_COLUMNS = (
    "managed", "desired_state", "status", "container_state",
    "container_name", "image_tag", "http_port", "external_url",
    "server_name", "version", "server_id", "setup_complete",
    "setup_requested",
    "movie_count", "series_count", "episode_count", "last_error",
    "last_checked_at", "last_online_at",
)

# Lives in server.py (the probe reads it to decide whether the key is sent).
external_url_warning = server.external_url_warning


def _config_warnings(sdk: PluginSDK) -> list[str]:
    return [w for w in (external_url_warning(sdk),) if w]


def _row_payload(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """JSON-safe dict of the named columns only (datetimes to ISO
    strings). Unknown columns are dropped rather than forwarded, so a
    new column is a deliberate decision to publish it."""
    if row is None:
        return None
    out: dict[str, Any] = {}
    for k in STATE_COLUMNS:
        if k not in row:
            continue
        v = row[k]
        if k == "last_error":
            # A fixed plain reason, never Docker's words (R7-JELLYFIN-4); a
            # row an older build wrote is classified here too.
            v = disclosure.public_error(v)
        elif k == "external_url":
            v = disclosure.public_url(v)
        out[k] = v.isoformat() if hasattr(v, "isoformat") else v
    return out
