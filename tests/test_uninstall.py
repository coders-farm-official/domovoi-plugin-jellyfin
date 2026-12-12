"""The uninstall hook (Domovoi SDK 1.22, ``ctx.on_uninstall``; uninstall.py).

Docker is faked throughout (``provision._run_docker`` records the calls):
no container, volume or network on this machine is touched. Only the
container labelled ``org.domovoi.plugin=jellyfin`` is ever acted on, and a
media folder never appears in a docker call."""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path

import pytest
from sqlalchemy import text

from domovoi import bootstrap
from domovoi.db.session import engine
from domovoi.plugins_runtime import loader as core_loader
from domovoi.plugins_runtime.manifest import parse_manifest_dir
from domovoi.plugins_runtime.workers import WORKERS

from domovoi_plugin_jellyfin import core, provision, server, uninstall

from tests.conftest import make_settings, requires_db

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
LOADER = core_loader.LOADER
# The hook is SDK 1.22 (Domovoi 1.5.0) and additive: on an older core the
# tests that drive it through the core's loader have nothing to drive, and
# the plugin uninstalls as before (test_register_needs_no_hook_on_an_older_core).
HOOK_CORE = hasattr(core_loader, "CleanupContext")
needs_hook_core = pytest.mark.skipif(
    not HOOK_CORE, reason="core before SDK 1.22: no uninstall hook")
LABEL_FILTER = "label=org.domovoi.plugin=jellyfin"
# The real runner, taken before the conftest's guard replaces it per test.
_REAL_RUN_DOCKER = provision._run_docker


@pytest.fixture(autouse=True)
def _live_again():
    """The flag is process-wide: every test starts and ends with a live plugin."""
    server.end_uninstall()
    yield
    server.end_uninstall()


PLUGIN = {"org.domovoi.plugin": "jellyfin"}


def _inspect(*containers: tuple[str, list[tuple[str, str, str]]],
             labels: dict[str, str] | None = None) -> str:
    """``docker inspect`` JSON: (name, [(type, name-or-source, destination)])."""
    return json.dumps([
        {"Name": "/" + name, "Config": {"Labels": dict(PLUGIN if labels is None else labels)},
         "Mounts": [
            {"Type": t, "Name": n if t == "volume" else "", "Source": n, "Destination": d}
            for t, n, d in mounts]}
        for name, mounts in containers
    ])


class FakeDocker:
    """Stands in for provision._run_docker: records the args, answers from
    ``answers`` (first matching prefix wins), never runs docker."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.timeouts: list[float] = []
        self.answers: dict[tuple[str, ...], tuple[int, str, str]] = {}
        self.raise_on: tuple[str, ...] | None = None
        self.exc: BaseException | None = None

    async def __call__(self, *args: str, timeout: float = 60.0):
        self.calls.append(args)
        self.timeouts.append(timeout)
        if self.raise_on is not None and args[: len(self.raise_on)] == self.raise_on:
            raise self.exc  # type: ignore[misc]
        for prefix, answer in self.answers.items():
            if args[: len(prefix)] == prefix:
                return answer
        return 0, "", ""

    def firsts(self) -> list[str]:
        return [" ".join(a[:2]) for a in self.calls]


@pytest.fixture
def docker(monkeypatch):
    fake = FakeDocker()
    monkeypatch.setattr(provision, "_run_docker", fake)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    return fake


MEDIA = "/srv/media/films"


def _ours_running(docker: FakeDocker) -> None:
    docker.answers[("ps",)] = (0, "domovoi-jellyfin\n", "")
    docker.answers[("inspect",)] = (0, _inspect(("domovoi-jellyfin", [
        ("volume", "domovoi-jellyfin-config", "/config"),
        ("volume", "domovoi-jellyfin-cache", "/cache"),
        ("bind", MEDIA, "/media/films"),
        ("volume", "someone-elses-volume", "/extra"),
    ])), "")
    docker.answers[("network", "ls")] = (0, "domovoi-jellyfin-net\n", "")
    docker.answers[("network", "inspect")] = (0, json.dumps(
        [{"Name": "domovoi-jellyfin-net", "Labels": PLUGIN}]), "")


def _ran() -> dict:
    """A core that asks (R7F-PLUGRUN-1) is told this plugin's code ran here
    before, as it had on a real house: a cleanup-only load is never a
    plugin's first run."""
    params = inspect.signature(LOADER.uninstall_cleanup).parameters
    return {"has_run": True} if "has_run" in params else {}


