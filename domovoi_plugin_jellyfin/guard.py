"""What the core's container guard expects of the Jellyfin container
(Domovoi SDK 1.5, ``[[containers]]`` id ``server``).

The guard (the core's docs/CONTAINER_GUARD.md) calls :func:`expectation`
once per check: cheap, no docker. It reports the container as the plugin
LAST CREATED it — the name and image on the state row, which reconcile
writes after a successful create — so a household changing the image in
settings is never read as a swapped image before the watchdog recreates
the container. While a reconcile runs, or until the first one after a
start has finished, or while the settings and the row disagree (a
recreate is due), the container is "busy" and the guard waits.

* manage_server off: the household runs Jellyfin itself; not watched.
* desired_state stopped (an admin's stop on the Jellyfin tab): stopped on purpose;
  if it runs, it must run the image the plugin created it with.
* a fresh install waiting for an admin to set the server up creates no
  container (R7-JELLYFIN-1): "unmanaged" until then, so it is not read as
  missing and a leftover container isn't judged; likewise a container
  under the configured name that isn't the plugin's.
* a container-name setting that isn't a valid name, or names one of the
  core's own containers, is never reported as Jellyfin's (R7-JELLYFIN-8):
  the plugin runs nothing under it.
"""

from __future__ import annotations

from typing import Any

from domovoi.sdk import PluginSDK

from domovoi_plugin_jellyfin import disclosure, names, provision, server

CONTAINER_ID = "server"


async def expectation(sdk: PluginSDK) -> Any:
    from domovoi.sdk import ContainerExpectation  # SDK 1.5

    cfg = sdk.config
    if server.uninstalling():
        # The uninstall hook is removing the container (uninstall.py).
        return ContainerExpectation.unmanaged("Jellyfin is being uninstalled")
    if not cfg.manage_server:
        return ContainerExpectation.unmanaged("Jellyfin runs elsewhere (manage the server is off)")
    setting = str(cfg.container_name)
    problem = provision.container_name_problem(setting)
    if problem:
        return ContainerExpectation.unmanaged(problem)
    try:
        # This house's name for it (SDK 1.27, names.py).
        wanted_name = names.container_name(setting)
    except names.NotSettled:
        return ContainerExpectation.unmanaged(
            "Jellyfin waits until this house's container name is settled")
    row = await server.read_row(sdk)
    wanted_image = server.effective_image(cfg, row)
    if row is None or not server.converged_once():
        return ContainerExpectation(
            name=wanted_name, image=wanted_image, busy=True, pulling=wanted_image,
            reason="the Jellyfin server is starting with the core",
        )
    name = row.get("container_name") or wanted_name
    if name != wanted_name and names.supported() and not names.owned(name, {}):
        # A bare name this house declined (SDK 1.27, names.py), recorded before
        # its own server was first made: that container is another house's.
        name = wanted_name
    image = row.get("image_tag") or wanted_image
    if not server.may_create(row):
        # Waiting for an admin to set the server up: the plugin runs
        # nothing yet, and a leftover container is left alone.
        return ContainerExpectation.unmanaged("waiting for an admin to set the server up")
    if row.get("last_error") == disclosure.FOREIGN_CONTAINER:
        return ContainerExpectation.unmanaged("a container with this name isn't Domovoi's")
    if disclosure.is_claimed_elsewhere(row.get("last_error")):
        return ContainerExpectation.unmanaged("the container with this name is another house's")
    stopped = row.get("desired_state") == "stopped"
    busy = server.reconciling() or (
        not stopped and (name != wanted_name or image != wanted_image)
    )
    return ContainerExpectation(
        name=name,
        image=image,
        state="stopped" if stopped else "running",
        busy=busy,
        reason="the Jellyfin container is being created or recreated" if busy else None,
        # The image it is moving to: past 30 minutes the guard keeps
        # waiting while that one is still being pulled.
        pulling=wanted_image if busy else None,
    )
