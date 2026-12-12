"""This house's Docker names for the Jellyfin container (names.py; Domovoi
SDK 1.27).

* An older core: the setting's name, and the container's shape (its
  ``docker run`` and its signature) exactly as before.
* Upgrade: the house's container under the bare name is adopted as it is:
  same name, no label added, the same signature, so it is not recreated.
* A second house on the same machine leaves the first one's container
  alone: its own suffixed, labelled names, and its uninstall removes only
  its own container, volumes and network (before 1.6.0 it removed every
  container carrying the plugin's label).
* Unsettled (identity unknown, Docker not answering): nothing is decided,
  created, stopped or removed.

The context stands in for the core's ``PluginContext`` (its SDK 1.27 calls,
with the core's rules: the first decision stands, an object labelled for
another house is never owned); the shape check keeps it in step with the
real one.
"""

from __future__ import annotations

import inspect
import json
from typing import Any

import pytest

from domovoi_plugin_jellyfin import names, provision, server, uninstall
from tests.conftest import make_settings, requires_db

docker_names = pytest.importorskip(
    "domovoi.docker_names", reason="per-house Docker names need Domovoi SDK 1.27")

SFX = "1a2b3c4d"
OTHER = "9f8e7d6c"
BARE = "domovoi-jellyfin"
HOME = {"org.domovoi.home": "0123456789ab",
        "org.domovoi.home-dir": "/home/h/.domovoi"}
PLUGIN_LABEL = {provision.OWNER_LABEL: provision.OWNER_VALUE}


class FakeCtx:
    """The core's SDK 1.27 ``ctx`` calls, decisions kept in memory."""

    def __init__(self, suffix: str | None = SFX) -> None:
        self.suffix = suffix
        self.decisions: dict[str, tuple[bool, tuple[str, ...]]] = {}
        self.adopt_calls: list[tuple[tuple[str, ...], bool, str | None]] = []

    def _require(self) -> str:
        if self.suffix is None:
            raise docker_names.IdentityUnknown("the house's identity isn't known yet")
        return self.suffix

    def _adopted(self) -> set[str]:
        return {b for ok, bases in self.decisions.values() if ok for b in bases}

    def docker_name(self, base: str) -> str:
        sfx = self._require()
        return base if base in self._adopted() else f"{base}-{sfx}"

    def docker_labels(self) -> dict[str, str]:
        # The core adds the home stamp once it knows it (wf/160).
        return {docker_names.HOUSE_LABEL: self._require(), **HOME}

    def docker_volume_labels(self) -> dict[str, str]:
        return {docker_names.HOUSE_LABEL: self._require()}

    @property
    def house_suffix(self) -> str | None:
        return self.suffix

    async def adopt_legacy(self, bases, ours, *, group=None) -> bool:
        self.adopt_calls.append((tuple(bases), bool(ours), group))
        self._require()
        g = group or bases[0]
        self.decisions.setdefault(g, (bool(ours), tuple(bases)))
        return self.decisions[g][0]

    def legacy_decision(self, group: str) -> bool | None:
        if self.suffix is None:
            return None
        d = self.decisions.get(group)
        return None if d is None else d[0]

    def docker_owned(self, name: str, labels: dict[str, str] | None = None) -> bool:
        if self.suffix is None:
            return False
        house = (labels or {}).get(docker_names.HOUSE_LABEL)
        if house:
            return house == self.suffix
        return name in self._adopted()


class OldCoreCtx:
    """A core before SDK 1.27: none of the calls."""


@pytest.fixture(autouse=True)
def _unbound():
    names.bind(None)
    yield
    names.bind(None)
    server.end_uninstall()          # uninstall.run() leaves the plugin "going"


def test_the_fake_context_matches_the_core():
    from domovoi.plugins_runtime.loader import PluginContext

    for name in ("docker_name", "docker_labels", "adopt_legacy", "legacy_decision",
                 "docker_owned"):
        real = inspect.signature(getattr(PluginContext, name))
        fake = inspect.signature(getattr(FakeCtx, name))
        assert list(real.parameters) == list(fake.parameters), name
    assert isinstance(inspect.getattr_static(PluginContext, "house_suffix"), property)