@pytest.fixture
def upgraded_house():
    """On a core with per-house Docker names (SDK 1.27): a house that adopted
    its container under the bare name on its upgrade (names.py), the way
    the owner's house does. Nothing on an older core."""
    try:
        from domovoi import docker_names
    except ImportError:
        yield
        return
    from domovoi_plugin_jellyfin import names

    docker_names.set_for_tests(
        "1a2b3c4d-0000-4000-8000-000000000000",
        {(docker_names.plugin_owner("jellyfin"), names.GROUP):
         (True, tuple(names.bases("domovoi-jellyfin")))})
    yield
    docker_names.reset_for_tests()


def _claimed(docker: FakeDocker) -> None:
    """The adopted set's claim volume in Docker is this house's (names.claim)."""
    docker.answers[("volume", "inspect")] = (
        0, json.dumps({"org.domovoi.house": "1a2b3c4d"}), "")


def _acting(docker: FakeDocker) -> list[str]:
    """The calls that act (on SDK 1.27 the plugin first looks at the
    container under the bare name, names.py, and at its claim volume)."""
    return [f for f in docker.firsts()
            if not f.startswith(("inspect --type", "volume inspect", "network inspect"))]


def _never_media(docker: FakeDocker) -> None:
    for args in docker.calls:
        assert not any(MEDIA in a for a in args), args


# ─── keep / purge ─────────────────────────────────────────────────────────

async def test_keep_stops_and_removes_only_the_labelled_container(stub_sdk, docker):
    _ours_running(docker)
    await uninstall.run(stub_sdk, "keep")
    ps, look, stop, rm = docker.calls
    assert ps[:2] == ("ps", "-a") and LABEL_FILTER in ps
    assert look == ("inspect", "--type", "container", "domovoi-jellyfin")
    assert stop == ("stop", "--time", "10", "domovoi-jellyfin")
    assert rm == ("rm", "domovoi-jellyfin")
    assert not any(c[0] in ("volume", "network") for c in docker.calls)
    _never_media(docker)


async def test_purge_also_deletes_its_volumes_and_network(stub_sdk, docker):
    _ours_running(docker)
    await uninstall.run(stub_sdk, "purge")
    assert docker.firsts() == ["ps -a", "inspect --type", "stop --time", "rm domovoi-jellyfin",
                               "volume rm", "network ls", "network inspect", "network rm"]
    vol_rm = docker.calls[4]
    # Only what the container had at /config and /cache, in one call.
    assert vol_rm == ("volume", "rm", "domovoi-jellyfin-config", "domovoi-jellyfin-cache")
    net_ls = docker.calls[5]
    assert LABEL_FILTER in net_ls
    assert docker.calls[7] == ("network", "rm", "domovoi-jellyfin-net")
    _never_media(docker)


async def test_nothing_labelled_means_nothing_touched(stub_sdk, docker):
    # A household's own container under the same name has no label: docker
    # ps with the label filter doesn't list it.
    await uninstall.run(stub_sdk, "keep")
    assert docker.firsts() == ["ps -a"]


async def test_a_core_container_is_never_touched_even_if_labelled(stub_sdk, docker):
    docker.answers[("ps",)] = (0, "domovoi-postgres\ndomovoi-jellyfin\n", "")
    docker.answers[("inspect",)] = (0, _inspect(("domovoi-jellyfin", [])), "")
    await uninstall.run(stub_sdk, "keep")
    assert ("stop", "--time", "10", "domovoi-jellyfin") in docker.calls
    assert not any("domovoi-postgres" in c for args in docker.calls[1:] for c in args)


@requires_db
async def test_purge_after_the_container_was_removed_by_hand(live_sdk, docker):
    """The volumes of the container the row recorded creating, if there."""
    await server.ensure_row(live_sdk)
    async with engine.begin() as conn:
        await conn.execute(text(
            "UPDATE plugin_jellyfin.jellyfin_server SET container_name = 'domovoi-jellyfin', "
            "mounts_signature = 'image=x|label=org.domovoi.plugin' WHERE id = 1"))
    docker.answers[("volume", "ls")] = (0, "domovoi-jellyfin-config\nother\n", "")
    docker.answers[("volume", "inspect")] = (0, json.dumps(
        [{"Name": "domovoi-jellyfin-config", "Labels": PLUGIN}]), "")
    await uninstall.run(live_sdk, "purge")
    assert ("volume", "rm", "domovoi-jellyfin-config") in docker.calls
    assert not any(c[:1] in (("stop",), ("rm",)) for c in docker.calls)


