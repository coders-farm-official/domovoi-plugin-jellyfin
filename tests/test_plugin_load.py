"""Full loader round-trip: the REAL PluginLoader imports the package,
runs register(), executes every contract check (manifest/code drift,
corpus collisions against the core registry + the radio plugin's
declared phrases), and tears down cleanly on unload — proving
install-worthiness the way the dashboard install will exercise it."""

from __future__ import annotations

from pathlib import Path

import pytest

from domovoi import bootstrap
from domovoi.handlers import HANDLER_BY_NAME
from domovoi.plugins_runtime.loader import LOADER
from domovoi.plugins_runtime.manifest import parse_manifest_dir
from domovoi.plugins_runtime.workers import WORKERS

from tests.conftest import requires_db

pytestmark = [pytest.mark.asyncio, requires_db]

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

# The bundled radio plugin's declared corpus — prove we coexist with it.
FOREIGN = [
    ("play 97.5 fm", "radio"),
    ("tune to the news station", "radio"),
]


async def test_load_register_contracts_unload() -> None:
    bootstrap.register_nvidia_dlls()
    manifest = parse_manifest_dir(PLUGIN_ROOT)

    lp = await LOADER.load_plugin(
        slug="jellyfin",
        install_dir=PLUGIN_ROOT,
        manifest=manifest,
        foreign_corpus=FOREIGN,
        update_registry_status=False,
    )
    try:
        # Voice plane live, at the declared band.
        handler = HANDLER_BY_NAME.get("jellyfin")
        assert handler is not None and handler.plugin_slug == "jellyfin"
        assert handler.priority_band == 285

        # Worker + startup hook registered under the owner with the
        # declared kinds (hooks live in their own registry slot).
        assert WORKERS.worker_names("jellyfin") == {"jellyfin_watchdog": "poll"}
        assert WORKERS.hook_names("jellyfin") == ["jellyfin_provision"]

        # Config contribution live on the SDK facade.
        assert lp.sdk.config is not None
        assert lp.sdk.config.http_port == 8096
        assert lp.sdk.config.container_name == "domovoi-jellyfin"

        # The core's container guard (SDK 1.5) is told about the server.
        assert set(lp.context.containers) == {"server"}
    finally:
        await LOADER.unload_plugin("jellyfin")

    # Clean teardown: nothing of ours survives.
    assert "jellyfin" not in HANDLER_BY_NAME
    assert WORKERS.worker_names("jellyfin") == {}
    assert WORKERS.hook_names("jellyfin") == []
