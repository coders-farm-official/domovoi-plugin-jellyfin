"""Manifest + layout contract: the same parse the install pipeline runs,
plus the declarations the rest of the suite (and core.py) depends on."""

from __future__ import annotations

from pathlib import Path

from domovoi.plugins_runtime.manifest import parse_manifest_dir

from tests.conftest import PLUGIN_VERSION

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

# Routes the core dashboard owns (domovoi/web/static/index.html,
# window.DomovoiCore.pages). The app resolves these BEFORE any
# manifest-declared plugin page, so a plugin page on one of them can
# never render — which is exactly how this plugin shipped (F-P002).
# Core-side detection at install is a separate item (web PLG-07);
# until then this suite is the guard.
CORE_DASHBOARD_ROUTES = frozenset({
    "chat", "music", "podcasts", "audiobooks", "videos", "news", "people",
    "satellites", "calendar", "files", "plugins", "settings", "manual",
})


def test_manifest_parses_and_declares_the_contract():
    m = parse_manifest_dir(PLUGIN_ROOT)

    assert m.slug == "jellyfin"
    assert m.version == PLUGIN_VERSION
    assert m.publisher == "Coders Farm"
    assert m.license == "MIT"

    assert m.entry_core == "domovoi_plugin_jellyfin.core"
    assert m.entry_web == "domovoi_plugin_jellyfin.web"

    # One handler in the anchored-media range, before library's
    # `^is (.+?)$` at 310, fully offline.
    (handler,) = m.handlers
    assert handler.name == "jellyfin"
    assert handler.band == 285
    assert handler.requires_network == "no"
    # Only the status question is offered as something to say: starting and
    # stopping are admin-only on the Jellyfin tab (R7-JELLYFIN-2).
    assert "is the video server running" in handler.corpus
    assert not [u for u in handler.corpus if u.startswith(("start", "stop"))]

    # Watchdog poll worker + provision startup hook.
    kinds = {w.name: w.kind for w in m.workers}
    assert kinds == {
        "jellyfin_watchdog": "poll",
        "jellyfin_provision": "startup",
    }

    # Realtime channel is namespaced and maps to the declared snapshot.
    (rt,) = m.realtime
    assert rt.notify_channel == "plugin_jellyfin_server_changed"
    assert rt.realtime_channel == "jellyfin.server"
    assert rt.snapshot == "snapshot_server"

    # The Jellyfin page, on its own route (see CORE_DASHBOARD_ROUTES).
    (page,) = m.web_pages
    assert page.route == "jellyfin"
    assert page.page == "JellyfinPage"
    assert page.nav_label == "Jellyfin"

    # Honesty contract: docker + container + mounts are all disclosed.
    assert m.permissions.get("network") is True
    assert m.permissions.get("subprocess") is True
    assert m.permissions.get("filesystem_outside_data") is True
    assert len(m.warnings) >= 3


def test_page_route_does_not_collide_with_a_core_route():
    """F-P002 regression: the plugin page must live on a route the
    core dashboard does not own, or the core page wins and the plugin
    page is unreachable from any URL."""
    m = parse_manifest_dir(PLUGIN_ROOT)
    for page in m.web_pages:
        assert page.route not in CORE_DASHBOARD_ROUTES, (
            f"page {page.page!r} is declared on core route {page.route!r}"
        )
    # The page script the manifest names is the file that registers
    # the page under that name.
    (script,) = m.web_scripts
    src = (PLUGIN_ROOT / script).read_text(encoding="utf-8")
    assert "window.DomovoiPlugins.jellyfin.pages" in src
    for page in m.web_pages:
        assert f"{{ {page.page} }}" in src, page.page


def test_no_python_requirements_means_no_lockfile_needed():
    m = parse_manifest_dir(PLUGIN_ROOT)
    assert m.python_requirements == ()
    tools = {t.tool: t.required for t in m.system_requirements}
    assert tools == {"docker": True}
