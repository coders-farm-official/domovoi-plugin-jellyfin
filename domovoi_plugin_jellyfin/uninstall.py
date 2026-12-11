"""Uninstall cleanup (Domovoi SDK 1.22, ``ctx.on_uninstall``).

The core runs :func:`run` once when the plugin is uninstalled, with the
admin's data choice, before it removes the plugin's files and (on purge)
its schema and data folder. Only containers carrying the plugin's label
(``org.domovoi.plugin=jellyfin``, provision.OWNER_LABEL) are touched, the
same rule the Jellyfin tab's stop and recreate follow: a container someone
else runs under the same name is left alone.

* ``keep``: the labelled container is stopped (Docker's 10 s grace, so
  Jellyfin closes its database cleanly) and removed. Its volumes stay
  (``<name>-config``: settings, accounts and the library database;
  ``<name>-cache``), so a reinstall picks Jellyfin up as it was.
* ``purge``: the same, then the volumes that container had at ``/config``
  and ``/cache`` (read from the container itself before it goes, never
  guessed from a name a household's own Jellyfin might share) and the
  plugin's own labelled network are deleted. When the container is
  already gone (removed by hand), the volumes are those of the container
  the plugin's row recorded creating with its label, if they are there.

The media folders are read-only bind mounts: nothing here touches them.

Only this house's objects are touched (SDK 1.27, names.py): a container,
volume or network carrying the plugin's label is removed only when it is
this house's (its house label, or a bare name this house adopted). Before
1.6.0 every labelled one was removed, another house's on the same machine
too. When this house's names can't be settled yet (its identity unknown,
Docker not answering) nothing is stopped or removed, and the admin hears
why. On an older core every labelled one is removed, as before.

Before any of that, :func:`server.settle` makes sure no reconcile can
create or start the container again (the watchdog has already stopped for
an enabled plugin; a background refresh still running is cancelled).

The core gives the hook 180 seconds in all (the manifest declares
``[[containers]]``); every docker call has its own timeout inside that,
and a failure is raised in plain words, so the admin reads "Jellyfin Video
Server's cleanup failed: ...; its server may still be running".
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from domovoi_plugin_jellyfin import names as names_mod
from domovoi_plugin_jellyfin import provision, server

log = logging.getLogger(__name__)

LABEL = f"{provision.OWNER_LABEL}={provision.OWNER_VALUE}"
# Where Jellyfin's own volumes are mounted in its container (run_args).
DATA_MOUNTS = ("/config", "/cache")

# Inside the core's 180 s: settle 15 (+ 10 to cancel a stuck pass)
# + ps 10 + inspect 10 + stop 45 + rm 20 + volume rm 25 + network ls 10
# + network rm 10 (+ volume ls 10 when the container is gone) = 165.
SETTLE_SEC = 15.0
LIST_SEC = 10.0
INSPECT_SEC = 10.0
STOP_SEC = 45.0
RM_SEC = 20.0
VOLUME_RM_SEC = 25.0
NETWORK_RM_SEC = 10.0
# How long Docker waits for Jellyfin to stop before it kills it.
STOP_GRACE_SEC = 10

_UNREACHABLE = (
    "cannot connect to the docker daemon",
    "error during connect",
    "is the docker daemon running",
    "docker daemon is not running",
    "permission denied while trying to connect",
)


class CleanupError(RuntimeError):
    """Why the container could not be removed, in words for the admin."""


def _reason(what: str, err: str) -> str:
    text = (err or "").strip()
    if any(marker in text.lower() for marker in _UNREACHABLE):
        return "Docker isn't running or can't be reached, so the Jellyfin container was not stopped"
    first = provision.redact_paths(text.splitlines()[0])[:160] if text else "no error text"
    return f"{what} failed: {first}"


async def _docker(what: str, *args: str, timeout: float) -> str:
    try:
        rc, out, err = await provision._run_docker(*args, timeout=timeout)
    except asyncio.TimeoutError:
        raise CleanupError(f"{what} did not finish within {timeout:.0f} seconds") from None
    except OSError as e:
        raise CleanupError(f"the docker command could not be run ({e.strerror or e})") from None
    if rc != 0:
        raise CleanupError(_reason(what, err))
    return out


def _labels(raw: str) -> dict[str, str]:
    """Docker's ``{{.Labels}}`` (``k=v,k2=v2``) as a dict."""
    out: dict[str, str] = {}
    for part in (raw or "").split(","):
        k, sep, v = part.partition("=")
        if sep and k.strip():
            out[k.strip()] = v.strip()
    return out


def _listed(out: str) -> list[tuple[str, dict[str, str]]]:
    """``name|labels`` lines (a ``--format '{{.Names}}|{{.Labels}}'``
    listing)."""
    found: list[tuple[str, dict[str, str]]] = []
    for line in (out or "").splitlines():
        name, _, raw = line.strip().partition("|")
        if name:
            found.append((name.strip(), _labels(raw)))
    return found