@requires_db
async def test_purge_never_guesses_volumes_from_an_unlabelled_record(live_sdk, docker):
    await server.ensure_row(live_sdk)
    async with engine.begin() as conn:
        await conn.execute(text(
            "UPDATE plugin_jellyfin.jellyfin_server SET container_name = 'jellyfin', "
            "mounts_signature = 'image=x|port=8096' WHERE id = 1"))
    docker.answers[("volume", "ls")] = (0, "jellyfin-config\njellyfin-cache\n", "")
    await uninstall.run(live_sdk, "purge")
    assert not any(c[:2] == ("volume", "rm") for c in docker.calls)


def test_the_docker_calls_fit_the_core_budget():
    u = uninstall
    claim_look = 20.0       # names.claim: a volume inspect (10 s) for the current set and an old one
    worst = (u.SETTLE_SEC + 5 + 5 + claim_look + u.LIST_SEC + u.INSPECT_SEC + u.STOP_SEC
             + u.RM_SEC + u.VOLUME_RM_SEC + u.LIST_SEC + u.LIST_SEC + u.NETWORK_RM_SEC
             + u.CLAIM_RM_SEC)
    assert worst < 180
    assert u.STOP_SEC > u.STOP_GRACE_SEC + 15


# ─── docker failures ──────────────────────────────────────────────────────

async def test_docker_not_running_is_a_plain_failure(stub_sdk, docker):
    docker.answers[("ps",)] = (
        1, "", ("error during connect: Get http://%2F%2F.%2Fpipe%2FdockerDesktopLinuxEngine: "
                "open //./pipe/dockerDesktopLinuxEngine: The system cannot find the file\n"))
    with pytest.raises(uninstall.CleanupError, match="Docker isn't running or can't be reached"):
        await uninstall.run(stub_sdk, "purge")
    assert len(docker.calls) == 1


async def test_a_docker_timeout_is_a_plain_failure(stub_sdk, docker):
    _ours_running(docker)
    docker.raise_on = ("stop",)
    docker.exc = asyncio.TimeoutError()
    with pytest.raises(uninstall.CleanupError, match="docker stop did not finish within 30 seconds"):
        await uninstall.run(stub_sdk, "keep")


async def test_a_failed_volume_rm_is_reported_without_paths(stub_sdk, docker):
    _ours_running(docker)
    docker.answers[("volume", "rm")] = (
        1, "", "Error response from daemon: remove /home/alex/x: volume is in use\n")
    with pytest.raises(uninstall.CleanupError, match="docker volume rm failed") as e:
        await uninstall.run(stub_sdk, "purge")
    assert "/home/alex" not in str(e.value)


async def test_no_docker_cli_fails_for_a_managed_server(stub_sdk, docker, monkeypatch):
    monkeypatch.setattr(provision, "docker_available", lambda: False)
    with pytest.raises(uninstall.CleanupError, match="docker command was not found"):
        await uninstall.run(stub_sdk, "keep")
    assert docker.calls == []


async def test_no_docker_cli_and_an_external_server_is_nothing_to_do(stub_sdk, docker, monkeypatch):
    monkeypatch.setattr(provision, "docker_available", lambda: False)
    stub_sdk.config = make_settings(manage_server=False)
    await uninstall.run(stub_sdk, "purge")
    assert docker.calls == []


async def test_the_real_runner_kills_docker_when_cancelled(monkeypatch):
    killed: list[bool] = []

    class _Proc:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(3600)

        def kill(self):
            killed.append(True)

        async def wait(self):
            return -9

    async def fake_exec(*args, **kwargs):
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    task = asyncio.ensure_future(_REAL_RUN_DOCKER("run", "-d", timeout=3600))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert killed == [True]


# ─── nothing brings the container back ────────────────────────────────────

async def test_no_reconcile_runs_once_uninstall_began(monkeypatch):
    ran: list[bool] = []

    async def fake_reconcile(sdk):
        ran.append(True)
        return "created"

    monkeypatch.setattr(server, "_reconcile", fake_reconcile)
    server.begin_uninstall()
    assert await server.reconcile(object()) == "uninstalling"
    assert await server.refresh(object()) is None
    server.refresh_soon(object(), reason="api_start")
    assert not server._BACKGROUND
    assert ran == []


