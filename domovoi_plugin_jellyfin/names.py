"""This house's Docker names for the Jellyfin container (Domovoi 1.6.0, SDK
1.27; the core's docs/PLUGIN_DEVELOPMENT.md, "Docker names").

Two Domovoi houses can share one machine. Before SDK 1.27 the container had
the name in the ``container_name`` setting (``domovoi-jellyfin``) on every
house, so a second house's Jellyfin took the first one's container, and its
uninstall removed every container carrying the plugin's label, the first
house's too. On SDK 1.27 the container is ``ctx.docker_name(<setting>)``
(``domovoi-jellyfin-<house suffix>``); its volumes and network follow its
name (``<name>-config``, ``<name>-cache``, ``<name>-net``, provision.py),
and it, its volumes and its network carry this house's label.

**An existing house keeps its container exactly as it is.** Once, before
the first reconcile on SDK 1.27, the plugin judges whether the container
under the setting's bare name is this house's (:func:`_judge`) and records
the answer with ``ctx.adopt_legacy`` (group ``jellyfin``: the container,
its two volumes and its network). Adopted, the names stay bare for good and
nothing is added to the container's shape (no label), so its signature is
unchanged and it is not recreated. Declined (nothing there, or not this
house's), this house's Jellyfin gets suffixed, labelled names.

The container is this house's when it carries the plugin's label (or is
the unlabelled one 1.1.0 made) AND this house's own record says it created
a container under that name, published on the port the container
publishes, running the image and media folders that record names (so of
two houses that both ran an older plugin on one Docker, only the one whose
record matches adopts it). Jellyfin keeps its accounts inside its own volume, so there is
no secret of this house's to compare; the record is what this house knows.
When in doubt the answer is no: a new suffixed container beside the old
one is safe, adopting another house's is not.

While the house doesn't know its identity yet (SDK 1.27 at boot), or Docker
doesn't answer the look, :class:`NotSettled` is raised: nothing is
created, stopped or removed, and the next pass tries again. On an older
core the names are the bare ones, as always.
"""

from __future__ import annotations

import json
import logging
from typing import Any

log = logging.getLogger(__name__)

#: The adoption decision's name.
GROUP = "jellyfin"


class NotSettled(RuntimeError):
    """The container's name can't be told yet. Create, stop and remove
    nothing."""


_CTX: Any = None


def bind(ctx: Any) -> None:
    """Keep the plugin context (register): the SDK 1.27 calls are on it."""
    global _CTX
    _CTX = ctx


def supported() -> bool:
    """The core has per-house Docker names (SDK 1.27)."""
    return _CTX is not None and hasattr(_CTX, "adopt_legacy")


def _identity_unknown() -> type[BaseException]:
    from domovoi.docker_names import IdentityUnknown  # SDK 1.27

    return IdentityUnknown


def bases(setting: str) -> list[str]:
    """What one decision covers: the container under the setting's name,
    its two volumes and its network (provision.run_args / network_name)."""
    from domovoi_plugin_jellyfin import provision

    seg = provision.safe_segment(setting)
    out = [setting, f"{seg}-config", f"{seg}-cache", provision.network_name(setting)]
    return list(dict.fromkeys(out))


def container_name(setting: str) -> str:
    """This house's name for the container the setting names. Raises
    :class:`NotSettled` on SDK 1.27 until the decision is recorded."""
    if not supported():
        return setting
    if _CTX.legacy_decision(GROUP) is None:
        raise NotSettled("this house's name for the Jellyfin container isn't settled yet")
    try:
        return _CTX.docker_name(setting)
    except _identity_unknown() as e:
        raise NotSettled(f"this house's identity isn't known yet ({e})") from None


def labels(name: str) -> dict[str, str]:
    """This house's label for a container under ``name`` and its volumes
    and network; none for a bare (adopted, or older core) name, whose
    shape must not change."""
    if not supported():
        return {}
    sfx = _CTX.house_suffix
    if not sfx or not name.endswith("-" + sfx):
        return {}
    try:
        # Everything the core stamps (the house, and its home once known).
        return dict(_CTX.docker_labels())
    except _identity_unknown():
        return {}


def volume_labels(name: str) -> dict[str, str]:
    """The labels a volume of a container under ``name`` gets: the house
    label only, which never changes (``ctx.docker_volume_labels``, Domovoi
    1.6.0; before it, the house label picked out of :func:`labels`). None
    for a bare name."""
    full = labels(name)
    if not full:
        return {}
    getter = getattr(_CTX, "docker_volume_labels", None)
    if getter is not None:
        try:
            return dict(getter())
        except _identity_unknown():
            return {}
    from domovoi import docker_names  # SDK 1.27

    return {k: v for k, v in full.items() if k == docker_names.HOUSE_LABEL}


def owned(name: str, object_labels: dict[str, str] | None) -> bool:
    """Whether a container, volume or network carrying the plugin's label
    is this house's to stop or remove. On an older core every one is, as
    before."""
    if not supported():
        return True
    return bool(_CTX.docker_owned(name, object_labels or {}))


def foreign(object_labels: dict[str, str] | None) -> bool:
    """Labelled for ANOTHER house (never this one's, whatever its name)."""
    if not supported():
        return False
    from domovoi import docker_names  # SDK 1.27

    house = (object_labels or {}).get(docker_names.HOUSE_LABEL)
    return bool(house) and house != _CTX.house_suffix