# ─── Docker, faked ─────────────────────────────────────────────────────────

def _container(*, labels: dict[str, str] | None = None, port: str = "8096",
               host_ip: str = "127.0.0.1", image: str = provision.PINNED_IMAGE,
               media: tuple[tuple[str, str], ...] = ()) -> dict[str, Any]:
    return {
        "labels": dict(PLUGIN_LABEL if labels is None else labels),
        "ports": {"8096/tcp": [{"HostIp": host_ip, "HostPort": port}]},
        "image": image,
        "mounts": [{"Type": "volume", "Name": f"{BARE}-config", "Destination": "/config"}]
        + [{"Type": "bind", "Source": s, "Destination": d} for s, d in media],
    }


def _ls(*items: tuple[str, dict[str, str]]) -> str:
    return "".join(f"{n}|{','.join(f'{k}={v}' for k, v in lab.items())}\n" for n, lab in items)


class Docker:
    """Stands in for provision._run_docker: answers from ``containers``
    (name -> the names.py inspect answer; ``state`` for the state look),
    records every call, runs nothing."""

    def __init__(self, containers: dict[str, dict[str, Any]] | None = None, *,
                 ps: str = "", volumes: str = "", networks: str = "",
                 down: bool = False, claims: dict[str, dict[str, str]] | None = None) -> None:
        # Volumes that exist (name -> labels): the claim volume among them.
        self.vols: dict[str, dict[str, str]] = dict(claims or {})
        self.containers = containers or {}
        self.ps, self.volumes, self.networks = ps, volumes, networks
        self.down = down
        self.calls: list[tuple[str, ...]] = []

    async def __call__(self, *args: str, timeout: float = 60.0):
        self.calls.append(args)
        if self.down:
            return 1, "", "Cannot connect to the Docker daemon. Is the docker daemon running?\n"
        if args[:3] == ("inspect", "--type", "container") and "--format" not in args:
            # The uninstall's one look: Docker's full JSON, labels as an object.
            items = []
            for n in args[3:]:
                info = self.containers.get(n)
                if info is None:
                    return 1, "", f"Error: No such container: {n}\n"
                items.append({"Name": "/" + n, "Config": {"Labels": info["labels"]},
                              "Mounts": info["mounts"]})
            return 0, json.dumps(items), ""
        if args[:1] == ("inspect",):
            info = self.containers.get(args[-1])
            if info is None:
                return 1, "", f"Error: No such object: {args[-1]}\n"
            fmt = args[args.index("-f") + 1] if "-f" in args else args[args.index("--format") + 1]
            if "State.Status" in fmt:
                return 0, "running|2026-11-01T10:00:00.000000000Z\n", ""
            if fmt == "{{json .Config.Labels}}":
                return 0, json.dumps(info["labels"]), ""
            return 0, json.dumps(info), ""
        if args[:2] == ("ps", "-a"):
            return 0, "".join(l.partition("|")[0] + "\n" for l in self.ps.splitlines()), ""
        if args[:2] == ("volume", "ls"):
            return 0, self.volumes, ""
        if args[:2] == ("network", "ls"):
            return 0, "".join(l.partition("|")[0] + "\n" for l in self.networks.splitlines()), ""
        if args[:2] == ("network", "inspect") and args[2:] and self.networks:
            known = {l.partition("|")[0]: dict(kv.partition("=")[::2] for kv in l.partition("|")[2].split(",") if kv)
                     for l in self.networks.splitlines()}
            return 0, json.dumps([{"Name": n, "Labels": known[n]} for n in args[2:] if n in known]), ""
        if args[:2] == ("network", "inspect"):
            return 1, "", f"Error: network {args[-1]} not found\n"
        if args[:2] == ("volume", "inspect"):
            vol = self.vols.get(args[-1])
            if vol is None:
                return 1, "", f"Error response from daemon: get {args[-1]}: no such volume\n"
            return 0, (json.dumps(vol) if "--format" in args else "[]"), ""
        if args[:2] == ("volume", "create"):
            # Docker: creating a name that exists succeeds and keeps its labels.
            labels = {a.partition("=")[0]: a.partition("=")[2]
                      for a in args if "=" in a and not a.startswith("-")}
            self.vols.setdefault(args[-1], labels)
            return 0, args[-1] + "\n", ""
        if args[:2] == ("volume", "rm"):
            for v in args[2:]:
                self.vols.pop(v, None)
            return 0, "", ""
        return 0, "", ""

    def acting(self) -> list[tuple[str, ...]]:
        """Calls that create, stop or remove something."""
        verbs = {("run",), ("rm",), ("stop",), ("start",), ("volume", "rm"),
                 ("volume", "create"), ("network", "rm"), ("network", "create")}
        return [c for c in self.calls if c[:1] in verbs or c[:2] in verbs]