async def test_settle_cancels_a_background_refresh(stub_sdk, docker, monkeypatch):
    started = asyncio.Event()

    async def slow_refresh(sdk):
        started.set()
        await asyncio.sleep(3600)       # a cold pull that takes minutes

    monkeypatch.setattr(server, "refresh", slow_refresh)
    server.refresh_soon(stub_sdk, reason="api_start")
    (task,) = server._BACKGROUND
    await started.wait()

    await uninstall.run(stub_sdk, "keep")

    assert task.cancelled()
    assert docker.firsts() == ["ps -a"]


async def test_settle_waits_for_then_cancels_a_running_reconcile(stub_sdk, docker, monkeypatch):
    inside = asyncio.Event()
    finished: list[str] = []

    async def stuck_reconcile(sdk):
        inside.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            finished.append("cancelled")
            raise
        return "created"

    monkeypatch.setattr(server, "_reconcile", stuck_reconcile)
    monkeypatch.setattr(uninstall, "SETTLE_SEC", 0.2)
    holder = asyncio.ensure_future(server.reconcile(stub_sdk))
    await inside.wait()

    await uninstall.run(stub_sdk, "keep")

    assert finished == ["cancelled"] and holder.cancelled()
    assert not server.reconciling()


@requires_db
async def test_a_pass_already_running_never_creates_the_container(live_sdk, monkeypatch):
    """The flag is read again just before the step that creates or starts it."""
    await server.ensure_row(live_sdk)
    async with engine.begin() as conn:
        await conn.execute(text(
            "UPDATE plugin_jellyfin.jellyfin_server SET setup_requested = TRUE, "
            "desired_state = 'running' WHERE id = 1"))
    ensured: list[bool] = []

    async def none(*a, **k):
        return None

    async def engine_info():
        server.begin_uninstall()        # the hook starts right here
        return ("28.0.0", "linux", "Docker Engine - Community")

    async def fake_ensure(**kw):
        ensured.append(True)
        return "created", "sig"

    monkeypatch.setattr(provision, "docker_available", lambda: True)
    monkeypatch.setattr(provision, "container_state", none)
    monkeypatch.setattr(provision, "engine_info", engine_info)
    monkeypatch.setattr(provision, "ensure_container", fake_ensure)

    assert await server.reconcile(live_sdk) == "uninstalling"
    assert ensured == []


async def test_the_guard_stops_expecting_the_container(stub_sdk):
    from domovoi.sdk.containers import UNMANAGED

    from domovoi_plugin_jellyfin import guard

    server.begin_uninstall()
    exp = await guard.expectation(stub_sdk)
    assert exp.state == UNMANAGED and "uninstalled" in (exp.reason or "")


# ─── register(): live and cleanup-only ────────────────────────────────────

@needs_hook_core
async def test_cleanup_only_register_registers_the_hook_and_nothing_else(tmp_path):
    from domovoi.plugins_runtime.config_bridge import PLUGIN_CONFIG
    from domovoi.sdk.facade import build_sdk

    sdk = build_sdk("jellyfin", version="1.1.2", data_dir=tmp_path / "data")
    ctx = core_loader.CleanupContext("jellyfin", sdk)
    server.begin_uninstall()
    try:
        core.register(ctx)              # the conftest guard fails any docker call
        assert len(ctx.uninstall_callbacks) == 1
        assert ctx.handlers == [] and ctx.workers == [] and ctx.routers == []
        assert ctx.containers == {}
        assert WORKERS.hook_names("jellyfin") == [] and WORKERS.worker_names("jellyfin") == {}
        assert ctx.sdk.config is not None
        assert server.uninstalling()    # a cleanup load never re-arms
    finally:
        sdk.teardown()
        PLUGIN_CONFIG.unregister("jellyfin")


@needs_hook_core
@requires_db
async def test_disabled_plugin_cleanup_through_the_core(docker, upgraded_house):
    bootstrap.register_nvidia_dlls()
    _ours_running(docker)
    _claimed(docker)
    result = await LOADER.uninstall_cleanup(
        "jellyfin", "purge", declared=True, install_dir=PLUGIN_ROOT, **_ran())
    assert result is not None and result.ok, result
    assert "volume rm" in docker.firsts()
    assert "jellyfin" not in LOADER.loaded


