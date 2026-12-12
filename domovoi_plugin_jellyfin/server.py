"""Server-state orchestration — the one place that writes ``jellyfin_server``.

The single-row table is the meeting point of three actors:

* **settings** (what the user wants the container to look like),
* **docker** (what actually exists on the machine),
* **the live server** (what the HTTP probe observed).

``reconcile`` converges docker toward settings + ``desired_state``;
``probe_and_update`` refreshes the observed half and fires the
commit-coupled NOTIFY only when dashboard-visible fields changed. The
startup hook, the watchdog tick, and the core router all funnel through
here, so behavior can't drift between entry points.

``desired_state`` exists so a deliberate stop (the Jellyfin tab's admin
button) sticks — without it the watchdog would help(fully) restart
the container one tick later.

First-run setup (R7-JELLYFIN-1). A new Jellyfin has no account: the first
visitor to its setup wizard becomes its administrator. So:

* a fresh install creates no container until an admin asks for one (the
  Jellyfin tab's Set up / start, which set ``setup_requested``);
* until the server says its wizard is finished (``setup_complete`` true,
  read from its public info over loopback) the container is published on
  127.0.0.1 only and has no media mounted;
* the flag is only ever a fact about the plugin's OWN running container
  (delta item 1): it is stored only when the managed, labelled container
  is running, cleared whenever no container exists (a reset, a reinstall
  after a wipe, a new name) and in external mode, so a new container is
  always created on loopback and opens up only after its own server says
  it is set up;
* the admin creates Jellyfin's administrator from the Jellyfin tab
  (:func:`create_admin_account`, over loopback); the next reconcile then
  recreates the container on the LAN port with the media folders.

An install that already had a container keeps working: the V002 migration
marks it as requested, and one whose server was set up stays on the LAN.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import text

from domovoi.sdk import PluginSDK

from domovoi_plugin_jellyfin import SCHEMA
from domovoi_plugin_jellyfin import disclosure, names, provision
from domovoi_plugin_jellyfin.client import USERNAME_RE, JellyfinProbe, SetupRefused

log = logging.getLogger(__name__)

# Observed-status vocabulary (app-validated open set, no DB CHECK):
#   online   — HTTP probe answered
#   starting — container up but not answering, within the grace window
#   offline  — should be reachable but isn't
#   stopped  — container exists and is not running (or desired stopped)
#   missing  — managed, desired running, but no container yet (also: a
#              fresh install waiting for an admin to set the server up)
#   error    — last reconcile attempt failed (see last_error)
#   unknown  — nothing observed yet (fresh install / no external URL)

# Fields whose change should wake the dashboard (mirrors the snapshot
# payload in web.py). Churn-only fields are deliberately absent:
# last_checked_at moves every tick and last_online_at moves every
# SUCCESSFUL probe — either one here would NOTIFY once a minute forever.
_VISIBLE_FIELDS = (
    "managed", "desired_state", "status", "container_state",
    "container_name", "image_tag", "http_port", "external_url",
    "server_name", "version", "server_id", "setup_complete",
    "setup_requested",
    "movie_count", "series_count", "episode_count",
    "last_error",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def probe_base_url(sdk: PluginSDK) -> str | None:
    """The URL the CORE process probes. Managed containers publish on
    localhost; external servers are wherever the user says. (The Jellyfin
    tab builds its own browser-side URL from the page's hostname — a
    dashboard reached over the LAN must not link to 127.0.0.1.)"""
    cfg = sdk.config
    if cfg.manage_server:
        return f"http://127.0.0.1:{int(cfg.http_port)}"
    url = (cfg.external_url or "").strip().rstrip("/")
    if not url:
        return None
    try:
        scheme = urlparse(url).scheme.lower()
    except ValueError:
        return None
    # Only a web address is probed (R7-JELLYFIN-8).
    return url if scheme in ("http", "https") else None


def external_url_warning(sdk: PluginSDK) -> str | None:
    """A word of warning when the configured external Jellyfin is
    reached over plain http on another host: the API key would cross the
    network readable, so it is not sent unless "Send the API key over
    plain http" is on (R7-JELLYFIN-6). Loopback (a server on this machine)
    is fine."""
    cfg = sdk.config
    if cfg.manage_server:
        return None
    url = (cfg.external_url or "").strip()
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.scheme != "http":
        return None
    host = (parsed.hostname or "").lower()
    if host in ("localhost", "localhost.localdomain"):
        return None
    try:
        if ipaddress.ip_address(host).is_loopback:
            return None
    except ValueError:
        pass
    shown = host or disclosure.public_url(url)
    if getattr(cfg, "send_key_over_http", False):
        return (
            f"External server URL uses plain http to {shown} — the "
            f"Jellyfin API key is sent with every request, readable on your "
            f"network. Use https, or a server on this machine."
        )
    return (
        f"External server URL uses plain http to {shown}, so the Jellyfin "
        f"API key is not sent and library counts are not shown. Use https, "
        f"or a server on this machine."
    )


def key_may_be_sent(sdk: PluginSDK) -> bool:
    """Whether the probe may send the API key to the configured server."""
    if external_url_warning(sdk) is None:
        return True
    return bool(getattr(sdk.config, "send_key_over_http", False))


def effective_image(cfg: Any, row: dict[str, Any] | None) -> str:
    """The image the managed container should run: the setting when set;
    else the image an earlier version created the container with (so an
    upgrade never swaps a running install's Jellyfin version); else the
    image this version pins."""
    configured = str(getattr(cfg, "image_tag", "") or "").strip()
    if configured:
        return configured
    if row and row.get("mounts_signature") and row.get("image_tag"):
        return str(row["image_tag"])
    return provision.PINNED_IMAGE


def is_set_up(row: dict[str, Any] | None) -> bool:
    """The server has its administrator: its own public info said the
    first-run wizard is finished."""
    return bool(row) and row.get("setup_complete") is True


def may_create(row: dict[str, Any] | None) -> bool:
    """A container may be created: the server was set up, or an admin
    asked for it (a fresh install waits for that)."""
    return is_set_up(row) or bool(row and row.get("setup_requested"))


# ─── row access ───────────────────────────────────────────────────────────

async def ensure_row(sdk: PluginSDK) -> None:
    """Create the singleton row on first run (all observed fields start
    unknown; reconcile/probe fill them in)."""
    async with sdk.db.session_scope() as s:
        await s.execute(
            text(
                f"INSERT INTO {SCHEMA}.jellyfin_server (id) "
                "VALUES (1) ON CONFLICT (id) DO NOTHING"
            )
        )


async def read_row(sdk: PluginSDK) -> dict[str, Any] | None:
    async with sdk.db.session_scope() as s:
        row = (
            await s.execute(
                text(f"SELECT * FROM {SCHEMA}.jellyfin_server WHERE id = 1")
            )
        ).mappings().first()
        return dict(row) if row else None


async def request_setup(sdk: PluginSDK) -> None:
    """An admin asked for the server (Set up / start / recreate on the
    Jellyfin tab): from now on a container may be created, and should run."""
    async with sdk.db.session_scope() as s:
        await s.execute(
            text(
                f"UPDATE {SCHEMA}.jellyfin_server "
                "SET setup_requested = TRUE, desired_state = 'running', "
                "updated_at = NOW() WHERE id = 1"
            )
        )
        await sdk.realtime.notify(s, "server_changed", "setup_requested")


async def set_desired_state(sdk: PluginSDK, state: str) -> None:
    assert state in ("running", "stopped")
    async with sdk.db.session_scope() as s:
        await s.execute(
            text(
                f"UPDATE {SCHEMA}.jellyfin_server "
                "SET desired_state = :st, updated_at = NOW() WHERE id = 1"
            ),
            {"st": state},
        )
        await sdk.realtime.notify(s, "server_changed", f"desired_{state}")


async def _update_row(
    sdk: PluginSDK, fields: dict[str, Any], *, notify_reason: str | None
) -> None:
    if not fields:
        return
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    async with sdk.db.session_scope() as s:
        await s.execute(
            text(
                f"UPDATE {SCHEMA}.jellyfin_server "
                f"SET {sets}, updated_at = NOW() WHERE id = 1"
            ),
            fields,
        )
        if notify_reason:
            await sdk.realtime.notify(s, "server_changed", notify_reason)


# ─── converge docker toward settings ─────────────────────────────────────

def _settled_name(cfg: Any) -> str | None:
    """This house's name for the container the setting names (names.py),
    or None when the setting isn't a usable name or the name isn't
    settled yet (then nothing of this house's runs under it)."""
    setting = str(cfg.container_name)
    if provision.container_name_problem(setting) is not None:
        return None
    try:
        return names.container_name(setting)
    except names.NotSettled:
        return None


async def owns_container(name: str, row: dict[str, Any] | None) -> bool:
    """The container under ``name`` is this plugin's: it carries the
    plugin's label, or (made by 1.1.0, before labels) the row recorded
    creating it under this name. Adopting a 1.1.0 container by the row's
    record is what lets an upgrade keep it: the signature changed, so the
    next reconcile recreates it once, labelled, with its volumes."""
    labelled = await provision.container_owned_label(name)
    if labelled:
        return True
    signature = (row or {}).get("mounts_signature") or ""
    # Only a signature from before labels (1.1.0): every signature 1.1.1
    # writes names the label, so an unlabelled container under the name
    # after that is somebody else's (recheck item 2).
    return bool(
        labelled is False and signature and "label=" not in signature
        and row.get("container_name") == name
    )


def port_matches(cfg: Any, row: dict[str, Any] | None) -> bool:
    """The port the probe reads is the one our container was created with
    (reconcile records it only after a successful create). After a port
    change and before the recreate, whatever answers on the new port is not
    ours (recheck item 1)."""
    try:
        return bool(row) and int(row.get("http_port")) == int(cfg.http_port)
    except (TypeError, ValueError):
        return False


# ─── what the core's container guard is told (SDK 1.5, guard.py) ──────────
#
# The guard must not read a recreate (rm + run, minutes on a cold pull) as
# the container going missing, so reconcile says when it is working, and
# whether it has converged once since this process started.
_RECONCILING = 0
_CONVERGED_ONCE = False


def reconciling() -> bool:
    """A reconcile is running right now."""
    return _RECONCILING > 0


def converged_once() -> bool:
    """A reconcile has finished since this process started."""
    return _CONVERGED_ONCE


# ─── uninstall (SDK 1.22, uninstall.py) ──────────────────────────────────
#
# Once the uninstall hook starts, nothing here may bring the container
# back: a reconcile is a no-op, a background refresh is not started, and
# the ones already running are cancelled (uninstall.py waits for them
# first, then removes the container). The flag lives for the process: a
# reinstall of the same plugin loads at the next restart, and a live
# register() clears it.
_UNINSTALLING = False
# Background refreshes (refresh_soon) still running, and the tasks inside
# a reconcile right now: what the uninstall hook waits for or cancels.
_BACKGROUND: set[asyncio.Task] = set()
_IN_RECONCILE: set[asyncio.Task] = set()


def begin_uninstall() -> None:
    """The plugin is being uninstalled: stop converging for good."""
    global _UNINSTALLING
    _UNINSTALLING = True


def end_uninstall() -> None:
    """A live register(): the plugin runs again (core.register)."""
    global _UNINSTALLING
    _UNINSTALLING = False


def uninstalling() -> bool:
    return _UNINSTALLING


async def settle(timeout: float) -> None:
    """Make sure no reconcile is running or can start (uninstall.py).

    Background refreshes are cancelled at once (each docker call they make
    is killed with them, provision._run_docker). A reconcile from anywhere
    else (a startup pass, a status request already in) gets ``timeout``
    seconds to finish, since it sees the flag before its next docker step
    that creates or starts anything; one still running then is cancelled."""
    begin_uninstall()
    me = asyncio.current_task()
    pending = {t for t in _BACKGROUND if t is not me and not t.done()}
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.wait(pending, timeout=5.0)
    running = {t for t in _IN_RECONCILE if t is not me and not t.done()}
    if running:
        _done, still = await asyncio.wait(running, timeout=timeout)
        for t in still:
            t.cancel()
        if still:
            await asyncio.wait(still, timeout=5.0)
            log.warning("jellyfin: a reconcile was still running at uninstall; cancelled it")


async def reconcile(sdk: PluginSDK) -> str:
    """Make docker match settings + desired_state. Returns the action
    taken (``created`` | ``started`` | ``recreated`` | ``stopped`` |
    ``ok`` | ``unmanaged`` | ``no-docker`` | ``error`` |
    ``uninstalling``). Never raises —
    failures land on the row as status='error' + last_error."""
    global _RECONCILING, _CONVERGED_ONCE
    if _UNINSTALLING:
        return "uninstalling"
    me = asyncio.current_task()
    if me is not None:
        _IN_RECONCILE.add(me)
    _RECONCILING += 1
    try:
        return await _reconcile(sdk)
    finally:
        _RECONCILING -= 1
        _CONVERGED_ONCE = True
        if me is not None:
            _IN_RECONCILE.discard(me)


async def _reconcile(sdk: PluginSDK) -> str:
    cfg = sdk.config
    row = await read_row(sdk)
    if row is None:
        await ensure_row(sdk)
        row = await read_row(sdk)
        if row is None:  # pragma: no cover — schema missing entirely
            return "error"

    if not cfg.manage_server:
        changed = row["managed"] or row["external_url"] != probe_base_url(sdk)
        await _update_row(
            sdk,
            {
                "managed": False,
                "external_url": probe_base_url(sdk),
                "last_error": None,
                # An external server's answer is no permission for a
                # container this plugin may create later (delta item 1).
                "setup_complete": None,
            },
            notify_reason="unmanaged" if changed else None,
        )
        return "unmanaged"

    if not provision.docker_available():
        msg = disclosure.NO_DOCKER
        if row["last_error"] != msg:
            log.warning("jellyfin: %s", msg)
        await _update_row(
            sdk,
            {"managed": True, "status": "error", "last_error": msg},
            notify_reason="no-docker" if row["last_error"] != msg else None,
        )
        return "no-docker"

    setting = str(cfg.container_name)
    image = effective_image(cfg, row)
    # Settings reach docker as arguments: a name that isn't a container
    # name (or is one of the core's), or an image that isn't an image
    # reference, never gets there (R7-JELLYFIN-8).
    problem = provision.container_name_problem(setting) or provision.image_problem(image)
    if problem:
        await _update_row(
            sdk,
            {"managed": True, "status": "error", "last_error": problem},
            notify_reason="bad_setting" if row["last_error"] != problem else None,
        )
        return "error"
    # This house's name for the container (SDK 1.27, names.py): decided
    # once, before anything is created, stopped or reconciled. Not settled
    # yet (the house's identity unknown at boot, Docker not answering):
    # nothing is touched, and the next pass tries again.
    try:
        name = await names.ensure(sdk, row)
        # An adopted (bare) name must also be this house's in Docker before
        # anything below stops, removes, replaces or recreates it.
        await names.require_claim(name)
    except names.NotSettled:
        return await _waiting(sdk, row)
    except names.ClaimRefused as e:
        msg = str(e)
        await _update_row(
            sdk, {"managed": True, "status": "error", "last_error": msg},
            notify_reason="claimed_elsewhere" if row["last_error"] != msg else None,
        )
        return "foreign"
    try:
        state = await provision.container_state(name)
        if state is not None and not await owns_container(name, row):
            # Never stop, remove or recreate a container that isn't ours
            # (delta item 2): leave it alone and say so.
            msg = disclosure.FOREIGN_CONTAINER
            await _update_row(
                sdk,
                {"managed": True, "status": "error", "last_error": msg},
                notify_reason="foreign" if row["last_error"] != msg else None,
            )
            return "foreign"
        if state is None and row.get("setup_complete") is not None:
            # No container: whatever an earlier one said is no longer true
            # of the next one (delta item 1). It starts on loopback.
            await _update_row(sdk, {"setup_complete": None}, notify_reason=None)
            row = {**row, "setup_complete": None}

        if row["desired_state"] == "stopped":
            action = "ok"
            if state is not None and state[0] == "running":
                await provision.stop_container(name)
                action = "stopped"
                log.info("jellyfin: stopped container %s (desired_state)", name)
            await _update_row(
                sdk, {"managed": True, "last_error": None}, notify_reason=None,
            )
            return action

        if not may_create(row):
            # A fresh install: no container until an admin sets the server
            # up from the Jellyfin tab (R7-JELLYFIN-1). A leftover one is
            # left as it is until then (delta item 2).
            await _update_row(
                sdk, {"managed": True, "last_error": None}, notify_reason=None,
            )
            return "awaiting-setup"

        set_up = is_set_up(row)
        engine_problem = (
            None if set_up else provision.engine_problem(await provision.engine_info())
        )
        if engine_problem:
            # On a Linux Docker Engine before 28 a loopback publish may be
            # reachable from the LAN (delta item 3), and an engine whose
            # version can't be read is treated the same (recheck item 4):
            # don't run a server with an open wizard at all.
            if state is not None and state[0] == "running":
                await provision.stop_container(name)
            msg = engine_problem
            await _update_row(
                sdk,
                {"managed": True, "status": "error", "last_error": msg},
                notify_reason="old_engine" if row["last_error"] != msg else None,
            )
            return "error"
        # Until the server has its administrator: loopback only, no media.
        mounts = provision.plan_mounts(
            media_dirs=provision.parse_media_dirs(cfg.media_dirs),
            music_dir=sdk.core_config.music_dir if cfg.mount_music else None,
        ) if set_up else []
        if _UNINSTALLING:
            # Seen before the step that creates or starts the container.
            return "uninstalling"
        action, sig = await provision.ensure_container(
            name=name,
            image=image,
            http_port=int(cfg.http_port),
            mounts=mounts,
            applied_signature=row["mounts_signature"],
            lan=set_up,
            memory=provision.memory_limit(getattr(cfg, "container_memory", None)),
            labels=names.labels(name),
        )
        if action == "vanished":
            await _update_row(sdk, {"setup_complete": None}, notify_reason=None)
            return action
        await _update_row(
            sdk,
            {
                "managed": True,
                "container_name": name,
                "image_tag": image,
                "http_port": int(cfg.http_port),
                "external_url": None,
                "mounts_signature": sig,
                "last_error": None,
            },
            # A shape change is dashboard-visible; a quiet "ok" is not.
            notify_reason=None if action == "ok" else f"container_{action}",
        )
        if action != "ok":
            log.info("jellyfin: container %s -> %s", name, action)
        return action
    except names.NotSettled:
        # Docker didn't answer a look (or the identity turned unknown): no
        # action this pass, the next one tries again.
        return await _waiting(sdk, row)
    except Exception as e:  # noqa: BLE001 — reconcile must never kill a tick
        # The row is served by the open status reads, so it carries a fixed
        # plain reason (R7-JELLYFIN-4); Docker's words go to the log.
        raw = f"{type(e).__name__}: {e}"
        log.warning("jellyfin: reconcile failed: %s", provision.redact_paths(raw)[:500])
        msg = disclosure.classify(raw)
        if msg == disclosure.PORT_IN_USE and name != setting:
            # This house's own (suffixed) container can't take its port: say so
            # plainly when the older bare-named container is the one holding it.
            try:
                if await names.holds_port(setting, int(cfg.http_port)):
                    msg = disclosure.old_holds_port(setting, int(cfg.http_port))
            except Exception:  # noqa: BLE001 — the plain port message stands
                pass
        await _update_row(
            sdk,
            {"status": "error", "last_error": msg},
            notify_reason="reconcile_error" if row["last_error"] != msg else None,
        )
        return "error"


async def _waiting(sdk: PluginSDK, row: dict[str, Any]) -> str:
    """Nothing could be told this pass (identity unknown, Docker not
    answering): nothing is touched, and the admin reads why."""
    msg = disclosure.NAMES_WAITING
    await _update_row(
        sdk, {"managed": True, "last_error": msg},
        notify_reason="names_waiting" if row["last_error"] != msg else None,
    )
    return "waiting"


# ─── observe the live server ──────────────────────────────────────────────

def _classify_unanswered(
    *,
    managed: bool,
    has_target: bool,
    desired_state: str,
    docker_state: tuple[str, datetime | None] | None,
    grace_sec: float,
) -> str:
    """Status when the HTTP probe did NOT answer."""
    if not managed:
        return "offline" if has_target else "unknown"
    if docker_state is None:
        return "missing" if desired_state == "running" else "stopped"
    container_status, started_at = docker_state
    if container_status != "running":
        return "stopped"
    if started_at is not None and (_now() - started_at).total_seconds() < grace_sec:
        return "starting"
    return "offline"


async def probe_and_update(sdk: PluginSDK) -> dict[str, Any] | None:
    """Probe the server over HTTP, classify, persist, and NOTIFY when
    anything dashboard-visible changed. Returns the fresh row dict."""
    cfg = sdk.config
    row = await read_row(sdk)
    if row is None:
        return None

    base_url = probe_base_url(sdk)
    info = None
    counts = None
    if base_url:
        probe = JellyfinProbe(
            sdk.http.client,
            base_url,
            api_key=str(cfg.api_key or "") if key_may_be_sent(sdk) else "",
            timeout=float(cfg.probe_timeout_sec),
        )
        info = await probe.public_info()
        if info is not None:
            counts = await probe.item_counts()

    docker_state = None
    docker_unsure = False
    ours_running = False
    name = _settled_name(cfg)
    if (
        cfg.manage_server and provision.docker_available() and name is not None
    ):
        try:
            docker_state = await provision.container_state(name)
        except names.NotSettled:
            docker_unsure = True        # Docker didn't answer: not "no container"
        ours_running = (
            docker_state is not None and docker_state[0] == "running"
            and port_matches(cfg, row)
            and await owns_container(name, row)
        )

    fields: dict[str, Any] = {"last_checked_at": _now()}
    if not docker_unsure:
        fields["container_state"] = docker_state[0] if docker_state else None
    if info is not None:
        fields.update(info)  # server_name / version / server_id / setup_complete
        if info.get("setup_complete") is None or not ours_running:
            # Store the flag only from the plugin's own running container
            # (delta item 1): not from an external server, not from another
            # listener on the port. A server that doesn't say keeps what
            # was known.
            fields.pop("setup_complete", None)
        fields["status"] = "online"
        fields["last_online_at"] = _now()
        fields["last_error"] = None
    else:
        # Keep last-known identity fields; a reconcile error outranks a
        # mere unanswered probe so the dashboard shows the real cause.
        if row["status"] == "error" and row["last_error"]:
            fields["status"] = "error"
        elif docker_unsure:
            fields["status"] = "offline" if cfg.manage_server else "unknown"
        else:
            fields["status"] = _classify_unanswered(
                managed=bool(cfg.manage_server),
                has_target=base_url is not None,
                desired_state=row["desired_state"],
                docker_state=docker_state,
                grace_sec=float(cfg.start_wait_sec),
            )
    if counts is not None:
        fields.update(counts)

    changed = any(
        k in fields and fields[k] != row[k] for k in _VISIBLE_FIELDS
    )
    await _update_row(
        sdk, fields, notify_reason=f"status_{fields['status']}" if changed else None
    )
    return await read_row(sdk)


async def refresh(sdk: PluginSDK) -> dict[str, Any] | None:
    """reconcile + probe — the full convergence pass (hook, watchdog
    tick, and the /probe endpoint all run exactly this). Nothing once the
    plugin is being uninstalled."""
    if _UNINSTALLING:
        return None
    await reconcile(sdk)
    before = await read_row(sdk)
    row = await probe_and_update(sdk)
    if (
        sdk.config.manage_server and before is not None and row is not None
        and is_set_up(row) != is_set_up(before)
    ):
        # The server just said it is set up (after a recreate on loopback):
        # open it up now rather than a watchdog tick later; or it just said
        # it is NOT (a wiped config, a restored row): close it now, just as
        # fast (recheck item 3).
        await reconcile(sdk)
        row = await probe_and_update(sdk)
    return row


# ─── first-run setup: Jellyfin's administrator, created over loopback ─────

class SetupNotPossible(Exception):
    """The setup step can't run now. ``status`` is the HTTP status the
    route answers with; ``str()`` is a plain sentence."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


_SETUP_LOCK = asyncio.Lock()
# The whole setup step, however slowly the server answers (recheck item 5).
SETUP_DEADLINE_SEC = 90.0


async def create_admin_account(sdk: PluginSDK, username: str, password: str) -> dict[str, Any] | None:
    """Create the managed Jellyfin's administrator (R7-JELLYFIN-1).

    Runs only for the managed container, on its loopback address, while the
    server itself says its wizard is unfinished. The password goes to
    Jellyfin and nowhere else: not the row, not a log line, not the answer.
    Afterwards the row records the server as set up and a background pass
    recreates the container on the LAN port with the media folders.
    Returns the fresh row."""
    cfg = sdk.config
    if not cfg.manage_server:
        raise SetupNotPossible(409, "This Jellyfin is not managed by Domovoi.")
    if not USERNAME_RE.match(username or ""):
        raise SetupNotPossible(
            400,
            "Use 1 to 64 letters, digits, spaces or - ' . _ @ + for the user name.",
        )
    if not password or len(password.strip()) < 8 or len(password) > 256:
        raise SetupNotPossible(400, "Choose a password of 8 to 256 characters.")
    async with _SETUP_LOCK:
        row = await read_row(sdk)
        if is_set_up(row):
            raise SetupNotPossible(409, "The Jellyfin server already has its admin account.")
        base_url = probe_base_url(sdk)
        if not base_url or not base_url.startswith("http://127.0.0.1:"):
            raise SetupNotPossible(409, "This Jellyfin is not managed by Domovoi.")
        # The password goes only to the plugin's own running container, never
        # to whatever else answers on the port (delta item 1).
        name = _settled_name(cfg)
        try:
            state = (
                await provision.container_state(name)
                if provision.docker_available() and name is not None
                else None
            )
        except names.NotSettled:
            raise SetupNotPossible(
                409, "Docker isn't answering. Try again in a minute.") from None
        if (
            state is None or state[0] != "running" or not port_matches(cfg, row)
            or not await owns_container(name, row)
        ):
            raise SetupNotPossible(409, "The Jellyfin server isn't running yet. Try again in a minute.")
        probe = JellyfinProbe(sdk.http.client, base_url, timeout=float(cfg.probe_timeout_sec))
        info = await probe.public_info()
        if info is None:
            raise SetupNotPossible(409, "The Jellyfin server isn't answering yet. Try again in a minute.")
        if info.get("setup_complete") is not False:
            # Finished already (or the server won't say): nothing to do here,
            # and never a second account.
            await probe_and_update(sdk)
            raise SetupNotPossible(409, "The Jellyfin server already has its admin account.")
        try:
            await asyncio.wait_for(
                probe.create_first_admin(username, password), SETUP_DEADLINE_SEC,
            )
        except SetupRefused as e:
            raise SetupNotPossible(502, str(e)) from None
        except TimeoutError:
            raise SetupNotPossible(
                504, "The Jellyfin server took too long to answer the setup step."
            ) from None
        after = await probe.public_info()
        if after is None or after.get("setup_complete") is not True:
            raise SetupNotPossible(502, "Jellyfin didn't finish its setup. Try again.")
        log.info("jellyfin: first-run setup finished from the Jellyfin tab")
    fresh = await probe_and_update(sdk)
    refresh_soon(sdk, reason="setup_complete")
    return fresh


def refresh_soon(sdk: PluginSDK, *, reason: str) -> None:
    """Fire-and-forget refresh for voice/HTTP paths that must answer
    now (docker start can take seconds; a cold image pull, minutes)."""

    if _UNINSTALLING:
        return

    async def _run() -> None:
        try:
            await refresh(sdk)
        except Exception:  # noqa: BLE001 — background isolation
            log.exception("jellyfin: background refresh (%s) failed", reason)

    # Kept until done: the uninstall hook cancels the ones still running
    # (and an untracked task can be collected mid-flight).
    task = asyncio.create_task(_run())
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)
