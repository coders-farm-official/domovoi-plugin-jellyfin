"""Docker provisioning for the managed Jellyfin container.

Modeled on the core MPD provisioner: Docker is driven via subprocess
invocations of the ``docker`` CLI (no new Python dependency — the core
already assumes docker on PATH for Postgres/MPD). All helpers are
idempotent; the watchdog calls them every tick.

Container shape:

* ``--restart unless-stopped`` — survives host reboots; an explicit
  stop (dashboard, ``docker stop``) sticks.
* named volumes ``<name>-config`` / ``<name>-cache`` for /config and
  /cache — Jellyfin's own state survives recreates, so config-drift
  reconciliation (port/image/mount changes) is a cheap rm+run.
* media folders mounted read-only under /media/... — the plugin never
  lets Jellyfin write into user media.

* published on 127.0.0.1 only, with NO media mounted, until Jellyfin's
  own first-run wizard is finished (R7-JELLYFIN-1): a new Jellyfin has no
  account and the first visitor to its wizard becomes its administrator,
  so until an admin has created that account (the Jellyfin tab does it
  over loopback) other devices on the LAN can't reach it. Programs on the
  Domovoi server itself still can: loopback is the machine, not a person.
  Once set up it is published on the LAN port with the media folders.
* on its own Docker network (``<name>-net``), not Docker's default
  bridge, so other containers on this machine can't reach it either
  (delta item 3).
* labelled ``org.domovoi.plugin=jellyfin``: the plugin stops, removes or
  recreates only a container it made (delta item 2). On SDK 1.27 its name
  is this house's and it, its volumes and its network also carry this
  house's label (names.py); a container labelled for another house is
  never this plugin's.
* hardened (R7-JELLYFIN-5): no new privileges, a short capability list,
  a memory cap and a process cap.

Drift detection: the exact container shape is summarized into a stable
``signature`` string persisted on the ``jellyfin_server`` row at create
time; when live settings produce a different signature, the watchdog
recreates the container.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from domovoi_plugin_jellyfin import disclosure, names

log = logging.getLogger(__name__)

# Docker container names must be [a-zA-Z0-9][a-zA-Z0-9_.-]*.
_DOCKER_NAME_RE = re.compile(r"[^a-zA-Z0-9_.\-]")

# Jellyfin's fixed in-container HTTP port.
_JELLYFIN_INTERNAL_PORT = 8096

# The image a fresh install runs (R7-JELLYFIN-5): pinned by digest, so the
# image is the one that was checked, not whatever a tag points at on the day
# of the pull. Checked against Docker Hub (docker buildx imagetools inspect,
# 2026-11-30): the official image's tag 12.1 is this digest, a multi-platform
# index (linux/amd64 and linux/arm64). Docker pulls by the digest; the tag is
# for people reading it.
# An install that already created its container keeps the image it runs
# (server.effective_image), so an upgrade never moves Jellyfin's database
# to a different version behind the household's back.
PINNED_IMAGE = (
    "jellyfin/jellyfin:12.1@sha256:"
    "78d3ea1207d1322471fcac39a614f004f2ccf7e878f95ab2977d752f07e4dd7e"
)

# Container limits (R7-JELLYFIN-5). Jellyfin is .NET plus ffmpeg: threads
# count against the pids cap, so it is generous; the memory cap is a setting
# (container_memory) with this default.
DEFAULT_MEMORY = "4g"
PIDS_LIMIT = 2048
# Docker's default capability set minus what Jellyfin never uses (raw
# sockets, device nodes, chroot, audit, file capabilities, binding low
# ports, killing other users' processes). Kept: what root inside the image
# needs to own and write its /config and /cache volumes and read the media
# folders the household mounted.
KEPT_CAPABILITIES = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID")

# Settings that reach the docker CLI as arguments (R7-JELLYFIN-8).
# Docker's own container-name rule is 128 characters; the core's rule for every
# name this plugin gives it (docker_names._NAME_RE, 111) applies to each name
# derived from the setting too (names.bases: "-config", "-cache", "-net"; the
# claim volume "-claim" is shorter), so the longest setting is 111 - 7 = 104.
# A longer one is refused at the setting, never raised later.
# The manifest's image-reference shape.
CONTAINER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,103}\Z")
IMAGE_REF_RE = re.compile(r"^[a-z0-9][A-Za-z0-9._/:-]{0,254}(@sha256:[0-9a-f]{64})?\Z")
MEMORY_RE = re.compile(r"^[1-9][0-9]{0,5}[mg]\Z")
MIN_MEMORY_MB = 256

# The label that marks a container as this plugin's (delta item 2).
OWNER_LABEL = "org.domovoi.plugin"
OWNER_VALUE = "jellyfin"
# Names the core's own containers use (mirrors domovoi.container_guard.model,
# merged with the core's list when it has one): a Jellyfin container under
# one of these names would be stopped or removed by the Jellyfin tab's stop
# or recreate.
_RESERVED_NAMES = frozenset({
    "domovoi-postgres", "domovoi-flyway", "domovoi-flyway-test",
    "domovoi-searxng", "domovoi-letta", "domovoi-tor", "domovoi-fh-listener",
})
_RESERVED_PREFIXES = ("domovoi-mpd-", "domovoi-decode-")


def _reserved() -> tuple[frozenset[str], tuple[str, ...]]:
    try:
        from domovoi.container_guard.model import (
            RESERVED_CONTAINER_NAMES,
            RESERVED_CONTAINER_PREFIXES,
        )
    except Exception:  # noqa: BLE001 — an older core: the local copy
        return _RESERVED_NAMES, _RESERVED_PREFIXES
    return (
        _RESERVED_NAMES | frozenset(RESERVED_CONTAINER_NAMES),
        _RESERVED_PREFIXES + tuple(RESERVED_CONTAINER_PREFIXES),
    )


def container_name_problem(name: str) -> str | None:
    """Why ``name`` can't be the managed container's name, or None."""
    if not CONTAINER_NAME_RE.match(name or ""):
        return disclosure.BAD_NAME
    names, prefixes = _reserved()
    if name in names or name.startswith(prefixes):
        return disclosure.RESERVED_NAME
    return None


def image_problem(image: str) -> str | None:
    """Why ``image`` can't be passed to ``docker run``, or None."""
    if not IMAGE_REF_RE.match(image or ""):
        return disclosure.BAD_IMAGE
    return None