def _ours(listing: str) -> list[str]:
    """Labelled container names that are this house's (names.owned), minus
    anything that isn't a plain name or is one of the core's own (never
    touched, label or not)."""
    found = []
    for name, labels in _listed(listing):
        if (provision.container_name_problem(name) is None and name not in found
                and names_mod.owned(name, labels)):
            found.append(name)
    return found


def _data_volumes(inspect_json: str) -> list[str]:
    """The named volumes the containers have at /config and /cache."""
    try:
        items = json.loads(inspect_json or "[]") or []
    except ValueError:
        raise CleanupError("docker inspect gave an answer that can't be read") from None
    volumes: list[str] = []
    for item in items if isinstance(items, list) else []:
        for mount in (item or {}).get("Mounts") or []:
            if (mount or {}).get("Type") != "volume":
                continue
            name = mount.get("Name")
            if (mount.get("Destination") in DATA_MOUNTS and isinstance(name, str) and name
                    and name not in volumes):
                volumes.append(name)
    return volumes


async def _volumes_from_row(sdk: Any) -> list[str]:
    """The container is gone: the volumes of the one the plugin's row
    recorded creating (with its label, 1.1.1 on), if they are still there."""
    try:
        row = await server.read_row(sdk)
    except Exception as e:  # noqa: BLE001 — nothing to go on, nothing deleted
        log.info("jellyfin: uninstall: the server row can't be read (%s)", e)
        return []
    name = (row or {}).get("container_name") or ""
    signature = (row or {}).get("mounts_signature") or ""
    if not name or "label=" not in signature or provision.container_name_problem(name):
        return []
    base = provision.safe_segment(name)
    wanted = [f"{base}-config", f"{base}-cache"]
    there = dict(_listed(await _docker(
        "docker volume ls", "volume", "ls", "--filter", f"name={base}-",
        "--format", "{{.Name}}|{{.Labels}}", timeout=LIST_SEC,
    )))
    return [v for v in wanted if v in there and names_mod.owned(v, there[v])]


async def run(sdk: Any, data: str) -> None:
    """Remove the plugin's Jellyfin container for an uninstall (``data``:
    keep or purge)."""
    if data not in ("keep", "purge"):
        raise CleanupError(f"unknown data choice {data!r}")
    await server.settle(SETTLE_SEC)

    if not provision.docker_available():
        if not getattr(sdk.config, "manage_server", True):
            # The household runs Jellyfin itself and this machine has no
            # docker: nothing of this plugin's can be running here.
            log.info("jellyfin: uninstall: no docker CLI and the server is not managed; nothing to stop")
            return
        raise CleanupError(
            "the docker command was not found, so the Jellyfin container was not stopped")

    if names_mod.supported():
        # This house's objects only (names.py). A plugin never run on SDK
        # 1.27 decides here, the same way it would have at its first start.
        try:
            row = await server.read_row(sdk)
        except Exception as e:  # noqa: BLE001 — nothing to go on: decided without it
            log.info("jellyfin: uninstall: the server row can't be read (%s)", e)
            row = None
        try:
            await names_mod.ensure(sdk, row)
        except names_mod.NotSettled as e:
            raise CleanupError(
                f"it can't be told yet which Jellyfin container is this house's ({e}), "
                "so none was stopped") from None

    names = _ours(await _docker(
        "docker ps", "ps", "-a", "--filter", f"label={LABEL}",
        "--format", "{{.Names}}|{{.Labels}}", timeout=LIST_SEC,
    ))
    volumes: list[str] = []
    if names:
        if data == "purge":
            volumes = _data_volumes(await _docker(
                "docker inspect", "inspect", "--type", "container", *names,
                timeout=INSPECT_SEC,
            ))
        await _docker("docker stop", "stop", "--time", str(STOP_GRACE_SEC), *names,
                      timeout=STOP_SEC)
        await _docker("docker rm", "rm", *names, timeout=RM_SEC)
        log.info("jellyfin: uninstall (%s): removed %s", data, ", ".join(names))
    else:
        log.info("jellyfin: uninstall (%s): no Jellyfin container of ours to remove", data)
        if data == "purge":
            volumes = await _volumes_from_row(sdk)

    if data != "purge":
        return
    if volumes:
        await _docker("docker volume rm", "volume", "rm", *volumes, timeout=VOLUME_RM_SEC)
    networks = [n for n, labels in _listed(await _docker(
        "docker network ls", "network", "ls", "--filter", f"label={LABEL}",
        "--format", "{{.Name}}|{{.Labels}}", timeout=LIST_SEC,
    )) if names_mod.owned(n, labels)]
    if networks:
        await _docker("docker network rm", "network", "rm", *networks, timeout=NETWORK_RM_SEC)
    log.info("jellyfin: uninstall (purge): deleted %d volume(s) and %d network(s)",
             len(volumes), len(networks))