class _Sdk:
    def __init__(self, **cfg: Any) -> None:
        self.config = make_settings(**cfg)


def _row(**over: Any) -> dict[str, Any]:
    """This house's record of the container it created (1.1.x)."""
    row = {"container_name": BARE, "http_port": 8096,
           "mounts_signature": provision.signature(
               image=provision.PINNED_IMAGE, http_port=8096, mounts=[], lan=False)}
    row.update(over)
    return row


# ─── an older core ─────────────────────────────────────────────────────────

def test_without_labels_the_shape_is_what_it_was():
    """No house label: the docker run and the signature are the ones before
    1.2.0, so a container under a bare name is never recreated by this."""
    kw = {"image": provision.PINNED_IMAGE, "http_port": 8096,
          "mounts": [("/srv/f", "/media/f")], "lan": True, "memory": "4g"}
    assert provision.signature(**kw) == provision.signature(**kw, labels={})
    assert "house=" not in provision.signature(**kw)
    args = provision.run_args(name=BARE, **kw)
    assert args == provision.run_args(name=BARE, **kw, labels={})
    assert docker_names.HOUSE_LABEL not in " ".join(args)


async def test_an_older_core_keeps_the_setting_name():
    names.bind(OldCoreCtx())
    assert not names.supported()
    assert names.container_name(BARE) == BARE
    assert names.labels(BARE) == {}
    assert names.owned(BARE, {}) is True
    assert await names.ensure(_Sdk(), _row()) == BARE


# ─── upgrade: the house's container is kept as it is ───────────────────────

async def test_the_houses_container_is_adopted_unchanged(monkeypatch):
    ctx = FakeCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container()})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(), _row()) == BARE
    assert ctx.adopt_calls == [(tuple(names.bases(BARE)), True, "jellyfin")]
    assert names.bases(BARE) == [BARE, f"{BARE}-config", f"{BARE}-cache", f"{BARE}-net"]
    assert names.labels(BARE) == {}
    # Nothing of the container's is touched; only the claim is made.
    assert [c[:2] for c in docker.acting()] == [("volume", "create")]
    assert docker.acting()[0][-1] == f"{BARE}-claim"
    assert docker.vols[f"{BARE}-claim"][docker_names.HOUSE_LABEL] == SFX


async def test_a_set_up_house_with_media_is_adopted(monkeypatch):
    """Published on the house network with its media folders, as the record
    of its create says."""
    names.bind(FakeCtx())
    row = _row(mounts_signature=provision.signature(
        image=provision.PINNED_IMAGE, http_port=8096, lan=True,
        mounts=[("/srv/films", "/media/films"), ("/srv/music", "/media/music")]))
    monkeypatch.setattr(provision, "_run_docker", Docker({BARE: _container(
        host_ip="", media=(("/srv/music", "/media/music"), ("/srv/films", "/media/films")))}))
    assert await names.ensure(_Sdk(), row) == BARE


