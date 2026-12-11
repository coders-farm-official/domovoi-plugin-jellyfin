"""JellyfinWatchdog — the convergence loop.

Every tick runs the full pass from server.py: reconcile docker toward
settings + desired_state (create / start / recreate-on-drift / stop),
then probe the live server and refresh the observed row (+ NOTIFY when
anything dashboard-visible changed).

Because the tick re-reads ``sdk.config`` live, container-shape settings
(port, image, media folders) are ``hot``: an edit applies within one
tick via a lossless recreate — no core restart.

The tick is also the durability half of the plugin's state: voice and
dashboard actions only nudge ``desired_state`` and fire a background
refresh; if that task dies (or the core restarts mid-action), the next
tick converges anyway. requires_online stays False — docker, the row,
and the LAN probe are all local. Cold image pulls need the network: they
are held to the household's internet answer (provision.create_container),
and a refused or failed pull lands on the row as an error and retries next
tick. A fresh install creates nothing until an admin sets the server up.
"""

from __future__ import annotations

import logging

from domovoi.sdk import PluginSDK, Worker

from domovoi_plugin_jellyfin import server

log = logging.getLogger(__name__)


class JellyfinWatchdog(Worker):
    name = "jellyfin_watchdog"
    enabled_setting = "watchdog_enabled"
    interval_setting = "watchdog_interval_sec"
    stub_suppressed = True          # deterministic test runs drive tick() directly
    requires_online = False

    def __init__(self, sdk: PluginSDK) -> None:
        self.sdk = sdk

    async def tick(self) -> None:
        await server.refresh(self.sdk)
