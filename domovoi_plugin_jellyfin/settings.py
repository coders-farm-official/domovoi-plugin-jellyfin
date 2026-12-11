"""Jellyfin plugin settings — env prefix ``JELLYFIN_``.

Values persist to ``~/.domovoi/plugins/jellyfin.env`` via the core config
bridge; OS env vars shadow the file (documented core-wide caveat).

Container-shape fields (port, image, folders) are deliberately ``hot``:
the watchdog re-reads config every tick and reconciles drift by
recreating the container, so edits apply within one tick with no core
restart. Jellyfin's own state lives in a named Docker volume, so a
recreate loses nothing.
"""

from __future__ import annotations

import dataclasses

from pydantic_settings import BaseSettings, SettingsConfigDict

from domovoi.sdk import FieldSpec


def _range(lo: float | None = None, hi: float | None = None) -> dict:
    """``min=`` / ``max=`` for a number setting, on a core whose FieldSpec
    takes them (SDK 1.24: the core refuses a save outside the range). An
    older core's FieldSpec has neither, and gets nothing."""
    names = {f.name for f in dataclasses.fields(FieldSpec)}
    return {k: v for k, v in (("min", lo), ("max", hi)) if v is not None and k in names}


class JellyfinSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="JELLYFIN_", env_file_encoding="utf-8", extra="ignore"
    )

    # ── Server ──────────────────────────────────────────────────────────
    # Provision + supervise a container on this machine. Off = the plugin
    # only points the Jellyfin tab (and voice status) at external_url.
    manage_server: bool = True
    http_port: int = 8096
    # Used only when manage_server is off — a Jellyfin you already run.
    external_url: str = ""
    # The API key is an administrator's key on that server: by default it
    # is not sent to an external server over plain http on another machine
    # (R7-JELLYFIN-6).
    send_key_over_http: bool = False

    # ── Media folders ───────────────────────────────────────────────────
    # Semicolon-separated host folders mounted read-only into the
    # container (semicolons because Windows paths contain colons).
    media_dirs: str = ""
    # Also mount the Domovoi music library read-only at /media/music.
    mount_music: bool = True

    # ── Dashboard & API ─────────────────────────────────────────────────
    # Optional Jellyfin API key (Dashboard -> API Keys) — unlocks library
    # counts on the Jellyfin tab. Never required for provisioning.
    api_key: str = ""

    # ── Advanced ────────────────────────────────────────────────────────
    # Empty = the image this plugin version pins (provision.PINNED_IMAGE),
    # or, for an install that already created its container, the image it
    # was created with (server.effective_image).
    image_tag: str = ""
    container_name: str = "domovoi-jellyfin"
    # Docker --memory for the container ("4g", "3072m").
    container_memory: str = "4g"
    watchdog_enabled: bool = True
    watchdog_interval_sec: float = 60.0
    probe_timeout_sec: float = 5.0
    # Grace window after a container (re)start during which a failed HTTP
    # probe reads as "starting", not "offline".
    start_wait_sec: float = 90.0


JELLYFIN_FIELDSPECS: list[FieldSpec] = [
    FieldSpec(
        name="manage_server", label="Manage the server",
        help="Provision and supervise a Jellyfin container on this machine. "
             "Turn off to point the Jellyfin tab at a server you already run.",
        group="Server", kind="bool",
    ),
    FieldSpec(
        name="http_port", label="HTTP port",
        help="LAN port the Jellyfin UI is served on. Applies within one "
             "watchdog tick (the container is recreated; server data is kept).",
        group="Server", kind="int",
    ),
    FieldSpec(
        name="external_url", label="External server URL",
        help="Only used when 'Manage the server' is off — the base URL of "
             "your existing Jellyfin, e.g. http://192.168.1.20:8096.",
        group="Server", kind="text",
    ),
    FieldSpec(
        name="send_key_over_http", label="Send the API key over plain http",
        help="Only for an external server at an http:// address on another "
             "machine. Off: the key stays here (library counts are not shown), "
             "since plain http carries it readable across your network.",
        group="Server", kind="bool",
    ),
    FieldSpec(
        name="media_dirs", label="Media folders",
        help="Semicolon-separated host folders to serve (movies, shows, home "
             "video). Mounted read-only once the server's admin account exists; "
             "add each as a library in Jellyfin.",
        group="Media folders", kind="text",
    ),
    FieldSpec(
        name="mount_music", label="Mount the music library",
        help="Expose the Domovoi music folder to Jellyfin (read-only, at "
             "/media/music) so it can serve your music too.",
        group="Media folders", kind="bool",
    ),
    FieldSpec(
        name="api_key", label="Jellyfin API key",
        help="Optional. Create one in Jellyfin (Dashboard -> API Keys) to "
             "show movie/show counts on the Jellyfin tab.",
        group="Dashboard & API", kind="secret",
    ),
    FieldSpec(
        name="image_tag", label="Docker image",
        help="Image the container runs. Leave empty for the version this "
             "plugin was tested with. Changing it recreates the container on "
             "the next watchdog tick (server data is kept).",
        group="Advanced", kind="text",
    ),
    FieldSpec(
        name="container_name", label="Container name",
        help="Name of the managed Docker container.",
        group="Advanced", kind="text",
    ),
    FieldSpec(
        name="container_memory", label="Memory limit",
        help="Most memory the container may use, like 4g or 3072m. Changing "
             "it recreates the container (server data is kept).",
        group="Advanced", kind="text",
    ),
    FieldSpec(
        name="watchdog_enabled", label="Watchdog worker",
        help="Keep the server converged with settings and refresh its status "
             "every tick.",
        group="Advanced", kind="bool", tier="restart",
    ),
    FieldSpec(
        name="watchdog_interval_sec", **_range(5, 3600), label="Watchdog interval",
        help="Seconds between watchdog ticks.",
        group="Advanced", kind="float",
    ),
    FieldSpec(
        name="probe_timeout_sec", **_range(0.5, 60), label="Probe timeout",
        help="Seconds to wait for the server's status endpoint.",
        group="Advanced", kind="float",
    ),
    FieldSpec(
        name="start_wait_sec", **_range(5, 1800), label="Startup grace window",
        help="Seconds after a container start during which an unanswered "
             "probe reads as 'starting' instead of 'offline'.",
        group="Advanced", kind="float",
    ),
]