async def test_the_unlabelled_1_1_0_container_is_adopted(monkeypatch):
    names.bind(FakeCtx())
    monkeypatch.setattr(provision, "_run_docker", Docker({BARE: _container(labels={}, image="x")}))
    old_sig = "image=x|port=8096|publish=lan"               # 1.1.0: no label= part
    assert await names.ensure(_Sdk(), _row(mounts_signature=old_sig)) == BARE


@requires_db
async def test_an_upgraded_house_converges_without_recreating(live_sdk, monkeypatch):
    """The whole pass with the real provisioning: a container created before
    the upgrade is "ok" after it (no rm, no run, same signature)."""
    async def no_engine_problem():
        return ("29.2.1", "linux", "Docker Desktop 4.63.0")

    monkeypatch.setattr(provision, "engine_info", no_engine_problem)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    docker = Docker({})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await server.reconcile(live_sdk) == "created"          # before: SDK < 1.27
    sig = (await server.read_row(live_sdk))["mounts_signature"]

    ctx = FakeCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container()})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await server.reconcile(live_sdk) == "ok"
    assert [c[:2] for c in docker.acting()] == [("volume", "create")]    # the claim only
    row = await server.read_row(live_sdk)
    assert row["mounts_signature"] == sig and row["container_name"] == BARE
    assert ctx.legacy_decision("jellyfin") is True


# ─── not this house's: a second house leaves the first one's alone ────────

@pytest.mark.parametrize("why", ["no record", "other port", "other house's label",
                                 "not the plugin's", "nothing there", "other image",
                                 "other folders", "unnamed folder"])
async def test_a_container_that_isnt_this_houses_is_not_adopted(monkeypatch, why):
    names.bind(FakeCtx())
    containers = {BARE: _container()}
    row = _row()
    if why == "no record":
        row = {"container_name": None, "http_port": 8096, "mounts_signature": None}
    elif why == "other port":
        containers = {BARE: _container(port="8097")}
    elif why == "other house's label":
        containers = {BARE: _container(labels={**PLUGIN_LABEL, docker_names.HOUSE_LABEL: OTHER})}
    elif why == "not the plugin's":
        containers = {BARE: _container(labels={"maintainer": "someone"})}
    elif why == "other image":
        containers = {BARE: _container(image="jellyfin/jellyfin:10.9")}
    elif why == "other folders":
        # Another house that ran the older plugin on this Docker: same name,
        # same default port, its own media folders.
        containers = {BARE: _container(media=(("/srv/other/films", "/media/films"),))}
    elif why == "unnamed folder":
        row = _row(mounts_signature=provision.signature(
            image=provision.PINNED_IMAGE, http_port=8096, lan=True,
            mounts=[("/srv/films", "/media/films")]))
        containers = {BARE: _container(media=(
            ("/run/desktop/mnt/host/wsl/docker-desktop-bind-mounts/U/abc", "/media/films"),))}
    else:
        containers = {}
    monkeypatch.setattr(provision, "_run_docker", Docker(containers))
    assert await names.ensure(_Sdk(), row) == f"{BARE}-{SFX}"
    assert names.labels(f"{BARE}-{SFX}") == {docker_names.HOUSE_LABEL: SFX, **HOME}