def memory_limit(raw: str | None) -> str:
    """The ``--memory`` value: the setting when it is a plain size like
    ``4g`` or ``3072m`` of at least 256m, else the default."""
    value = (raw or "").strip().lower()
    if not MEMORY_RE.match(value):
        return DEFAULT_MEMORY
    mb = int(value[:-1]) * (1024 if value.endswith("g") else 1)
    return value if mb >= MIN_MEMORY_MB else DEFAULT_MEMORY


def network_name(name: str) -> str:
    """The container's own Docker network."""
    return f"{safe_segment(name)}-net"


def docker_available() -> bool:
    return shutil.which("docker") is not None


def safe_segment(value: str) -> str:
    cleaned = _DOCKER_NAME_RE.sub("-", value).strip("-_.")
    return cleaned or "media"


# ─── docker subprocess helpers ────────────────────────────────────────────

async def _run_docker(*args: str, timeout: float = 60.0) -> tuple[int, str, str]:
    """Run ``docker <args>``. Returns (returncode, stdout, stderr).

    On a timeout, and when the caller is cancelled (the uninstall hook
    cancels a reconcile still running, uninstall.py), the docker process is
    killed too: a ``docker run`` must not go on after the task that asked
    for it is gone."""
    proc = await asyncio.create_subprocess_exec(
        "docker", *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=5.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
        raise
    rc = proc.returncode if proc.returncode is not None else -1
    return rc, (stdout or b"").decode(errors="replace"), (stderr or b"").decode(errors="replace")


async def container_state(name: str) -> tuple[str, datetime | None] | None:
    """Return ``(State.Status, State.StartedAt)``, or None if the container
    doesn't exist. Docker not answering is not "no container": raises
    :class:`names.NotSettled` (do nothing this pass)."""
    rc, out, err = await _run_docker(
        "inspect", "-f", "{{.State.Status}}|{{.State.StartedAt}}", name,
        timeout=10.0,
    )
    if rc != 0:
        if names._absent(err):
            return None
        raise names.NotSettled(
            "Docker didn't answer: " + ((err or "").strip()[:160] or f"exit {rc}"))
    raw = out.strip()
    if not raw:
        return None
    status, _, started_raw = raw.partition("|")
    return status.strip(), _parse_docker_time(started_raw.strip())


async def container_owned_label(name: str) -> bool | None:
    """Whether the container carries this plugin's label: True / False, or
    None when there is no such container (or docker can't say)."""
    rc, out, _ = await _run_docker(
        "inspect", "-f", "{{json .Config.Labels}}", name, timeout=10.0,
    )
    if rc != 0:
        return None
    try:
        labels = json.loads(out.strip() or "null") or {}
    except ValueError:
        return False
    if not isinstance(labels, dict) or names.foreign(labels):
        return False                    # another house's (SDK 1.27)
    return labels.get(OWNER_LABEL) == OWNER_VALUE


def _label_args(labels: dict[str, str] | None) -> list[str]:
    return [a for k, v in sorted((labels or {}).items()) for a in ("--label", f"{k}={v}")]


async def ensure_network(name: str, labels: dict[str, str] | None = None) -> None:
    """Create the container's own network once (idempotent). ``labels``:
    this house's (SDK 1.27), on a network it creates."""
    net = network_name(name)
    rc, _, _ = await _run_docker("network", "inspect", net, timeout=15.0)
    if rc == 0:
        return
    rc, _, err = await _run_docker(
        "network", "create", "--label", f"{OWNER_LABEL}={OWNER_VALUE}",
        *_label_args(labels), net, timeout=30.0,
    )
    if rc != 0 and "already exists" not in err:
        raise RuntimeError(f"docker network create {net}: {err.strip()[:300]}")


# Docker Engine before 28 on Linux could let a device on the same network
# segment reach a port published on 127.0.0.1 by routing to the bridge
# address (fixed in 28.0). Docker Desktop keeps its bridge inside its VM.
MIN_SAFE_ENGINE_MAJOR = 28
_ENGINE: tuple[str, str, str] | None = None


async def engine_info() -> tuple[str, str, str] | None:
    """``(version, os, platform name)`` of the Docker engine, read once."""
    global _ENGINE
    if _ENGINE is None:
        try:
            rc, out, _ = await _run_docker(
                "version", "--format",
                "{{.Server.Version}}|{{.Server.Os}}|{{.Server.Platform.Name}}",
                timeout=15.0,
            )
        except TimeoutError:
            return None
        if rc != 0:
            return None
        version, _, rest = out.strip().partition("|")
        os_name, _, platform = rest.partition("|")
        _ENGINE = (version.strip(), os_name.strip().lower(), platform.strip())
    return _ENGINE


def engine_problem(info: tuple[str, str, str] | None) -> str | None:
    """Why the loopback (setup) phase can't run on this engine, or None.
    Fails closed: an engine that can't be read, or a Linux engine whose
    version doesn't parse, is refused like a Linux Docker Engine (not
    Docker Desktop) older than 28."""
    if not info:
        return disclosure.ENGINE_UNKNOWN
    version, os_name, platform = info
    if os_name != "linux" or "desktop" in platform.lower():
        return None
    m = re.match(r"^(\d+)\.", version)
    if not m:
        return disclosure.ENGINE_UNKNOWN
    return disclosure.OLD_ENGINE if int(m.group(1)) < MIN_SAFE_ENGINE_MAJOR else None


def loopback_publish_unsafe(info: tuple[str, str, str] | None) -> bool:
    return engine_problem(info) is not None


def _parse_docker_time(raw: str) -> datetime | None:
    """Parse docker's RFC3339-with-nanoseconds timestamps. Docker emits
    ``0001-01-01T00:00:00Z`` for never-started containers — treat that
    (and anything unparseable) as None."""
    if not raw or raw.startswith("0001-01-01"):
        return None
    # Trim nanoseconds to microseconds and normalize the Z suffix.
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$", raw)
    if not m:
        return None
    base, frac, tz = m.groups()
    frac = (frac or "")[:6].ljust(6, "0")
    tz = "+00:00" if tz in (None, "Z") else tz
    try:
        return datetime.fromisoformat(f"{base}.{frac}{tz}")
    except ValueError:
        return None


_PATH_RE = re.compile(
    r"""(?xi)
    (?:[A-Za-z]:[\\/][^\s"',;)]*)            # C:\Users\... / C:/Users/...
    | (?:\\\\[^\s"',;)]+)                    # \\server\share\...
    | (?:/(?:home|Users|root|mnt|media|srv|var|opt|data)/[^\s"',;)]*)
    """
)


def redact_paths(message: str) -> str:
    """Docker's own words with host paths taken out. Reconcile failures
    are shown on the Jellyfin page and read by anyone who can open the
    dashboard; the reason ("invalid mount", "port already allocated") is
    what helps, the layout of the user's disk is not."""
    return _PATH_RE.sub("<path>", message or "")


async def start_container(name: str) -> None:
    rc, _, err = await _run_docker("start", name, timeout=60.0)
    if rc != 0:
        raise RuntimeError(f"docker start {name}: {err.strip()[:300]}")


async def stop_container(name: str) -> None:
    rc, _, err = await _run_docker("stop", name, timeout=120.0)
    if rc != 0:
        raise RuntimeError(f"docker stop {name}: {err.strip()[:300]}")


async def remove_container(name: str) -> None:
    """``docker rm -f`` — no-op if the container doesn't exist."""
    rc, _, err = await _run_docker("rm", "-f", name, timeout=120.0)
    if rc != 0 and "No such container" not in err:
        raise RuntimeError(f"docker rm -f {name}: {err.strip()[:300]}")


# ─── mount planning ───────────────────────────────────────────────────────

def parse_media_dirs(raw: str) -> list[Path]:
    """Split the semicolon-separated ``media_dirs`` setting (semicolons
    because Windows paths contain drive colons)."""
    dirs: list[Path] = []
    for part in (raw or "").split(";"):
        part = part.strip().strip('"')
        if part:
            dirs.append(Path(part).expanduser())
    return dirs


def plan_mounts(
    *,
    media_dirs: list[Path],
    music_dir: str | None,
) -> list[tuple[str, str]]:
    """Return ``(host_path_posix, container_path)`` pairs, all read-only.

    Container paths are ``/media/<sanitized-basename>`` with a numeric
    suffix on collisions; the music library (when enabled) is pinned at
    ``/media/music``. Host paths that don't exist are skipped with a log
    line — Docker Desktop on Windows refuses bind mounts of missing
    paths, and one stale folder must not wedge the whole server.
    """
    mounts: list[tuple[str, str]] = []
    taken: set[str] = set()

    if music_dir:
        host = Path(music_dir).expanduser()
        if host.exists():
            mounts.append((host.as_posix(), "/media/music"))
            taken.add("music")
        else:
            log.warning("jellyfin: music dir %s missing; not mounted", host)

    for host in media_dirs:
        if not host.exists():
            log.warning("jellyfin: media folder %s missing; not mounted", host)
            continue
        base = safe_segment(host.name).lower()
        candidate, n = base, 2
        while candidate in taken:
            candidate, n = f"{base}-{n}", n + 1
        taken.add(candidate)
        mounts.append((host.as_posix(), f"/media/{candidate}"))
    return mounts


def signature(
    *,
    image: str,
    http_port: int,
    mounts: list[tuple[str, str]],
    lan: bool = True,
    memory: str = DEFAULT_MEMORY,
    labels: dict[str, str] | None = None,
) -> str:
    """Stable summary of the container shape, persisted at create time
    and compared against live settings to detect drift. Where the port is
    published and the limits are part of it, so finishing first-run setup
    (loopback -> LAN) and a memory change both recreate the container.
    ``labels`` (this house's, SDK 1.27) are part of it only when there are
    any: a container under a bare name keeps the signature it had."""
    parts = [
        f"image={image}", f"port={http_port}",
        f"publish={'lan' if lan else 'loopback'}",
        f"memory={memory}", f"pids={PIDS_LIMIT}", "caps=" + ",".join(KEPT_CAPABILITIES),
        "net=own", f"label={OWNER_LABEL}",
    ]
    parts += [f"house={k}={v}" for k, v in sorted((labels or {}).items())]
    parts += [f"{host}->{container}" for host, container in mounts]
    return "|".join(parts)


def run_args(
    *,
    name: str,
    image: str,
    http_port: int,
    mounts: list[tuple[str, str]],
    lan: bool,
    memory: str = DEFAULT_MEMORY,
    pull_never: bool = False,
    labels: dict[str, str] | None = None,
) -> list[str]:
    """The ``docker run`` argument list (no docker is called here).

    ``lan`` False publishes the port on 127.0.0.1 only: the core's probe
    and the setup step reach it, nothing on the network does. Media is
    mounted read-only, and only what the caller passes (server.py passes
    none until first-run setup is finished)."""
    publish = (
        f"{http_port}:{_JELLYFIN_INTERNAL_PORT}" if lan
        else f"127.0.0.1:{http_port}:{_JELLYFIN_INTERNAL_PORT}"
    )
    args = [
        "run", "-d",
        "--name", name,
        "--label", f"{OWNER_LABEL}={OWNER_VALUE}",
        *_label_args(labels),
        "--network", network_name(name),
        "--restart", "unless-stopped",
        "-p", publish,
        "--security-opt", "no-new-privileges",
        "--cap-drop", "ALL",
    ]
    for cap in KEPT_CAPABILITIES:
        args += ["--cap-add", cap]
    args += [
        "--memory", memory,
        "--pids-limit", str(PIDS_LIMIT),
        "-v", f"{safe_segment(name)}-config:/config",
        "-v", f"{safe_segment(name)}-cache:/cache",
    ]
    for host, container in mounts:
        args += ["-v", f"{host}:{container}:ro"]
    if pull_never:
        args += ["--pull", "never"]
    args.append(image)
    return args


async def image_present(image: str) -> bool:
    """Whether ``image`` is already on this machine (no pull needed)."""
    try:
        rc, _, _ = await _run_docker(
            "image", "inspect", "--format", "{{.Id}}", image, timeout=30.0,
        )
    except asyncio.TimeoutError:
        return False
    return rc == 0


async def pull_image(image: str) -> None:
    """``docker pull`` (held to the internet answer); raises on failure."""
    _require_internet("the Jellyfin server image")
    rc, _, err = await _run_docker("pull", image, timeout=900.0)
    if rc != 0:
        raise RuntimeError(f"docker pull: {err.strip()[:300]}")


def _require_internet(what: str) -> None:
    """The household's internet answer, for egress with no URL (a
    ``docker run`` that pulls). A core without the gate has no answer to
    keep (SDK < 1.4)."""
    try:
        from domovoi.sdk import egress
    except ImportError:  # pragma: no cover — older core
        return
    egress.require_internet(what)


# ─── create / ensure ──────────────────────────────────────────────────────

async def create_container(
    *,
    name: str,
    image: str,
    http_port: int,
    mounts: list[tuple[str, str]],
    lan: bool = True,
    memory: str = DEFAULT_MEMORY,
    labels: dict[str, str] | None = None,
) -> None:
    """``docker run`` the Jellyfin container (pulls the image on first
    use — minutes on a cold pull, so callers keep this off the request
    path).

    A pull is internet use with no URL, so it is held to the household's
    internet answer (R7-JELLYFIN-3): an image already here runs with
    ``--pull never``; a missing one is pulled only when the internet is
    not turned off (``egress.InternetTurnedOff`` otherwise, which the
    reconcile records on the row)."""
    present = await image_present(image)
    if not present:
        _require_internet("the Jellyfin server image")
    # Settled before anything is made: an identity that turns unknown here
    # raises, it never makes an unlabelled network or volume.
    volume_labels = names.volume_labels(name) if labels else {}
    await ensure_network(name, labels)
    if volume_labels:
        # This house's label on its volumes too (SDK 1.27): made here, before
        # `docker run` would make them unlabelled. The house label only
        # (ctx.docker_volume_labels): a volume's labels must never change. One
        # that is there already is left exactly as it is.
        for volume in (f"{safe_segment(name)}-config", f"{safe_segment(name)}-cache"):
            rc, _, _ = await _run_docker("volume", "inspect", volume, timeout=15.0)
            if rc == 0:
                continue
            rc, _, err = await _run_docker(
                "volume", "create", "--label", f"{OWNER_LABEL}={OWNER_VALUE}",
                *_label_args(volume_labels), volume, timeout=30.0)
            if rc != 0:
                raise RuntimeError(f"docker volume create {volume}: {err.strip()[:300]}")
    args = run_args(
        name=name, image=image, http_port=http_port, mounts=mounts,
        lan=lan, memory=memory, pull_never=present, labels=labels,
    )
    rc, _, err = await _run_docker(*args, timeout=900.0)
    if rc != 0:
        raise RuntimeError(f"docker run {name}: {err.strip()[:500]}")
    log.info(
        "jellyfin: created container %s (port %d, %s)",
        name, http_port, "LAN" if lan else "this machine only",
    )


async def ensure_container(
    *,
    name: str,
    image: str,
    http_port: int,
    mounts: list[tuple[str, str]],
    applied_signature: str | None,
    lan: bool = True,
    memory: str = DEFAULT_MEMORY,
    labels: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Converge the container toward "exists and running with the wanted
    shape". Returns ``(action, signature)`` where action is one of
    ``created`` | ``started`` | ``recreated`` | ``ok``.

    Drift (wanted signature != applied one) is resolved by rm+run: all
    Jellyfin state lives in the named config/cache volumes, so a
    recreate is cheap and lossless. A container this row never recorded
    creating (``applied_signature`` None: a reinstall finding one left
    behind) is recreated too, since nothing says where it is published.
    """
    wanted = signature(
        image=image, http_port=http_port, mounts=mounts, lan=lan, memory=memory,
        labels=labels,
    )
    state = await container_state(name)

    recreating = state is not None and applied_signature != wanted
    if recreating:
        # Know the next container can be made before removing this one: an
        # image that isn't here is pulled first, and if that fails for any
        # reason (internet off, no such tag, registry down) the running
        # server is left as it is (delta item 8, recheck item 10).
        if not await image_present(image):
            await pull_image(image)
        log.info("jellyfin: container %s drifted from settings; recreating", name)
        await remove_container(name)
        state = None

    if state is None and lan and not recreating:
        # The container vanished between the caller's look and this one
        # (removed by hand mid-pass). Never create a server from nothing on
        # the LAN: the caller clears the flag and the next pass creates it
        # on loopback (recheck item 3).
        return "vanished", applied_signature or ""

    if state is None:
        await create_container(
            name=name, image=image, http_port=http_port, mounts=mounts,
            lan=lan, memory=memory, labels=labels,
        )
        return ("recreated" if recreating else "created"), wanted

    status, _started = state
    if status == "running":
        return "ok", wanted
    await start_container(name)
    return "started", wanted