async def ensure(sdk: Any, row: dict[str, Any] | None) -> str:
    """Decide once (SDK 1.27), then :func:`container_name` for the setting.
    The decision is made before anything is created or reconciled."""
    setting = str(sdk.config.container_name)
    if supported() and _CTX.legacy_decision(GROUP) is None:
        try:
            # Said at once: no look at Docker, no wait inside adopt_legacy.
            _CTX.docker_labels()
        except _identity_unknown() as e:
            raise NotSettled(f"this house's identity isn't known yet ({e})") from None
        ours = await _judge(setting, row)
        if not ours:
            # A "no" is recorded for good: only once Docker has answered
            # (a daemon that is down must not read as "nothing there").
            await _docker_answers()
        try:
            stood = await _CTX.adopt_legacy(bases(setting), ours, group=GROUP)
        except _identity_unknown() as e:
            raise NotSettled(f"this house's identity isn't known yet ({e})") from None
        log.info("jellyfin: the Jellyfin container's Docker name: %s",
                 "the existing container is this house's, kept as it is" if stood
                 else "this house's own (suffixed) name")
    return container_name(setting)


# ─── is the bare-named container this house's? ────────────────────────────

def _absent(err: str | None) -> bool:
    """Docker said there is no such container (not: it couldn't be asked;
    a missing socket also says "no such file or directory")."""
    low = (err or "").lower()
    return (("no such container" in low or "no such object" in low)
            and "docker.sock" not in low and "connect" not in low)


async def _docker_answers() -> None:
    """Raises :class:`NotSettled` unless the Docker daemon answers."""
    from domovoi_plugin_jellyfin import provision

    try:
        rc, _out, err = await provision._run_docker(
            "version", "--format", "{{.Server.Version}}", timeout=20.0)
    except (OSError, TimeoutError) as e:
        raise NotSettled(f"Docker didn't answer ({e})") from None
    if rc != 0:
        raise NotSettled("Docker didn't answer: " + ((err or "").strip()[:160] or f"exit {rc}"))


async def _inspect(name: str) -> dict[str, Any] | None:
    """Labels and published ports of container ``name``; None when there
    is none. Raises :class:`NotSettled` when Docker doesn't answer."""
    from domovoi_plugin_jellyfin import provision

    fmt = ('{"labels":{{json .Config.Labels}},"ports":{{json .HostConfig.PortBindings}},'
           '"image":{{json .Config.Image}},"mounts":{{json .Mounts}}}')
    try:
        rc, out, err = await provision._run_docker(
            "inspect", "--type", "container", "--format", fmt, "--", name, timeout=20.0)
    except (OSError, TimeoutError) as e:
        raise NotSettled(f"Docker didn't answer ({e})") from None
    if rc != 0:
        if _absent(err):
            return None
        raise NotSettled("Docker didn't answer: " + ((err or "").strip()[:160] or f"exit {rc}"))
    try:
        info = json.loads(out or "{}")
    except ValueError:
        raise NotSettled("Docker's answer about the Jellyfin container couldn't be read") from None
    return info if isinstance(info, dict) else None


def _host_ports(info: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    bindings = info.get("ports") if isinstance(info.get("ports"), dict) else {}
    for binds in bindings.values():
        for b in binds or []:
            if isinstance(b, dict) and b.get("HostPort"):
                out.add(str(b["HostPort"]))
    return out


async def _judge(setting: str, row: dict[str, Any] | None) -> bool:
    """Whether the container under the setting's bare name is this
    house's (module docstring)."""
    from domovoi import docker_names  # SDK 1.27

    from domovoi_plugin_jellyfin import provision

    info = await _inspect(setting)
    if info is None:
        return False
    found = info.get("labels") if isinstance(info.get("labels"), dict) else {}
    if found.get(docker_names.HOUSE_LABEL):
        return False                           # a 1.6.0 house's, under a bare name
    signature = str((row or {}).get("mounts_signature") or "")
    recorded = bool(row) and row.get("container_name") == setting and bool(signature)
    if not recorded:
        return False
    if found.get(provision.OWNER_LABEL) == provision.OWNER_VALUE:
        pass
    elif found.get(provision.OWNER_LABEL) is None and "label=" not in signature:
        pass                                   # 1.1.0's, before labels (server.owns_container)
    else:
        return False
    try:
        port = str(int(row.get("http_port")))
    except (TypeError, ValueError):
        return False
    if port not in _host_ports(info):
        return False
    return _shape_matches(info, signature)


def _shape_matches(info: dict[str, Any], signature: str) -> bool:
    """The live container is the one this house's record describes: the
    image and the media folders in the signature it was created with
    (provision.signature). Two houses that both ran an older plugin on one
    Docker may both have a record naming the bare container on the default
    port; only one record's image and folders match what it runs. A folder
    Docker doesn't name (Docker Desktop's WSL form) is a doubt: no."""
    from domovoi import docker_names  # SDK 1.27

    parts = signature.split("|")
    image = next((p[len("image="):] for p in parts if p.startswith("image=")), None)
    if image is not None and image != str(info.get("image") or ""):
        return False
    wanted = set()
    for part in parts:
        host, sep, dest = part.rpartition("->")
        if sep and host and dest.startswith("/media"):
            wanted.add((docker_names.host_path(host), dest))
    live = set()
    for mount in info.get("mounts") or []:
        if not isinstance(mount, dict) or not str(mount.get("Destination") or "").startswith("/media"):
            continue
        source = str(mount.get("Source") or "")
        if docker_names.opaque(source):
            return False
        live.add((docker_names.host_path(source), str(mount.get("Destination"))))
    return live == wanted