async def test_a_second_house_creates_only_its_own(monkeypatch):
    """Its container, volumes and network are all suffixed and labelled; the
    first house's bare ones are never named."""
    names.bind(FakeCtx())
    docker = Docker({BARE: _container(port="8097")})
    monkeypatch.setattr(provision, "_run_docker", docker)
    name = await names.ensure(_Sdk(), None)
    labels = names.labels(name)
    await provision.create_container(name=name, image=provision.PINNED_IMAGE, http_port=8096,
                                     mounts=[], lan=False, labels=labels)
    acting = docker.acting()
    assert [c[:2] for c in acting] == [("network", "create"), ("volume", "create"),
                                       ("volume", "create"), ("run", "-d")]
    for call in acting:
        assert f"{docker_names.HOUSE_LABEL}={SFX}" in call, call
        # The container and network: every label the core stamps, home
        # included (DKR-P1). Volumes: the house label only, which never
        # changes (ctx.docker_volume_labels).
        for k, v in HOME.items():
            assert (f"{k}={v}" in call) == (call[:2] != ("volume", "create")), call
        assert not any(a in (BARE, f"{BARE}-config", f"{BARE}-cache", f"{BARE}-net")
                       or a.startswith((f"{BARE}-config:", f"{BARE}-cache:"))
                       for a in call), call
    run = acting[-1]
    assert run[run.index("--name") + 1] == f"{BARE}-{SFX}"
    assert run[run.index("--network") + 1] == f"{BARE}-{SFX}-net"


async def test_a_container_labelled_for_another_house_is_never_owned(monkeypatch):
    names.bind(FakeCtx())
    monkeypatch.setattr(provision, "_run_docker", Docker({
        f"{BARE}-{SFX}": _container(labels={**PLUGIN_LABEL, docker_names.HOUSE_LABEL: OTHER}),
    }))
    assert await provision.container_owned_label(f"{BARE}-{SFX}") is False


async def test_a_second_houses_uninstall_removes_only_its_own(stub_sdk, monkeypatch):
    """Both houses' containers carry the plugin's label. Before 1.6.0 the
    uninstall removed both; now only this house's container, volumes and
    network."""
    names.bind(FakeCtx())
    mine = f"{BARE}-{SFX}"
    house = {docker_names.HOUSE_LABEL: SFX}
    docker = Docker(
        {BARE: _container(port="8097"), mine: _container(labels={**PLUGIN_LABEL, **house})},
        ps=_ls((BARE, PLUGIN_LABEL), (mine, {**PLUGIN_LABEL, **house})),
        networks=_ls((f"{BARE}-net", PLUGIN_LABEL), (f"{mine}-net", {**PLUGIN_LABEL, **house})),
    )
    docker.containers[mine]["mounts"] = [
        {"Type": "volume", "Name": f"{mine}-config", "Destination": "/config"},
        {"Type": "volume", "Name": f"{mine}-cache", "Destination": "/cache"}]
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await uninstall.run(stub_sdk, "purge")
    acting = docker.acting()
    assert ("stop", "--time", "10", mine) in acting
    assert ("rm", mine) in acting
    assert ("volume", "rm", f"{mine}-config", f"{mine}-cache") in acting
    assert ("network", "rm", f"{mine}-net") in acting
    for call in acting:
        assert BARE not in call and f"{BARE}-net" not in call, call


async def test_an_adopted_houses_uninstall_removes_its_bare_container(stub_sdk, monkeypatch):
    ctx = FakeCtx()
    ctx.decisions["jellyfin"] = (True, tuple(names.bases(BARE)))
    names.bind(ctx)
    docker = Docker({BARE: _container()}, ps=_ls((BARE, PLUGIN_LABEL)),
                    networks=_ls((f"{BARE}-net", PLUGIN_LABEL)),
                    claims={f"{BARE}-claim": {docker_names.HOUSE_LABEL: SFX}})
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await uninstall.run(stub_sdk, "keep")
    assert ("rm", BARE) in docker.acting()
    assert f"{BARE}-claim" in docker.vols            # a keep leaves the volumes: the claim stays


# ─── not settled: nothing is decided or touched ─────────────────────────────

async def test_an_unknown_identity_decides_and_touches_nothing(monkeypatch):
    ctx = FakeCtx(suffix=None)
    names.bind(ctx)
    docker = Docker({BARE: _container()})
    monkeypatch.setattr(provision, "_run_docker", docker)
    with pytest.raises(names.NotSettled):
        await names.ensure(_Sdk(), _row())
    with pytest.raises(names.NotSettled):
        names.container_name(BARE)
    assert ctx.decisions == {} and ctx.adopt_calls == []
    assert docker.calls == []           # said at once: no look, no wait


