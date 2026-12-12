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
this house's (its house label, or a bare name this house adopted AND holds
the claim volume for, names.claim). Before 1.6.0 every labelled one was
removed, another house's on the same machine too. When this house's names
can't be settled yet (its identity unknown, Docker not answering) nothing is
stopped or removed, and the admin hears why; the same when an adopted set's
claim is another house's. The claim volume is removed last, on a purge only (a keep leaves the
volumes, so the claim stays with them). On an older core
every labelled one is removed as before, except one that carries a house
label (an older core never writes it, so it is another house's).
Labels are read from Docker's JSON, never split out of comma-separated text.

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

from domovoi_plugin_jellyfin import disclosure
from domovoi_plugin_jellyfin import names as names_mod
from domovoi_plugin_jellyfin import provision, server

log = logging.getLogger(__name__)

LABEL = f"{provision.OWNER_LABEL}={provision.OWNER_VALUE}"
# Where Jellyfin's own volumes are mounted in its container (run_args).
DATA_MOUNTS = ("/config", "/cache")

# Inside the core's 180 s: settle 15 (+ 10 to cancel a stuck pass)
# + the claim look 10 + ps 10 + inspect 10 + stop 30 + rm 15 + volume rm 20
# + network ls 10 + network inspect 10 + network rm 10 + claim rm 10 = 160
# (the alternative to stop, rm and the volume rm, when the container is gone:
# volume ls 10 + volume inspect 10).
SETTLE_SEC = 15.0
LIST_SEC = 10.0
INSPECT_SEC = 10.0
STOP_SEC = 30.0
RM_SEC = 15.0
VOLUME_RM_SEC = 20.0
NETWORK_RM_SEC = 10.0
CLAIM_RM_SEC = 10.0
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


def _json_items(raw: str, what: str) -> list[dict[str, Any]]:
    """Docker's own JSON (``docker inspect`` of containers, networks or
    volumes): every item with its labels as a real object, never split out
    of comma-separated text (a label value may hold a comma)."""
    try:
        items = json.loads(raw or "[]") or []
    except ValueError:
        raise CleanupError(f"docker inspect gave an answer about the {what} that can't be read") from None
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _item_labels(item: dict[str, Any], *, container: bool) -> dict[str, str]:
    raw = (item.get("Config") or {}).get("Labels") if container else item.get("Labels")
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def _names(out: str) -> list[str]:
    """One name per line (a ``--format '{{.Names}}'`` listing)."""
    found: list[str] = []
    for line in (out or "").splitlines():
        name = line.strip()
        if name and name not in found:
            found.append(name)
    return found


def _candidates(listing: str) -> list[str]:
    """Labelled container names worth looking at: not one that isn't a plain
    name or is one of the core's own (never touched, label or not)."""
    return [n for n in _names(listing) if provision.container_name_problem(n) is None]


class _Verdicts:
    """What the per-object checks found: the sets whose claim is this house's
    (released on a purge) and the ones another house holds (left alone)."""

    def __init__(self) -> None:
        self.held: set[str] = set()
        self.refused: list[str] = []


async def _ours(items: list[dict[str, Any]], v: _Verdicts) -> list[dict[str, Any]]:
    """The inspected containers that are this house's (names.owned_claimed:
    by the labels Docker reports for each, and for one held only through
    adoption by the claim of its own set)."""
    mine = []
    for item in items:
        name = str(item.get("Name") or "").lstrip("/")
        if name and await names_mod.owned_claimed(
                name, _item_labels(item, container=True), container=True,
                held=v.held, refused=v.refused):
            mine.append(item)
    return mine


def _data_volumes(items: list[dict[str, Any]]) -> list[str]:
    """The named volumes the containers have at /config and /cache."""
    volumes: list[str] = []
    for item in items:
        for mount in item.get("Mounts") or []:
            if (mount or {}).get("Type") != "volume":
                continue
            name = mount.get("Name")
            if (mount.get("Destination") in DATA_MOUNTS and isinstance(name, str) and name
                    and name not in volumes):
                volumes.append(name)
    return volumes


async def _volumes_from_row(sdk: Any, v: _Verdicts) -> list[str]:
    """The container is gone: the volumes of the one the plugin's row
    recorded creating (with its label, 1.1.1 on), if they are still there
    and are this house's."""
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
    there = _names(await _docker(
        "docker volume ls", "volume", "ls", "--filter", f"name={base}-",
        "--format", "{{.Name}}", timeout=LIST_SEC,
    ))
    present = [v for v in wanted if v in there]
    if not present:
        return []
    inspected = _json_items(await _docker(
        "docker volume inspect", "volume", "inspect", *present, timeout=LIST_SEC), "volumes")
    return [str(i.get("Name")) for i in inspected
            if str(i.get("Name")) in present
            and await names_mod.owned_claimed(
                str(i.get("Name")), _item_labels(i, container=False),
                held=v.held, refused=v.refused)]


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

    setting = str(getattr(sdk.config, "container_name", ""))
    verdicts = _Verdicts()
    if names_mod.supported():
        if provision.container_name_problem(setting) is not None:
            raise CleanupError(
                "the Container name setting isn't a valid container name, so it can't be "
                "told which Jellyfin container is this house's and none was stopped")
        # This house's objects only (names.py). A plugin never run on SDK
        # 1.27 decides here, the same way it would have at its first start.
        try:
            row = await server.read_row(sdk)
        except Exception as e:  # noqa: BLE001 — nothing to go on: decided without it
            log.info("jellyfin: uninstall: the server row can't be read (%s)", e)
            row = None
        try:
            await names_mod.ensure(sdk, row)
            # An adopted (bare) set is removed only when Docker says it is
            # this house's (the claim): another house's is left alone.
            current = names_mod.container_name(setting)
            await names_mod.require_claim(current)
            if names_mod.needs_claim(current):
                verdicts.held.add(current)
        except names_mod.NotSettled as e:
            raise CleanupError(
                f"it can't be told yet which Jellyfin container is this house's ({e}), "
                "so none was stopped") from None
        except names_mod.ClaimRefused as e:
            raise CleanupError(f"{e} Nothing of it was stopped or removed.") from None

    candidates = _candidates(await _docker(
        "docker ps", "ps", "-a", "--filter", f"label={LABEL}",
        "--format", "{{.Names}}", timeout=LIST_SEC,
    ))
    ours: list[dict[str, Any]] = []
    if candidates:
        try:
            ours = await _ours(_json_items(await _docker(
                "docker inspect", "inspect", "--type", "container", *candidates,
                timeout=INSPECT_SEC,
            ), "containers"), verdicts)
        except names_mod.NotSettled as e:
            raise CleanupError(f"the claim on a Jellyfin container couldn't be read ({e}), "
                               "so none was stopped") from None
    names = [str(i["Name"]).lstrip("/") for i in ours]
    volumes: list[str] = []
    if names:
        if data == "purge":
            volumes = _data_volumes(ours)
        await _docker("docker stop", "stop", "--time", str(STOP_GRACE_SEC), *names,
                      timeout=STOP_SEC)
        await _docker("docker rm", "rm", *names, timeout=RM_SEC)
        log.info("jellyfin: uninstall (%s): removed %s", data, ", ".join(names))
    else:
        log.info("jellyfin: uninstall (%s): no Jellyfin container of ours to remove", data)
        if data == "purge":
            try:
                volumes = await _volumes_from_row(sdk, verdicts)
            except names_mod.NotSettled as e:
                raise CleanupError(f"the claim on the Jellyfin volumes couldn't be read ({e})") from None

    networks: list[str] = []
    if data == "purge":
        if volumes:
            await _docker("docker volume rm", "volume", "rm", *volumes, timeout=VOLUME_RM_SEC)
        listed = _names(await _docker(
            "docker network ls", "network", "ls", "--filter", f"label={LABEL}",
            "--format", "{{.Name}}", timeout=LIST_SEC,
        ))
        if listed:
            inspected = _json_items(await _docker(
                "docker network inspect", "network", "inspect", *listed,
                timeout=LIST_SEC), "networks")
            try:
                networks = [str(i.get("Name")) for i in inspected
                            if await names_mod.owned_claimed(
                                str(i.get("Name")), _item_labels(i, container=False),
                                held=verdicts.held, refused=verdicts.refused)]
            except names_mod.NotSettled as e:
                raise CleanupError(f"the claim on the Jellyfin network couldn't be read ({e})") from None
        if networks:
            await _docker("docker network rm", "network", "rm", *networks, timeout=NETWORK_RM_SEC)
        log.info("jellyfin: uninstall (purge): deleted %d volume(s) and %d network(s)",
                 len(volumes), len(networks))
    if data == "purge":
        # Last, and only on a purge: the claim says whose the set was while any
        # of it (the kept -config and -cache volumes) is still there. Every
        # set of ours the checks found, the old one after a Container name
        # change too, so no stale claim is left to refuse another house.
        for which in sorted(verdicts.held):
            try:
                held = await names_mod.claim_held(which)
            except names_mod.NotSettled as e:
                raise CleanupError(f"the claim on the Jellyfin set couldn't be read ({e})") from None
            if held:
                await _docker("docker volume rm", "volume", "rm", names_mod.claim_name(which),
                              timeout=CLAIM_RM_SEC)
    if verdicts.refused:
        # Everything of this house's is done; what another house holds was left.
        raise CleanupError(
            disclosure.claimed_elsewhere(verdicts.refused[0])
            + " Nothing of it was stopped or removed.")