@needs_hook_core
@requires_db
async def test_enabled_plugin_cleanup_through_the_core(docker, upgraded_house):
    bootstrap.register_nvidia_dlls()
    manifest = parse_manifest_dir(PLUGIN_ROOT)
    server.begin_uninstall()                       # left over from an earlier uninstall
    await LOADER.load_plugin(slug="jellyfin", install_dir=PLUGIN_ROOT, manifest=manifest,
                             update_registry_status=False)
    assert not server.uninstalling()               # a live register() is live
    _ours_running(docker)
    _claimed(docker)
    result = await LOADER.uninstall_cleanup(
        "jellyfin", "keep", declared=True, install_dir=PLUGIN_ROOT, **_ran())
    assert result is not None and result.ok, result
    # A keep leaves the volumes, so the claim stays with them.
    assert _acting(docker) == ["ps -a", "stop --time", "rm domovoi-jellyfin"]
    assert ("volume", "rm", "domovoi-jellyfin-claim") not in docker.calls
    assert "jellyfin" not in LOADER.loaded
    assert WORKERS.worker_names("jellyfin") == {}


@needs_hook_core
@requires_db
async def test_a_docker_failure_reaches_the_admin(docker, upgraded_house):
    bootstrap.register_nvidia_dlls()
    _claimed(docker)
    docker.answers[("ps",)] = (1, "", "Cannot connect to the Docker daemon. Is the docker daemon running?\n")
    result = await LOADER.uninstall_cleanup(
        "jellyfin", "keep", declared=True, install_dir=PLUGIN_ROOT, **_ran())
    assert result is not None and not result.ok
    assert "Docker isn't running or can't be reached" in result.error


# ─── the manifest ─────────────────────────────────────────────────────────

@needs_hook_core
def test_the_manifest_declares_the_hook_and_its_lines():
    from domovoi.plugins_runtime.manifest import uninstall_line_problem

    m = parse_manifest_dir(PLUGIN_ROOT)
    assert m.uninstall is not None and m.uninstall.hook is True
    for line in (m.uninstall.keep, m.uninstall.purge):
        assert line and uninstall_line_problem(line) is None
        assert "media folders are not touched" in line
    assert "stay" in m.uninstall.keep
    assert "deletes" in m.uninstall.purge
    # Additive: the released bound stays, so older cores still install it.
    assert m.domovoi_api == ">=1.3,<2.0"
    assert m.containers                          # so the core gives it 180 s


def test_the_manifest_loads_on_any_core_and_keeps_its_released_bound():
    """Additive: the [uninstall] table rides along; a core before SDK 1.22
    parses the manifest and ignores the table (the compat tests load it on
    1.4.0, main and next)."""
    import tomllib

    raw = tomllib.loads((PLUGIN_ROOT / "domovoi-plugin.toml").read_text(encoding="utf-8"))
    assert raw["plugin"]["domovoi_api"] == ">=1.3,<2.0"
    table = raw["uninstall"]
    assert set(table) == {"hook", "keep", "purge"} and table["hook"] is True
    for key in ("keep", "purge"):
        line = table[key]
        assert 0 < len(line) <= 240 and "\n" not in line and "<" not in line
    assert parse_manifest_dir(PLUGIN_ROOT).slug == "jellyfin"     # this core takes it


class _OldCoreCtx:
    """The ctx a core before SDK 1.22 hands register(): no on_uninstall and
    no cleanup_only. Every other call is recorded and does nothing."""

    def __init__(self, sdk, settings) -> None:
        self.sdk = sdk
        self._settings = settings
        self.calls: list[str] = []

    def add_config(self, model, fields) -> None:
        self.calls.append("add_config")
        self.sdk.config = self._settings

    def __getattr__(self, name: str):
        if name in ("on_uninstall", "cleanup_only"):
            raise AttributeError(name)
        if name.startswith(("add_", "on_")):
            return lambda *a, **k: self.calls.append(name)
        raise AttributeError(name)


async def test_register_needs_no_hook_on_an_older_core(stub_sdk, monkeypatch):
    """register() works on a ctx without on_uninstall (any core before 1.22):
    the full plugin registers, nothing about the hook is required."""
    async def no_docker(*a, **k):
        raise AssertionError("register() ran docker")

    monkeypatch.setattr(provision, "_run_docker", no_docker)
    server.begin_uninstall()
    ctx = _OldCoreCtx(stub_sdk, stub_sdk.config)
    assert not hasattr(ctx, "on_uninstall")
    core.register(ctx)
    for call in ("add_config", "add_handler", "add_worker", "add_startup_hook", "add_router"):
        assert call in ctx.calls, ctx.calls
    assert not server.uninstalling()        # a live load converges again