_SOCK_GONE = ("failed to connect to the docker API at unix:///var/run/docker.sock; check if "
              "the path is correct and if the daemon is running: dial unix "
              "/var/run/docker.sock: connect: no such file or directory\n")


async def test_a_missing_docker_socket_is_not_an_empty_machine(monkeypatch):
    """Docker restarting during the first pass after the upgrade: its "no
    such file or directory" must not read as "no such container"."""
    ctx = FakeCtx()
    names.bind(ctx)

    async def sock_gone(*args, timeout=60.0):
        return 1, "", _SOCK_GONE

    monkeypatch.setattr(provision, "_run_docker", sock_gone)
    with pytest.raises(names.NotSettled):
        await names.ensure(_Sdk(), _row())
    assert ctx.decisions == {} and ctx.adopt_calls == []


async def test_a_no_is_recorded_only_once_docker_answered(monkeypatch):
    ctx = FakeCtx()
    names.bind(ctx)
    calls = []

    async def no_daemon(*args, timeout=60.0):
        calls.append(args)
        if args[:1] == ("inspect",):
            return 1, "", f"Error: No such container: {args[-1]}\n"
        return 1, "", "Cannot connect to the Docker daemon\n"

    monkeypatch.setattr(provision, "_run_docker", no_daemon)
    with pytest.raises(names.NotSettled):
        await names.ensure(_Sdk(), _row())
    assert ctx.adopt_calls == [] and ("version", "--format", "{{.Server.Version}}") in calls


async def test_docker_not_answering_decides_nothing(monkeypatch):
    ctx = FakeCtx()
    names.bind(ctx)
    monkeypatch.setattr(provision, "_run_docker", Docker(down=True))
    with pytest.raises(names.NotSettled):
        await names.ensure(_Sdk(), _row())
    assert ctx.decisions == {} and ctx.adopt_calls == []


async def test_unsettled_uninstall_stops_nothing(stub_sdk, monkeypatch):
    names.bind(FakeCtx(suffix=None))
    docker = Docker({BARE: _container()}, ps=_ls((BARE, PLUGIN_LABEL)))
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    with pytest.raises(uninstall.CleanupError, match="none was stopped"):
        await uninstall.run(stub_sdk, "purge")
    assert docker.acting() == []


async def test_the_guard_is_never_pointed_at_a_declined_bare_container(stub_sdk, monkeypatch):
    """This house declined the bare name, and its row still records it (its
    own container not made yet): the guard watches this house's name, never
    the other house's container."""
    from domovoi_plugin_jellyfin import guard

    names.bind(FakeCtx())
    names._CTX.decisions["jellyfin"] = (False, tuple(names.bases(BARE)))

    async def row(_sdk):
        return {"container_name": BARE, "image_tag": provision.PINNED_IMAGE,
                "desired_state": "running", "setup_requested": True,
                "mounts_signature": "x", "last_error": None}

    monkeypatch.setattr(server, "read_row", row)
    monkeypatch.setattr(server, "converged_once", lambda: True)
    monkeypatch.setattr(server, "may_create", lambda _row: True)
    exp = await guard.expectation(stub_sdk)
    assert exp.name == f"{BARE}-{SFX}"


async def test_unsettled_guard_does_not_watch(stub_sdk):
    from domovoi_plugin_jellyfin import guard

    names.bind(FakeCtx(suffix=None))
    exp = await guard.expectation(stub_sdk)
    assert "settled" in (exp.reason or "")


@requires_db
async def test_unsettled_reconcile_waits(live_sdk, monkeypatch):
    from domovoi_plugin_jellyfin import disclosure

    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    docker = Docker({})
    monkeypatch.setattr(provision, "_run_docker", docker)
    names.bind(FakeCtx(suffix=None))
    assert await server.reconcile(live_sdk) == "waiting"
    assert docker.acting() == []
    row = await server.read_row(live_sdk)
    assert row["last_error"] == disclosure.NAMES_WAITING
