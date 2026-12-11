"""JellyfinHandler — the plugin's voice surface.

Small on purpose: the plugin's real UI is the dashboard's Jellyfin tab
and Jellyfin's own web app (video is a screen medium — satellites are
speakers). Voice answers one thing:

  * "is the video server running" — read the last-observed row

Starting and stopping the managed server is ADMIN ONLY (owner decision,
R7-JELLYFIN-2): the Jellyfin tab's start/stop buttons go through
admin-gated routes, and voice and typed chat never start or stop it. A
handler cannot tell an admin from anyone else: the turn's ``Context``
carries no admin credential on a voice turn (``person_id`` is voice ID, a
guess, not a sign-in), and ``Context.proven_admin`` — set only by the
dashboard's play box — is documented in the core as WORDS ONLY ("picks the
admin wording of an answer ... never whether anything may be done"). So
"start / stop the video server" are still recognised, only to answer
plainly where it can be done: "An admin can start that from the Jellyfin
tab." No yes/no question is asked for something that won't be done.

Every pattern is anchored and leads with a distinctive verb + the
"video/movie/media server" (or "jellyfin") noun, so nothing here can
poach device-control ("turn on ...") or music ("play/stop ...")
phrasings.

# band rationale: 285 — the anchored-media range (270-349), between
# radio (280) and playlist (290). It must sit BEFORE library (310),
# whose ``^is (.+?)$`` have-I-got pattern would otherwise swallow
# "is the video server running" (the corpus collision check catches
# exactly this at band 400 — that's why the band moved).

``requires_network = "no"``: the row read is local, so every path works
offline.

DB access: the router hands handlers a session with the CORE default
search_path, so nothing here uses it for plugin tables — row access
goes through server.py, which opens its own plugin-scoped sessions.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from domovoi.sdk import (
    Context,
    FastPath,
    Handler,
    HandlerDisplay,
    Intent,
    PluginSDK,
    Response,
)

from domovoi_plugin_jellyfin import server

log = logging.getLogger(__name__)

# "the video server" / "the movie server" / "the media server" / "jellyfin"
_TARGET = r"(?:(?:video|movie|media) server|jellyfin)"

_START_RE = re.compile(rf"^(?:start|launch|fire up|spin up) (?:the )?{_TARGET}$")
_STOP_RE = re.compile(rf"^(?:stop|shut down|shutdown) (?:the )?{_TARGET}$")
_STATUS_RE = re.compile(
    rf"^(?:is (?:the )?{_TARGET} (?:running|up|on|online)|"
    rf"(?:the )?{_TARGET} status)$"
)

# The dashboard page's name, as its nav label shows it (manifest
# [[web.pages]] nav_label).
TAB = "the Jellyfin tab"


def admin_only_reply(verb: str, ctx: Any) -> str:
    """What a start/stop request by voice or chat is answered with. Nothing
    is done either way; ``proven_admin`` only picks the wording, as the core
    intends it."""
    if getattr(ctx, "proven_admin", False):
        return f"You can {verb} the video server from {TAB} on the dashboard."
    return f"An admin can {verb} that from {TAB}."


class JellyfinHandler(Handler):
    name = "jellyfin"
    priority_band = 285
    requires_network = "no"
    display = HandlerDisplay(
        label="Jellyfin", tone="media", icon="web/static/icon.svg"
    )

    tool_schema = {
        "name": "jellyfin",
        "description": (
            "Check whether the household video server (Jellyfin) is running. "
            "Starting or stopping it is done by an admin on the dashboard's "
            "Jellyfin tab, not here. Videos are watched on a screen via the "
            "Jellyfin app or that tab. Example: 'is the video server running'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status"],
                },
            },
            "required": ["action"],
        },
    }

    def __init__(self, sdk: PluginSDK) -> None:
        self.sdk = sdk
        self.fast_paths = [
            FastPath(_START_RE, JellyfinHandler._start_from_match),
            FastPath(_STOP_RE, JellyfinHandler._stop_from_match),
            FastPath(_STATUS_RE, JellyfinHandler._status_from_match),
        ]

    # ─── Fast-path adapters ─────────────────────────────────────────────

    async def _start_from_match(self, m, ctx, session):
        return await self._start(ctx)

    async def _stop_from_match(self, m, ctx, session):
        return await self._stop(ctx)

    async def _status_from_match(self, m, ctx, session):
        return await self._status(ctx)

    # ─── Entry points ───────────────────────────────────────────────────

    async def execute(
        self, intent: Intent, ctx: Context, session: AsyncSession
    ) -> Response:
        # Routed here without a fast-path match — status is the only
        # answer (never start/stop on a fuzzy match).
        return await self._status(ctx)

    async def execute_from_tool(
        self, args: dict[str, Any], ctx: Context, session: AsyncSession
    ) -> Response:
        # The schema offers only "status"; a model that asks for start or
        # stop anyway gets the same plain answer as the fast paths.
        action = args.get("action")
        if action == "start":
            return await self._start(ctx)
        if action == "stop":
            return await self._stop(ctx)
        return await self._status(ctx)

    # ─── start / stop: admin only, never from a turn ────────────────────

    async def _start(self, ctx: Context) -> Response:
        if not self.sdk.config.manage_server:
            return self._reply(
                ctx,
                "The video server is managed outside Domovoi, so I can't "
                "start it from here. The Jellyfin tab has its address.",
            )
        return self._reply(ctx, admin_only_reply("start", ctx))

    async def _stop(self, ctx: Context) -> Response:
        if not self.sdk.config.manage_server:
            return self._reply(
                ctx,
                "The video server is managed outside Domovoi, so I can't "
                "stop it from here.",
            )
        return self._reply(ctx, admin_only_reply("stop", ctx))

    async def _status(self, ctx: Context) -> Response:
        row = await server.read_row(self.sdk)
        if row is None:
            return self._reply(
                ctx, "I haven't set the video server up yet — check back shortly."
            )
        return self._reply(ctx, _status_sentence(row))

    def _reply(self, ctx: Context, text_: str) -> Response:
        return Response(
            text=text_,
            session_id=ctx.session_id,
            matched_handler=self.name,
        )


def _status_sentence(row: dict[str, Any]) -> str:
    """One spoken sentence for the last-observed server state."""
    status = row["status"]
    if status == "online":
        version = f" It's running Jellyfin {row['version']}." if row["version"] else ""
        movies, series = row["movie_count"], row["series_count"]
        counts = ""
        if movies is not None and series is not None:
            counts = f" The library has {movies} movies and {series} shows."
        return f"Yes — the video server is up.{version}{counts}"
    if status == "starting":
        return "It's starting up right now — give it a few more seconds."
    if status == "stopped":
        return (
            "No — the video server is stopped. An admin can start it from "
            "the Jellyfin tab."
        )
    if status == "missing":
        return (
            "Not yet — the video server hasn't been set up on this "
            "machine. Check the Jellyfin tab on the dashboard."
        )
    if status == "error":
        return (
            "The video server hit a problem — the Jellyfin tab on the "
            "dashboard has the details."
        )
    if status == "offline":
        return (
            "It should be running, but it isn't answering. The Jellyfin "
            "tab on the dashboard has the details."
        )
    return (
        "I haven't seen the video server yet — open the Jellyfin tab on "
        "the dashboard to set it up."
    )
