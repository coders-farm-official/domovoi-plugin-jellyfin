"""Web-process entry point: ``register_web(ctx)``.

Runs in the SEPARATE web dashboard process (:6369). Hard rules, both
tripwired at install and enforced by the web process's import guard:

* imports only ``domovoi.webkit``, stdlib, and packages already present
  in the web process (FastAPI/SQLAlchemy) — never ``core.py`` or any
  ``domovoi.*`` runtime module;
* DB access goes through ``ctx.db_session_scope`` (sessions arrive with
  ``search_path = plugin_jellyfin, public`` preset);
* anything needing live core state (docker actions, an immediate
  probe) is PROXIED to the plugin's own core endpoints via ``ctx.core``,
  forwarding the incoming request's credential (the admin Bearer for
  the server actions, the household token for the probe).

Router mounts at ``/api/plugins/jellyfin``; static JSX at
``/plugins/jellyfin/static``. ``SNAPSHOTS`` feeds the manifest-declared
realtime wiring: ``snapshot_server`` is called by the web state poll
loop AND on NOTIFY and broadcast verbatim on ``jellyfin.server`` — so
it excludes every churn-shaped field (``last_checked_at`` /
``last_online_at`` move on every probe and would re-render the page
once a minute forever).
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from domovoi.webkit import device_endpoint

from domovoi_plugin_jellyfin import disclosure

log = logging.getLogger(__name__)

# The snapshot / overview column list — one place so the realtime payload
# and the fetch payload can't drift.
_SNAPSHOT_COLUMNS = """
    managed, desired_state, status, container_state,
    container_name, image_tag, http_port, external_url,
    server_name, version, server_id, setup_complete, setup_requested,
    movie_count, series_count, episode_count, last_error
"""


class SetupAccount(BaseModel):
    """The admin account to create on the managed Jellyfin (proxied). No
    length rules: a 422 would echo the password; the core checks it and
    answers with a fixed sentence."""

    username: str
    password: str


def register_web(ctx: Any) -> None:
    ctx.add_router(build_router(ctx))


def build_router(ctx: Any) -> APIRouter:
    """Split from ``register_web`` so tests can mount the router against
    a fake context object (``db_session_scope`` + ``core``)."""
    router = APIRouter()
    session_scope = ctx.db_session_scope

    # ── Overview (the Jellyfin page's one fetch) ────────────────────────
    @router.get("/overview")
    async def overview() -> dict[str, Any]:
        """Last-observed server row plus core-side liveness. The row
        alone renders the page; the core call only enriches it with
        docker availability (and proves the core is up) — its failure
        degrades to core_online=false, never a 5xx."""
        async with session_scope() as s:
            server = await _read_server(s)

        core_online, docker_available, warnings = True, None, []
        try:
            state = await ctx.core.get("/v1/plugins/jellyfin/state")
            docker_available = bool(state.get("docker_available"))
            # The plain-http warning about an external server (R7-JELLYFIN-6).
            warnings = [w for w in (state.get("warnings") or []) if isinstance(w, str)]
        except Exception as e:  # noqa: BLE001 — core down is a rendered state
            log.debug("jellyfin overview: core state fetch failed: %s", e)
            core_online = False

        return {
            "server": server,
            "core_online": core_online,
            "docker_available": docker_available,
            "warnings": warnings,
        }

    # ── Actions (proxied to the plugin's CORE endpoints) ──────────────
    #
    # start/stop/recreate are admin-gated on the core side; forward the
    # incoming request's credential. /probe is a household action on
    # BOTH hops (device tier: the household token or an admin Bearer),
    # so a paired browser can refresh the status without the admin
    # password; the credential is forwarded the same way and the core
    # checks it again.

    @router.post("/server/start")
    async def start_server(request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin("server/start", request=request)

    @router.post("/server/stop")
    async def stop_server(request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin("server/stop", request=request)

    @router.post("/server/recreate")
    async def recreate_server(request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin("server/recreate", request=request)

    @router.post("/server/setup")
    async def setup_server(body: SetupAccount, request: Request) -> dict[str, Any]:
        """Create the managed Jellyfin's admin account (admin on both hops;
        the core does it over loopback, R7-JELLYFIN-1)."""
        return await ctx.core.post_admin(
            "server/setup", json=body.model_dump(), request=request,
        )

    @router.post("/probe")
    @device_endpoint
    async def probe_now(request: Request) -> dict[str, Any]:
        """Ask the core to re-observe the server right now (a bounded
        status refresh; device tier on the core side too)."""
        return await ctx.core.post_admin("probe", request=request)

    return router


# ─── Row → payload ────────────────────────────────────────────────────────

async def _read_server(session: AsyncSession) -> dict[str, Any] | None:
    row = (
        await session.execute(
            text(
                f"SELECT {_SNAPSHOT_COLUMNS} FROM jellyfin_server WHERE id = 1"
            )
        )
    ).mappings().first()
    if not row:
        return None
    out = dict(row)
    # An open read: a fixed reason, never Docker's words, and no
    # user:password in an address (R7-JELLYFIN-4).
    out["last_error"] = disclosure.public_error(out.get("last_error"))
    out["external_url"] = disclosure.public_url(out.get("external_url"))
    return out


# ─── Realtime snapshot (manifest [[realtime]] wiring) ────────────────────
#
# Called with a plugin-schema-scoped session; broadcast VERBATIM on
# ``jellyfin.server``. Cheap, idempotent, and free of churn-shaped
# fields — see the module docstring.


async def snapshot_server(session: AsyncSession) -> dict[str, Any]:
    return {"server": await _read_server(session)}


SNAPSHOTS = {
    "snapshot_server": snapshot_server,
}
